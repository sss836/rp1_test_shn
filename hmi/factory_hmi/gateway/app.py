"""FastAPI control gateway for the RP1 factory aging-test HMI."""

from __future__ import annotations

from typing import Literal

import asyncio
import logging
import os
import re
import secrets
import shutil
import sqlite3
import threading
from collections.abc import Callable
from concurrent.futures import Future
from contextlib import asynccontextmanager, nullcontext
from pathlib import Path
from typing import Any, Mapping

from fastapi import (
    FastAPI,
    Header,
    HTTPException,
    Query,
    Request,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from starlette.concurrency import run_in_threadpool

from factory_hmi.core.fault_response import fault_error_detail
from factory_hmi.plc.service import PlcCabinetService, PlcControlDisabledError
from factory_hmi.plc.coordination import PlcRequestConflict
from factory_hmi.sync.outbox import Outbox
from factory_hmi.version import process_identity
from factory_hmi.execution_history import history_csv
from factory_hmi.core.can_manager import CanConnectOutcomeUnknown

from .lifecycle import LIFECYCLE_PATH, SAFETY_PATHS, SITE_ISOLATED_HEADER, ShutdownCoordinator, ShutdownGate
from .lease import ControlLease, LeaseConflict, DEFAULT_LEASE_TIMEOUT_S, validate_lease_timeout
from .display import DisplayPublisher
from .can_connect import CanConnectCommands
from .device_tools import DeviceAccess, register_device_routes
from .station_process import StationProcess, StationUnavailable
from .trajectory_upload import configured_trajectory_limit, receive_trajectory
from .software_updates import SoftwareUpdates, installation_readiness
from .motor_firmware import MotorFirmwareDownloads
from .motor_firmware_resources import MotorFirmwareResourceDownloads
from .diagnostics import DiagnosticBridge
from .schemas import ChainAction, RpZeroRequest
from .schemas import (
    BenchCodeRequest,
    CanConnectRequest,
    ConfigPreviewRequest,
    ConfigureRequest,
    EnableMotorsRequest,
    ExecutionActionRequest,
    HistoryImportRequest,
    LocalCorrectionRequest,
    ManualMoveRequest,
    LimitModuleRequest,
    LimitProbeRequest,
    LimitProbeStartRequest,
    PlatformLoginRequest,
    PlaybackStartRequest,
    PlcChannelRequest,
    PlcOperatorRequest,
    PlcSetpointRequest,
    PlcStartRequest,
    TrajectoryImportRequest,
    ZeroConfirmRequest,
    ZeroAssembly,
    ZeroMotorRequest,
    ZeroPrepareRequest,
)

logger = logging.getLogger(__name__)


def _default_controller(
    data_root: Path,
    outbox: Outbox,
    report_root: Path | None = None,
) -> Any:
    from factory_hmi.core.service import FactoryService

    return FactoryService(
        data_root=data_root,
        report_root=report_root,
        outbox=outbox,
    )


def _json_result(result: Any) -> Any:
    if hasattr(result, "to_dict") and callable(result.to_dict):
        return result.to_dict()
    if isinstance(result, Path):
        return str(result)
    return result


class _PlatformCoordinator:
    """Own the one uploader allowed to consume the gateway-wide Outbox."""

    def __init__(
        self,
        outbox: Outbox,
        *,
        snapshot_provider: Callable[[], dict[str, Any]] | None = None,
        on_execution: Callable[[str, str], None] | None = None,
    ) -> None:
        self.outbox = outbox
        self._lock = threading.RLock()
        self._uploader: Any | None = None
        self._identity = ""
        self._session_key = ""
        self._bench = ""
        self._published_session = ("", "", "", None)
        self._options_lock = threading.Lock()
        self._options_inflight: dict[str, Future] = {}
        self._snapshot_provider = snapshot_provider
        self._on_execution = on_execution
        self._mode = (
            os.environ.get("RP1_FACTORY_PLATFORM_MODE", "reliability_v1")
            .strip()
            .lower()
        )
        if self._mode not in {"legacy", "reliability_v1"}:
            raise ValueError(
                "RP1_FACTORY_PLATFORM_MODE must be legacy or reliability_v1"
            )

    def _publish_session(self, bench=""):
        self._session_key = secrets.token_hex(16) if self._identity else ""
        self._bench = bench
        # Immutable one-step swap. Display/telemetry must not wait for a network
        # login, analysis, or hashing a large record under the mutation lock.
        self._published_session = (self._identity, self._session_key, self._bench, self._uploader)

    def confirmation(self) -> dict[str, str]:
        identity, session, bench, _ = self._published_session
        return {"expected_operator": identity, "expected_session": session, "expected_bench": bench}

    def snapshot(self) -> dict[str, Any]:
        identity, session, bench, uploader = self._published_session
        presence = getattr(uploader, "presence", None)
        delivery = uploader.status() if callable(getattr(uploader, "status", None)) else {}
        thread = getattr(uploader, "_thread", None)
        running = delivery.get("running") if delivery else bool(thread and thread.is_alive())
        return {
            "operator": identity, "session_key": session, "bench_id": bench,
            "uploader_running": bool(running),
            "delivery": delivery,
            "mode": self._mode,
            "presence": presence.status() if presence else None,
        }

    def submit(self, operation: Callable[[], Any], test_id: str, *,
               confirmation: Mapping[str, str] | None = None, retry: bool = False) -> Any:
        with self._lock:
            if self._mode != "reliability_v1" or not self._identity:
                raise ValueError("请先登录当前平台再核实归档测试数据。")
            existing = self.outbox.get_by_test_id(test_id)
            if existing and existing.submission_owner and existing.submission_owner != self._identity:
                raise ValueError("此记录已绑定其他提交账号，请使用原账号处理。")
            if retry:
                if not existing or existing.submission_owner != self._identity:
                    raise ValueError("归档尚未绑定当前账号，请先核实记录。")
            elif not self._session_key or not confirmation or not confirmation.get("record_version") or any(
                confirmation.get(key) != value for key, value in self.confirmation().items()
            ):
                raise ValueError("提交账号、会话或台架已变化，请重新打开核实窗口。")
            # Service binds owner, frozen payload and queue row in one transaction.
            result = operation()
            self.wake()
            return result

    def analyze(self, operation: Callable[[str], Any]) -> Any:
        with self._lock:
            if self._mode != "reliability_v1" or not self._identity:
                raise ValueError("请先登录当前平台账号再追加本地分析。")
            return operation(self._identity)

    def samples(self) -> dict[str, Any]:
        from factory_hmi.sync.uploader import PlatformError
        with self._lock:
            uploader, identity, session = self._uploader, self._identity, self._session_key
        if self._mode != "reliability_v1" or uploader is None or not identity:
            return {"online": False, "samples": []}
        try:
            samples = uploader.sample_options()
            if session != self._session_key:
                return {"online": False, "samples": []}
            return {"online": True, "samples": samples}
        except (PlatformError, TimeoutError, OSError) as exc:
            return {"online": False, "samples": [], "error": str(exc)}

    def options(self) -> dict[str, Any]:
        # One in-flight catalog per authenticated session. A complete catalog
        # contains all samples; desktop re-filters using the *current* SN.
        # No completed response is cached or reused across account switches.
        actor, key, _, uploader = self._published_session
        if not key or not actor:
            return self._load_options(None)
        with self._options_lock:
            pending = self._options_inflight.get(key)
            if pending is None:
                pending = self._options_inflight[key] = Future()
                leader = True
            else:
                leader = False
        if leader:
            try:
                pending.set_result(self._load_options(uploader))
            except Exception as exc:
                pending.set_exception(exc)
            finally:
                with self._options_lock:
                    self._options_inflight.pop(key, None)
        result = pending.result(timeout=60)
        return result if key == self._published_session[1] else self._load_options(None)

    def _load_options(self, uploader) -> dict[str, Any]:
        from factory_hmi.sync.reliability_platform import load_test_profiles
        from factory_hmi.sync.uploader import PlatformError

        path = os.environ.get("RP1_RELIABILITY_PROFILES", "").strip() or None
        yaml_profiles = load_test_profiles(path)
        live: list[dict[str, Any]] = []
        context_error = ""
        cases: list[dict[str, Any]] = []
        case_error = ""
        case_catalog_available = False
        stations: list[dict[str, Any]] = []
        if uploader is not None:
            try:
                cases = uploader.case_options()
                case_catalog_available = True
            except (PlatformError, TimeoutError, OSError) as exc:
                case_error = str(exc)
            try:
                live = uploader.context_profiles()
                stations = uploader.station_options()
            except (PlatformError, TimeoutError, OSError) as exc:
                context_error = str(exc)
        live_keys = {str(item.get("key") or "") for item in live}
        profiles = live + [
            item for item in yaml_profiles if str(item.get("key") or "") not in live_keys
        ]
        return {
            "mode": self._mode,
            "profiles": profiles,
            "context_error": context_error,
            "cases": cases,
            "case_error": case_error,
            "case_catalog_available": case_catalog_available,
            "stations": stations,
        }

    def set_presence(self, payload: dict[str, Any]) -> None:
        with self._lock:
            uploader = self._uploader
        if uploader is not None:
            uploader.set_presence(payload)

    def login(self, request: PlatformLoginRequest) -> dict[str, Any]:
        if self._mode == "reliability_v1":
            from factory_hmi.sync.reliability_platform import (
                reliability_worker_from_environment,
            )

            with self._lock:
                if self._uploader is None:
                    self.outbox.recover_interrupted()
                    self._uploader = reliability_worker_from_environment(
                        self.outbox,
                        snapshot_provider=self._snapshot_provider,
                        on_execution=self._on_execution,
                    )
                bench = (request.station_id or "").strip().upper()
                if bench and not re.fullmatch(r"[A-Z0-9][A-Z0-9._-]{0,63}", bench):
                    raise ValueError("台架编号不合法，请使用 1 至 64 位字母、数字、点、横线或下划线。")
                self._identity = ""
                self._publish_session()
                presence = getattr(self._uploader, "presence", None)
                if presence is not None:
                    self._uploader.requested_bench = bench
                try:
                    grant = self._uploader.authenticate(request.username, request.password)
                finally:
                    if presence is not None:
                        self._uploader.requested_bench = ""
                        presence.pending_bench = ""
                self._uploader.start()
                self._identity = str((grant.get("user") or {}).get("username") or request.username).strip()
                self._publish_session(bench or (presence.current_bench() if presence is not None else ""))
                self._uploader.wake()
                operator, session, station, _ = self._published_session
            return {
                "operator": operator,
                "session_key": session,
                "station_id": station,
                "status": "connected",
                "mode": self._mode,
                "expires_at": grant.get("expires_at", ""),
            }

        from factory_hmi.sync.uploader import (
            PlatformClient,
            UploaderWorker,
            read_secret,
        )

        station_id = (
            request.station_id or os.environ.get("RP1_FACTORY_STATION_ID", "").strip()
        )
        if not station_id:
            raise RuntimeError("RP1_FACTORY_STATION_ID is not configured")
        token_file = os.environ.get("RP1_FACTORY_MACHINE_TOKEN_FILE", "").strip()
        machine_token = ""
        if token_file:
            try:
                machine_token = read_secret(token_file)
            except FileNotFoundError:
                machine_token = ""
        if not machine_token:
            machine_token = os.environ.get("RP1_FACTORY_MACHINE_TOKEN", "").strip()
        # Local lab may disable platform machine-token checks; keep a non-empty
        # placeholder so the uploader client can still authenticate with
        # station_id + operator credentials alone.
        if not machine_token:
            machine_token = "local-dev-machine-token-not-required"

        with self._lock:
            if self._uploader is not None and self._uploader.station_id != station_id:
                if self._identity:
                    raise RuntimeError(
                        "platform uploader is already logged in for "
                        f"station {self._uploader.station_id}"
                    )
                self._uploader.stop()
                self._uploader = None
            if self._uploader is None:
                self.outbox.recover_interrupted()
                self._uploader = UploaderWorker(
                    self.outbox,
                    PlatformClient(
                        os.environ.get(
                            "RP1_FACTORY_PLATFORM_URL",
                            "http://127.0.0.1:8080",
                        )
                    ),
                    station_id=station_id,
                    machine_token=machine_token,
                )
            grant = self._uploader.authenticate(
                request.username,
                request.password,
            )
            self._uploader.start()
            self._identity = request.username.strip()
            self._publish_session(station_id)
            self._uploader.wake()
        return {
            "operator": self._identity,
            "station_id": station_id,
            "status": "connected",
            "mode": self._mode,
            "expires_at": grant.get("expires_at", ""),
        }

    def logout(self) -> dict[str, Any]:
        with self._lock:
            self._identity = ""
            self._publish_session()
            if self._uploader is not None:
                self._uploader.clear_credentials()
        return {"operator": "", "status": "logged_out"}

    def wake(self) -> None:
        with self._lock:
            uploader = self._uploader
        if uploader is not None:
            uploader.wake()

    def close(self) -> None:
        with self._lock:
            uploader = self._uploader
            self._uploader = None
            self._identity = ""
            self._publish_session()
        if uploader is not None:
            uploader.stop()
            uploader.clear_credentials()


from factory_hmi.gateway.quick_run import QuickRun
from factory_hmi.gateway.schemas import QuickPrepareRequest, QuickStartRequest
from factory_hmi.quick_profiles import catalog as quick_catalog


class GatewayRuntime:
    def __init__(
        self,
        controller: Any,
        *,
        lease_timeout_s: float = DEFAULT_LEASE_TIMEOUT_S,
        status_rate_hz: float = 10.0,
        data_root: Path | None = None,
        outbox: Outbox,
        platform: _PlatformCoordinator,
        expiry_callback: Callable[[], None] | None = None,
    ) -> None:
        self.controller = controller
        self.lease = ControlLease(lease_timeout_s)
        self.status_rate_hz = float(status_rate_hz)
        self.repo_root = Path(__file__).resolve().parents[2]
        self.data_root = (
            (
                data_root
                or Path(
                    os.environ.get(
                        "RP1_FACTORY_DATA_ROOT",
                        "/var/lib/rp1-factory-hmi",
                    )
                )
            )
            .expanduser()
            .resolve()
        )
        self.trajectory_root = self.data_root / "trajectories"
        self.config_root = self.data_root / "configs"
        self.can_connect_commands = CanConnectCommands(self.data_root)
        self._stop = threading.Event()
        self._lease_thread: threading.Thread | None = None
        self._expiry_callback = expiry_callback
        self._lease_guard = threading.RLock()
        self._motion_epoch_guard = threading.Lock()
        self._motion_epoch = 0
        self._motion_interrupts_pending = 0
        self._cleanup_error: str | None = None
        self._cleanup_job: dict[str, Any] | None = None
        self._cleanup_timeout_s = 2.0
        self._close_generation: int | None = None
        self.local_maintenance_actor = {
            "username": "local-operator",
            "client_session": secrets.token_hex(16),
            "role": "LOCAL_MAINTENANCE",
        }
        self.quick = None
        self.outbox = outbox
        self._platform = platform
        self._process = controller if isinstance(controller, StationProcess) else None
        if self._process is not None:
            self.lease = self._process.lease
        self.display = (DisplayPublisher(lambda: self.snapshot(display=True), rate_hz=status_rate_hz)
                        if self._process is not None else None)

    def start(self) -> None:
        self.trajectory_root.mkdir(parents=True, exist_ok=True)
        self.config_root.mkdir(parents=True, exist_ok=True)
        self._stop.clear()
        if self.display is not None:
            self.display.start()
            return
        self._lease_thread = threading.Thread(
            target=self._monitor_lease,
            name="factory-hmi-lease",
            daemon=True,
        )
        self._lease_thread.start()

    def authorize_local_maintenance(self) -> dict[str, Any]:
        lease = self.lease.snapshot()
        if lease.owner is None or lease.expired or lease.revoked:
            raise LeaseConflict("本机维护的工位控制权已失效")
        return {**self.local_maintenance_actor, "lease_owner": lease.owner,
                "lease_generation": lease.generation}

    def _require_shutdown_support(self) -> None:
        observe = getattr(self.controller, "protective_damping_snapshot", None)
        protection = observe() if callable(observe) else None
        if isinstance(protection, Mapping) and protection.get("active") is True:
            raise RuntimeError("保护阻尼仍在运行；先可靠支撑机构并显式失能，再退出网关")

    def close(self, *, disconnect_can: bool = False, site_isolated: bool = False) -> None:
        # Process exit must not bypass the desktop's support-before-disable
        # boundary or silently withdraw an active protective damping session.
        # Isolation is supplied only by the existing private launcher shutdown
        # path. Operator disconnect and maintenance keep their normal policy.
        if self._process is not None:
            if self.display is not None and not self.display.stop(timeout=2):
                raise RuntimeError("工位状态采集仍未退出")
            try:
                if self.quick is not None and self.quick.snapshot()["active"] and not self._process.close_pending:
                    self.quick.cancel()
                with self._lease_guard:
                    if site_isolated:
                        self._process.close(site_isolated=True)
                    else:
                        self._process.close()
            except Exception:
                if self.display is not None:
                    self.display.start()
                raise
            from factory_hmi.core.report_jobs import resume_report_jobs
            resume_report_jobs(self._process.report_root)
            return
        self._require_shutdown_support()
        if self.quick is not None:
            self.quick.cancel()
        self._stop.set()
        if self._lease_thread is not None:
            self._lease_thread.join(timeout=2.0)
        # The same guard serializes admitted operator safety commands with
        # resource close. Their authenticated cancellation signal is still
        # sent before waiting on this guard, so an ongoing motion can yield.
        with self._lease_guard:
            self._require_shutdown_support()
            # The facade owns the atomic controller shutdown guard as well as
            # recording workers. Never bypass it with an earlier disconnect.
            close_service = getattr(self.controller, "close", None)
            if callable(close_service):
                try:
                    options = {}
                    if disconnect_can:
                        options["disconnect_can"] = True
                    if site_isolated:
                        options["site_isolated"] = True
                    close_service(**options)
                except Exception as exc:
                    self._cleanup_error = f"service shutdown failed: {exc}"
                    raise RuntimeError(self._cleanup_error) from exc
                return
            # Compatibility for lightweight adapters without a service facade.
            # Prefer their atomic shutdown entry point when available.
            shutdown_disconnect = getattr(self.controller, "disconnect_for_shutdown", None)
            if callable(shutdown_disconnect):
                if site_isolated:
                    shutdown_disconnect(site_isolated=True)
                else:
                    shutdown_disconnect()
                return
            state = str(self.snapshot().get("state", ""))
            if state not in {"disconnected", "completed"}:
                self._safe_stop("gateway shutdown")
            self._require_shutdown_support()
            self._invoke(("disconnect_site_isolated",) if site_isolated else ("disconnect",))

    def lease_snapshot(self) -> dict[str, Any]:
        """Read liveness without polling hardware, reports, or the platform."""
        if self._process is not None:
            value, released = self._process.lease_status()
            if released and self._expiry_callback is not None and self._lease_guard.acquire(blocking=False):
                try:
                    value, released = self._process.lease_status()
                    if released and value["owner"] is None:
                        self._process.clear_release_notice()
                        self._expiry_callback()
                finally:
                    self._lease_guard.release()
            return value
        lease = self.lease.snapshot()
        observe = getattr(self.controller,"protective_damping_snapshot",None)
        protection = observe() if callable(observe) else None
        return {
            "owner": lease.owner,
            "age_s": lease.age_s,
            "timeout_s": lease.timeout_s,
            "expired": lease.expired,
            "generation": lease.generation,
            "revoked": lease.revoked,
            "quarantined": self._cleanup_error is not None,
            "cleanup_error": self._cleanup_error,
            "protective_damping": protection if isinstance(protection,dict) else None,
        }

    def snapshot(self, *, display: bool = False) -> dict[str, Any]:
        if self._process is not None:
            result = (self._process.collect_display_snapshot() if display else self._process.display_snapshot())
        else:
            result = self._invoke(("snapshot", "get_snapshot"))
        if hasattr(result, "to_dict"):
            result = result.to_dict()
        if not isinstance(result, dict):
            raise RuntimeError("controller snapshot must be a mapping")
        value = dict(result)
        if value.get("config_path"):
            value["config_path"] = self._config_reference(Path(value["config_path"]))
        station = value.get("station")
        if "state" not in value and isinstance(station, dict):
            value["state"] = station.get("state")
        if "connected" not in value and isinstance(station, dict):
            value["connected"] = bool(station.get("motors_discovered", station.get("backend_connected", False)))
        value["lease"] = self.lease_snapshot()
        platform = self._platform.snapshot()
        # reliability_v1 publishes telemetry independently. Its no-op set_presence
        # used to reacquire the account lock from the display thread.
        if platform["uploader_running"] and platform.get("mode") != "reliability_v1":
            state = str(value.get("state") or "idle")
            platform_state = state
            if platform_state not in {"running", "paused", "fault", "completed"}:
                platform_state = "idle"
            progress = value.get("progress")
            if not isinstance(progress, dict):
                progress = {}
            playback = value.get("playback")
            if not isinstance(playback, dict):
                playback = {}
            station = value.get("station")
            if not isinstance(station, dict):
                station = {}
            self._platform.set_presence(
                {
                    "state": platform_state,
                    "current_test_id": str(playback.get("test_id") or ""),
                    "bench_id": os.environ.get("RP1_FACTORY_BENCH_ID", ""),
                    "sample_id": str(playback.get("robot_id") or ""),
                    "active_seconds": float(progress.get("active_seconds") or 0),
                    "details": {
                        "local_state": state,
                        "operator": platform["operator"],
                        "test_case": str(station.get("limb") or ""),
                        "sync_status": "online",
                    },
                }
            )
        value["platform"] = platform
        value["quick"] = self.quick.snapshot() if self.quick else None
        return value

    def platform_login(self, request: PlatformLoginRequest) -> dict[str, Any]:
        return self._platform.login(request)

    def platform_logout(self) -> dict[str, Any]:
        return self._platform.logout()

    def submit_execution(
        self,
        test_id: str,
        *,
        retry: bool = False,
        reason: str = "",
        verified_status: str = "",
        operator_summary: str = "",
        review: dict[str, Any] | None = None,
        confirmation: Mapping[str, str] | None = None,
    ) -> Any:
        if retry:
            return self._platform.submit(lambda: self._invoke(("retry_submission",), test_id), test_id, retry=True)
        return self._platform.submit(
            lambda: self._invoke(
                ("submit_execution",),
                test_id,
                reason,
                verified_status,
                operator_summary,
                review,
                submission_owner=self._platform._identity,
                record_version=(confirmation or {}).get("record_version", ""),
            ),
            test_id, confirmation=confirmation,
        )

    def rebuild_execution(self, test_id: str, reason: str) -> Any:
        return self._platform.analyze(lambda actor: self._invoke(
            ("rebuild_report",), test_id, actor=actor, reason=reason))

    def correct_execution_locally(self, test_id: str, body: LocalCorrectionRequest, client_id: str) -> Any:
        # Capture the login identity without making a network/permission query.
        # Offline callers are explicitly identified as a local window, not a
        # fabricated authenticated human. This never starts the upload worker.
        with self._platform._lock:
            actor = self._platform._identity or f"本机窗口:{client_id}"
            return self._invoke(('correct_execution_locally',), test_id, body.changes,
                                reason=body.reason, actor=actor,
                                expected_revision=body.expected_revision, request_id=body.request_id)

    def configure(self, request: ConfigureRequest) -> Any:
        if request.chain is not None:
            if self.quick is not None:
                self.quick.invalidate()
            return self._invoke(
                ("configure",), config_path="motor_chain", limb=request.limb,
                backend=request.backend, bus_bindings=[request.bus_bindings[0].model_dump()],
                chain=request.chain.model_dump(),
            )
        if self.quick is not None:
            self.quick.invalidate()
        config_path = self._allowed_config_path(request.config_path)
        bus_bindings = (
            None
            if request.bus_bindings is None
            else [item.model_dump() for item in request.bus_bindings]
        )
        motor_overrides = (
            None
            if request.motor_overrides is None
            else [item.model_dump() for item in request.motor_overrides]
        )
        return self._invoke(
            ("configure",),
            config_path=str(config_path),
            limb=request.limb,
            backend=request.backend,
            bus_bindings=bus_bindings,
            motor_overrides=motor_overrides,
        )

    def preview_config(self, request: ConfigPreviewRequest) -> dict[str, Any]:
        from factory_hmi.core.config import preview_station_config

        config_path = self._allowed_config_path(request.config_path)
        result = preview_station_config(request.limb, config_path)
        result["config_path"] = self._config_reference(config_path)
        return result

    def _config_reference(self, path: Path) -> str:
        """Expose portable YAML references while retaining resolved paths internally."""
        resolved = path.expanduser().resolve()
        if resolved.is_relative_to(self.config_root):
            return "uploaded/" + resolved.relative_to(self.config_root).as_posix()
        configured = os.environ.get("RP1_FACTORY_ALLOWED_CONFIG_ROOT", "").strip()
        roots = (
            tuple(Path(item).expanduser().resolve() for item in configured.split(os.pathsep) if item)
            if configured else (self.repo_root / "scripts" / "config",)
        )
        for root in roots:
            if resolved.is_relative_to(root):
                return resolved.relative_to(root).as_posix()
        return str(path)

    def _allowed_config_path(self, value: str) -> Path:
        uploaded = Path(value).expanduser()
        if not uploaded.is_absolute() and uploaded.parts and uploaded.parts[0] == "uploaded":
            uploaded = self.config_root.joinpath(*uploaded.parts[1:])
        if uploaded.is_absolute():
            try:
                uploaded = uploaded.resolve(strict=True)
            except FileNotFoundError as exc:
                raise HTTPException(status_code=404, detail="配置文件不存在，请选择有效的 YAML 文件或相对配置文件名") from exc
            if (
                uploaded.suffix.lower() in {".yaml", ".yml"}
                and self.config_root in uploaded.parents
            ):
                return uploaded
        return self._allowed_path(
            value,
            environment_name="RP1_FACTORY_ALLOWED_CONFIG_ROOT",
            default_roots=(self.repo_root / "scripts" / "config",),
            suffixes={".yaml", ".yml"},
        )

    def import_trajectory(self, path: str) -> Any:
        if self.quick is not None:
            self.quick.invalidate()
        uploaded = Path(path).expanduser()
        if uploaded.is_absolute():
            uploaded = uploaded.resolve(strict=True)
        if (
            uploaded.is_absolute()
            and uploaded.suffix.lower() == ".npz"
            and (
                uploaded == self.trajectory_root
                or self.trajectory_root in uploaded.parents
            )
        ):
            trajectory_path = uploaded
        else:
            trajectory_path = self._allowed_path(
                path,
                environment_name="RP1_FACTORY_ALLOWED_TRAJECTORY_ROOT",
                default_roots=(
                    self.repo_root / "motion",
                    self.repo_root / "outputs",
                    self.trajectory_root,
                ),
                suffixes={".npz"},
            )
        return self._invoke(
            ("import_trajectory", "load_trajectory"),
            str(trajectory_path),
        )

    def config_profiles(self) -> list[dict[str, Any]]:
        from factory_hmi.core.config import CONFIG_FILENAMES, RP_ARM_ALIASES, station_filename

        configured = os.environ.get(
            "RP1_FACTORY_ALLOWED_CONFIG_ROOT",
            "",
        ).strip()
        configured_roots = (
            tuple(
                Path(item).expanduser().resolve()
                for item in configured.split(os.pathsep)
                if item
            )
            if configured
            else (self.repo_root / "scripts" / "config",)
        )
        roots = (*configured_roots, self.config_root)
        limb_by_path: dict[Path, list[str]] = {}
        for root in configured_roots:
            for limb in (*CONFIG_FILENAMES, "lower_body"):
                for family in (("LRO",) if limb in RP_ARM_ALIASES else ("LRO", "RP")):
                    path = root / station_filename(limb, family)
                    limb_by_path.setdefault(path.resolve(), []).append(limb)
        result: list[dict[str, Any]] = []
        for root in roots:
            if not root.is_dir():
                continue
            for path in sorted((*root.glob("*.yaml"), *root.glob("*.yml"))):
                resolved = path.resolve()
                result.append(
                    {
                        "name": path.stem,
                        "path": self._config_reference(resolved),
                        "limbs": sorted(limb_by_path.get(resolved, [])),
                    }
                )
        return result

    def _allowed_path(
        self,
        value: str,
        *,
        environment_name: str,
        default_roots: tuple[Path, ...],
        suffixes: set[str],
    ) -> Path:
        configured = os.environ.get(environment_name, "").strip()
        roots = (
            tuple(
                Path(item).expanduser().resolve()
                for item in configured.split(os.pathsep)
                if item
            )
            if configured
            else tuple(root.resolve() for root in default_roots)
        )
        path = Path(value).expanduser()
        if not path.is_absolute():
            candidates = [
                self.repo_root / path,
                *(root / path for root in roots),
                *(root / path.name for root in roots),
            ]
            path = next(
                (candidate for candidate in candidates if candidate.is_file()),
                candidates[0],
            )
        try:
            path = path.resolve(strict=True)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail="配置文件不存在，请选择有效的 YAML 文件或相对配置文件名") from exc
        if path.suffix.lower() not in suffixes:
            allowed = ", ".join(sorted(suffixes))
            raise ValueError(f"{path.name} must use one of: {allowed}")
        if not any(path == root or root in path.parents for root in roots):
            raise ValueError(
                f"path is outside the configured production library: {path}"
            )
        return path

    def _invoke(self, names: tuple[str, ...], *args: Any, **kwargs: Any) -> Any:
        for name in names:
            method = getattr(self.controller, name, None)
            if callable(method):
                return method(*args, **kwargs)
        raise RuntimeError(f"controller does not implement {'/'.join(names)}")

    def _safe_stop(self, reason: str) -> None:
        try:
            self._invoke(("stop",), reason=reason)
        except TypeError:
            self._invoke(("stop",))
        except Exception:
            try:
                self._invoke(("disable", "emergency_disable"))
            except Exception:
                pass

    def _monitor_lease(self) -> None:
        while not self._stop.wait(0.1):
            with self._lease_guard:
                lease = self.lease.revoke_expired()
                if lease is None:
                    continue
                logger.warning(
                    "operator lease expired: owner=%s age_s=%.3f timeout_s=%.3f",
                    lease.owner, lease.age_s, lease.timeout_s,
                )
                self._safe_release()

    def _safe_release(self, *, reason: str = "operator lease expired", disconnect_can: bool = True) -> bool:
        """Keep ownership quarantined unless every cleanup step succeeds."""
        if self._process is not None:
            try:
                self._process.recover()
            except (LeaseConflict, RuntimeError) as exc:
                self._cleanup_error = str(exc)
                return False
            self._cleanup_error = None
            self.lease_snapshot()
            return True
        job = getattr(self, "_cleanup_job", None)
        if job is not None and job.get("protection") is not None:
            observe = getattr(self.controller, "protective_damping_snapshot", None)
            status = observe() if callable(observe) else job["protection"]
            if isinstance(status, dict) and status.get("active") is True:
                self._cleanup_error = "保护阻尼中 Kd=1；控制权已撤销，承重未确认；支撑机构后显式失能"
                return False
            self._cleanup_job = job = None
        if job is None or (job["done"].is_set() and job["error"] is not None):
            job = {"done": threading.Event(), "error": None}
            self._cleanup_job = job
            def cleanup() -> None:
                stage = "stop"
                try:
                    protective = getattr(self.controller, "enter_protective_damping", None)
                    if callable(protective):
                        stage = "protective_damping"
                        status = protective(reason)
                        if isinstance(status, dict) and status.get("active") is True:
                            job["protection"] = status
                            logger.warning("operator loss: protective damping requested Kp=0 Kd=1 owner=%s safe_confirmed=false",self.lease.snapshot().owner)
                            return
                    control = getattr(self.controller, "_controller", self.controller)
                    state = getattr(control, "state", "")
                    if str(getattr(state, "value", state)) in {"armed", "running", "paused", "stopping"}:
                        self._safe_stop(reason)
                    cleanup_steps = [("disable_motors", "disable", "emergency_disable"), ("disconnect",)]
                    if disconnect_can:
                        cleanup_steps.append(("can_disconnect",))
                    for names in cleanup_steps:
                        stage = "/".join(names)
                        self._invoke(names)
                except Exception as exc:
                    job["error"] = f"{stage}: {exc}"
                finally:
                    job["done"].set()
            threading.Thread(target=cleanup, name="factory-safe-cleanup", daemon=True).start()
        if not job["done"].wait(getattr(self, "_cleanup_timeout_s", 2.0)):
            self._cleanup_error = "cleanup deadline exceeded; device state unknown, cleanup still pending"
        else:
            self._cleanup_error = ("保护阻尼中 Kd=1；控制权已撤销，承重未确认；支撑机构后显式失能"
                                   if job.get("protection") is not None else job["error"])
        if self._cleanup_error is not None:
            logger.error("operator cleanup quarantined: owner=%s error=%s",
                         self.lease.snapshot().owner, self._cleanup_error)
            return False
        self._cleanup_job = None
        self._cleanup_error = None
        self.lease.release()
        if self._expiry_callback is not None:
            self._expiry_callback()
        return True


_SAFE_SESSION_NAME = re.compile(r"[^A-Za-z0-9_.-]+")


class GatewayHub:
    """Own isolated station runtimes and globally arbitrate CAN interfaces."""

    def __init__(
        self,
        controller: Any | None,
        *,
        lease_timeout_s: float,
        status_rate_hz: float,
        data_root: Path,
        isolate_stations: bool = False,
    ) -> None:
        self.data_root = data_root
        self.lease_timeout_s = lease_timeout_s
        self.status_rate_hz = status_rate_hz
        self._shared_controller = controller
        self.isolate_stations = isolate_stations and controller is None
        controller_outbox = (
            getattr(controller, "outbox", None) if controller is not None else None
        )
        self.outbox = controller_outbox or Outbox(
            self.data_root / "sync" / "outbox.sqlite3",
            recover_interrupted=False,
        )
        self.outbox_migration_errors: list[str] = []
        sessions_root = self.data_root / "sessions"
        if controller_outbox is None and sessions_root.is_dir():
            for legacy_path in sorted(sessions_root.glob("*/sync/outbox.sqlite3")):
                try:
                    self.outbox.import_from(legacy_path)
                except (OSError, sqlite3.DatabaseError, ValueError) as exc:
                    self.outbox_migration_errors.append(f"{legacy_path}: {exc}")
            self._migrate_session_reports(sessions_root)
        self._platform = _PlatformCoordinator(
            self.outbox,
            snapshot_provider=self.presence_snapshot,
            on_execution=self.apply_live_execution_code,
        )
        self.software_updates = SoftwareUpdates(self._platform, self.data_root)
        self.motor_firmware = MotorFirmwareDownloads(self.software_updates, self.data_root)
        self.motor_firmware_resources = MotorFirmwareResourceDownloads(self.software_updates, self.data_root)
        self.diagnostics = DiagnosticBridge(self.data_root)
        plc_config = os.environ.get("RP1_FACTORY_PLC_CONFIG", "").strip() or None
        plc_factory = PlcCabinetService
        if self.isolate_stations:
            from factory_hmi.plc.process import PlcCabinetProcess
            plc_factory = PlcCabinetProcess
        self.plc = plc_factory(
            config_path=plc_config,
            data_root=self.data_root,
        )
        self._sessions: dict[str, GatewayRuntime] = {}
        self._interface_owners: dict[str, str] = {}
        self._last_owner: str | None = None
        self._lock = threading.RLock()
        self._started = False
        self._closed_sessions: set[str] = set()
        self._retired_sessions: dict[str, None] = {}
        self._close_lock = threading.Lock()
        self._closed = False
        self.device_access = DeviceAccess(self)
        self.shutdown = ShutdownCoordinator(self.close, close_isolated=lambda: self.close(site_isolated=True))

    def apply_live_execution_code(self, session_key: str, execution_code: str) -> None:
        with self._lock:
            runtime = self._sessions.get(session_key)
        if runtime is None:
            return
        runtime._invoke(("adopt_platform_execution_code",), execution_code)

    def presence_snapshot(self) -> dict[str, Any]:
        from factory_hmi.sync.presence import build_presence_snapshot

        with self._lock:
            runtimes = list(self._sessions.items())
        snapshots = {}
        for key, runtime in runtimes:
            try:
                snapshot = runtime._invoke(("display_snapshot",)) if self.isolate_stations else runtime._invoke(("snapshot", "get_snapshot"))
            except StationUnavailable:
                continue
            if hasattr(snapshot, "to_dict"):
                snapshot = snapshot.to_dict()
            if not isinstance(snapshot, dict):
                raise RuntimeError("Invalid station snapshot")
            snapshots[key] = snapshot
        return build_presence_snapshot(snapshots, self.plc.snapshot())

    def _migrate_session_reports(self, sessions_root: Path) -> None:
        executions_root = self.data_root / "executions"
        exports_root = self.data_root / "exports"
        executions_root.mkdir(parents=True, exist_ok=True)
        exports_root.mkdir(parents=True, exist_ok=True)
        for legacy_execution in sorted(sessions_root.glob("*/executions/*")):
            if (
                not legacy_execution.is_dir()
                or legacy_execution.is_symlink()
                or not (legacy_execution / "manifest.json").is_file()
            ):
                continue
            destination = executions_root / legacy_execution.name
            if destination.exists():
                continue
            try:
                shutil.copytree(legacy_execution, destination)
            except OSError as exc:
                shutil.rmtree(destination, ignore_errors=True)
                self.outbox_migration_errors.append(f"{legacy_execution}: {exc}")
        for legacy_bundle in sorted(sessions_root.glob("*/exports/*.tar.gz")):
            if not legacy_bundle.is_file() or legacy_bundle.is_symlink():
                continue
            destination = exports_root / legacy_bundle.name
            if destination.exists():
                continue
            try:
                shutil.copy2(legacy_bundle, destination)
            except OSError as exc:
                self.outbox_migration_errors.append(f"{legacy_bundle}: {exc}")

    @property
    def shared(self) -> bool:
        return self._shared_controller is not None

    def start(self) -> None:
        with self._lock:
            self._started = True
            self.device_access.tools.start()
            self.plc.start()
            if self.isolate_stations:
                from factory_hmi.core.report_jobs import resume_report_jobs
                resume_report_jobs(self.data_root)
            if self.shared:
                self.session("shared")
            # A paired session may have been prepared before lifespan starts.
            # Its lease monitor must still start exactly once.
            for runtime in self._sessions.values():
                if runtime._lease_thread is None or not runtime._lease_thread.is_alive():
                    runtime.start()

    def close(self, *, site_isolated: bool = False) -> None:
        # Keep successful and failed sessions inspectable, but never close a
        # successful one twice or release a failed owner's interfaces early.
        with self._close_lock:
            if self._closed:
                return
            self.device_access.tools.close()
            with self._lock:
                runtimes = list(self._sessions.items())
            errors = []
            for key, runtime in runtimes:
                if key in self._closed_sessions:
                    continue
                try:
                    # Forward the trusted context to motor/session teardown,
                    # before applying it to the cabinet below.
                    if site_isolated:
                        runtime.close(site_isolated=True)
                    else:
                        runtime.close()
                except Exception as exc:
                    errors.append(str(exc))
                else:
                    self._closed_sessions.add(key)
            if errors:
                # A motor/record worker still needs recovery. Do not remove
                # PLC polling or platform workers beneath that failed close.
                raise RuntimeError("gateway shutdown incomplete: " + "; ".join(errors))
            if site_isolated:
                self.plc.close(site_isolated=True)
            else:
                self.plc.close()
            self._platform.close()
            with self._lock:
                self._interface_owners.clear()
                self._started = False
                self._closed = True

    def _key(self, owner: str) -> str:
        return "shared" if self.shared else owner

    def session(self, owner: str, *, create: bool = True) -> GatewayRuntime:
        key = self._key(owner)
        with self._lock:
            runtime = self._sessions.get(key)
            if runtime is None and create:
                if key in self._retired_sessions:
                    raise HTTPException(410, "工位窗口已关闭")
                if self._closed or self.shutdown.snapshot()["state"] != "running":
                    raise HTTPException(status_code=409, detail="Gateway shutdown requested; new sessions are disabled")
                if self.isolate_stations and len(self._sessions) >= 4:
                    raise HTTPException(429, "工位会话已满，请先正常关闭闲置窗口")
                safe_name = _SAFE_SESSION_NAME.sub("_", key).strip("._") or "anonymous"
                if self.isolate_stations and (safe_name != key or len(key) > 80):
                    import hashlib
                    safe_name = hashlib.sha256(key.encode()).hexdigest()
                session_root = (
                    self.data_root
                    if self.shared
                    else self.data_root / "sessions" / safe_name
                )
                controller = (
                    self._shared_controller
                    if self.shared
                    else StationProcess(session_root, self.data_root, self.outbox, self.lease_timeout_s)
                    if self.isolate_stations else _default_controller(
                        session_root,
                        self.outbox,
                        self.data_root,
                    )
                )
                runtime = GatewayRuntime(
                    controller,
                    lease_timeout_s=self.lease_timeout_s,
                    status_rate_hz=self.status_rate_hz,
                    data_root=session_root,
                    outbox=self.outbox,
                    platform=self._platform,
                    expiry_callback=lambda owner=key: self.release_interfaces(owner),
                )
                self._sessions[key] = runtime
                if self._started:
                    runtime.start()
            if runtime is None:
                if self.isolate_stations:
                    raise HTTPException(409, "工位会话不存在，请重新配置")
                raise RuntimeError("station session does not exist")
            self._last_owner = key
            return runtime

    def current(self, owner: str | None = None) -> GatewayRuntime:
        with self._lock:
            if owner:
                return self.session(owner)
            if self._last_owner is not None:
                return self._sessions[self._last_owner]
            return self.session("shared" if self.shared else "anonymous")

    def configure(
        self,
        owner: str,
        runtime: GatewayRuntime,
        request: ConfigureRequest,
    ) -> Any:
        requested = (
            []
            if request.bus_bindings is None
            else [item.interface for item in request.bus_bindings]
        )
        key = self._key(owner)
        previous = self._owned_interfaces(key)
        self._reserve_interfaces(key, requested)
        try:
            result = runtime.configure(request)
            if not requested and isinstance(result, dict):
                interfaces = (result.get("can") or {}).get("interfaces", [])
                requested = [
                    str(item.get("interface"))
                    for item in interfaces
                    if isinstance(item, dict) and item.get("interface")
                ]
                self._reserve_interfaces(key, requested)
            self._set_interfaces(key, requested)
            return result
        except StationUnavailable:
            # A transport timeout is not proof that device work stopped.
            raise
        except Exception:
            self._set_interfaces(key, previous)
            raise

    def connect_can(self, owner, runtime, bindings, **identity):
        key = self._key(owner)
        previous = self._owned_interfaces(key)
        if self.isolate_stations and bindings:
            self._reserve_interfaces(key, [binding["interface"] for binding in bindings])
        if runtime._process is None:
            identity.pop("lease_generation", None)
        try:
            return runtime._invoke(("can_connect",), bus_bindings=bindings, **identity)
        except ValueError:
            if self.isolate_stations and bindings:
                self._set_interfaces(key, previous)
            raise

    def _reserve_interfaces(self, owner: str, interfaces: list[str]) -> None:
        with self._lock:
            conflicts = {
                name: current
                for name in interfaces
                if (current := self._interface_owners.get(name)) not in {None, owner}
            }
            if conflicts:
                details = ", ".join(
                    f"{name} is controlled by {current}"
                    for name, current in sorted(conflicts.items())
                )
                raise LeaseConflict(details)
            for name in interfaces:
                self._interface_owners[name] = owner

    def _owned_interfaces(self, owner: str) -> list[str]:
        with self._lock:
            return [
                name
                for name, current in self._interface_owners.items()
                if current == owner
            ]

    def _set_interfaces(self, owner: str, interfaces: list[str]) -> None:
        with self._lock:
            stale = [
                name
                for name, current in self._interface_owners.items()
                if current == owner
            ]
            for name in stale:
                self._interface_owners.pop(name, None)
            for name in interfaces:
                self._interface_owners[name] = owner

    def release_interfaces(self, owner: str) -> None:
        with self._lock:
            stale = [
                name
                for name, current in self._interface_owners.items()
                if current == owner
            ]
            for name in stale:
                self._interface_owners.pop(name, None)

    def release_session(self, owner: str) -> None:
        """Atomically release a client's control lease and CAN ownership."""
        runtime = self.session(owner, create=False)
        with runtime._lease_guard:
            self.device_access.check_arm_command(owner, "/api/v1/lease/release")
            runtime.lease.release(owner)
            if not self.isolate_stations:
                self.release_interfaces(self._key(owner))

    def close_station(self, owner: str, generation: int | None) -> None:
        key = self._key(owner)
        with self._lock:
            runtime = self._sessions.get(key)
        if runtime is None:
            return
        if self.shared:
            raise LeaseConflict("共享测试适配器不支持单独关闭工位")
        with runtime._lease_guard:
            with self._lock:
                if self._sessions.get(key) is not runtime:
                    return
            if runtime._process is not None and runtime._process.close_pending:
                if runtime._close_generation != generation:
                    raise LeaseConflict("工位关闭身份或控制代次不匹配")
            else:
                lease = runtime.lease.snapshot()
                if lease.owner is not None and (lease.owner != owner or lease.generation != generation):
                    raise LeaseConflict("工位关闭身份或控制代次不匹配")
                runtime._close_generation = generation
            self.device_access.tools.close(owner=owner)
            runtime.close()
            self.release_interfaces(key)
            with self._lock:
                self._sessions.pop(key)
                self._retired_sessions[key] = None
                if len(self._retired_sessions) > 256:
                    del self._retired_sessions[next(iter(self._retired_sessions))]
                if self._last_owner == key:
                    self._last_owner = next(reversed(self._sessions), None)

    def interface_owners(self) -> dict[str, str]:
        with self._lock:
            return dict(self._interface_owners)


def create_app(
    controller: Any | None = None,
    *,
    lease_timeout_s: float = DEFAULT_LEASE_TIMEOUT_S,
    status_rate_hz: float = 10.0,
    data_root: Path | None = None,
    trajectory_max_bytes: int | None = None,
    isolate_stations: bool = False,
) -> FastAPI:
    from factory_hmi.sync.reliability_platform import PlatformLoginError, platform_connection_diagnostics

    lease_timeout_s = validate_lease_timeout(lease_timeout_s)
    trajectory_limit = configured_trajectory_limit(trajectory_max_bytes)
    resolved_data_root = (
        (
            data_root
            or Path(
                os.environ.get(
                    "RP1_FACTORY_DATA_ROOT",
                    "/var/lib/rp1-factory-hmi",
                )
            )
        )
        .expanduser()
        .resolve()
    )
    hub = GatewayHub(
        controller,
        lease_timeout_s=lease_timeout_s,
        status_rate_hz=status_rate_hz,
        data_root=resolved_data_root,
        isolate_stations=isolate_stations,
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        hub.start()
        try:
            yield
        finally:
            await run_in_threadpool(hub.close)

    app = FastAPI(
        title="RP1 Factory Aging-Test Gateway",
        version="0.1.0",
        lifespan=lifespan,
    )
    app.add_middleware(ShutdownGate, coordinator=hub.shutdown)
    app.state.runtime = hub
    app.state.software_identity = process_identity()
    app.state.platform_connection = platform_connection_diagnostics()
    app.state.trajectory_max_bytes = trajectory_limit
    monitor_only = os.environ.get("RP1_HMI_UPDATE_MONITOR_ONLY") == "1"
    local_maintenance_token = os.environ.get("RP1_HMI_LOCAL_MAINTENANCE_TOKEN", "")

    def owner_id(request: Request, explicit: str | None) -> str:
        if explicit and explicit.strip():
            return explicit.strip()
        if request.client is not None:
            return f"host:{request.client.host}"
        return "anonymous"

    def require_token(value: str | None) -> None:
        expected = os.environ.get("RP1_FACTORY_OPERATOR_TOKEN", "").strip()
        if expected and value != expected:
            raise HTTPException(status_code=401, detail="invalid operator token")

    def local_maintenance_allowed(request: Request, client_id: str | None) -> bool:
        provided = request.headers.get("X-RP1-Local-Maintenance", "")
        return bool(not monitor_only and client_id and client_id.strip() and request.client
                    and request.client.host in {"127.0.0.1", "::1"} and local_maintenance_token
                    and secrets.compare_digest(provided.encode(), local_maintenance_token.encode()))

    def require_local_maintenance(request: Request, client_id: str | None) -> None:
        if not local_maintenance_allowed(request, client_id):
            raise HTTPException(status_code=403, detail="本机维护需要从当前常规桌面上位机窗口操作")

    register_device_routes(app, hub, require_token, owner_id, monitor_only)

    def mutate(
        request: Request,
        client_id: str | None,
        token: str | None,
        operation: Callable[[GatewayRuntime], Any],
        *,
        claim: bool = False,
        preempt_motion: bool = False,
        motion_command: bool = False,
        after_command: Callable[[], None] | None = None,
        action_receipt_only: bool = False,
        expected_lease_generation: int | None = None,
        require_active_lease: bool = False,
    ) -> dict[str, Any]:
        require_token(token)
        shutdown_safety = (request.url.path in SAFETY_PATHS
                           and hub.shutdown.snapshot()["state"] in {"preparing", "blocked"})
        preempt_motion = preempt_motion or shutdown_safety
        motion_command = motion_command and not shutdown_safety
        if monitor_only and not preempt_motion:
            raise HTTPException(status_code=403, detail="更新后的监控实例禁止控制设备；请正常退出后启动常规实例。")
        owner = owner_id(request, client_id)
        runtime = hub.session(owner)
        interrupt_registered = False
        try:
            cleanup = (runtime.lease_snapshot().get("cleanup_error")
                       if runtime._process and not action_receipt_only else runtime._cleanup_error)
            if cleanup is not None and not shutdown_safety:
                raise LeaseConflict("device cleanup quarantined; retry /api/v1/lease/recover before configuring")
            with runtime._motion_epoch_guard:
                motion_epoch = runtime._motion_epoch
            if preempt_motion:
                # Authenticate and validate the lease before signalling the
                # caller's own return operation. Do not wait behind its lease
                # guard merely to request cancellation. Normal command writes
                # remain serialized inside that guard below.
                runtime.lease.refresh(owner)
                with runtime._motion_epoch_guard:
                    runtime._motion_epoch += 1
                    runtime._motion_interrupts_pending += 1
                    interrupt_registered = True
                cancel = getattr(runtime.controller, "request_motion_stop", None)
                if callable(cancel):
                    cancel()
            with runtime._lease_guard:
                with runtime._motion_epoch_guard:
                    if motion_command and (
                        motion_epoch != runtime._motion_epoch
                        or runtime._motion_interrupts_pending
                    ):
                        raise RuntimeError(
                            "queued motor command superseded by disable/disconnect; "
                            "review the current state before sending a new command"
                        )
                if claim:
                    runtime.lease.claim(owner)
                elif expected_lease_generation is not None:
                    runtime.lease.refresh(owner, generation=expected_lease_generation, require_active=True)
                elif require_active_lease:
                    runtime.lease.refresh(owner, require_active=True)
                else:
                    runtime.lease.refresh(owner)
                hub.device_access.check_arm_command(owner, request.url.path)
                result = operation(runtime)
                # The guard excludes expiry cleanup for this accepted command.
                if not action_receipt_only:
                    runtime.lease.refresh(owner, command_completed=True)
                if after_command is not None:
                    after_command()
            if action_receipt_only:
                return {"ok": True, "result": _json_result(result)}
            return {
                "ok": True,
                "result": _json_result(result),
                "snapshot": runtime.snapshot(),
            }
        except (StationUnavailable, CanConnectOutcomeUnknown) as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except LeaseConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except (ValueError, RuntimeError) as exc:
            raise HTTPException(status_code=409, detail=fault_error_detail(exc)) from exc
        finally:
            if interrupt_registered:
                with runtime._motion_epoch_guard:
                    runtime._motion_interrupts_pending -= 1

    @app.exception_handler(PlcControlDisabledError)
    async def plc_control_disabled(_request: Request, exc: PlcControlDisabledError) -> JSONResponse:
        return JSONResponse(status_code=403, content={"detail": str(exc)})

    @app.exception_handler(StationUnavailable)
    async def station_unavailable(_request: Request, exc: StationUnavailable) -> JSONResponse:
        return JSONResponse(status_code=503, content={"detail": str(exc)})

    @app.exception_handler(Exception)
    async def unexpected_error(_request: Request, exc: Exception) -> JSONResponse:
        return JSONResponse(status_code=500, content={"detail": str(exc)})

    def shutdown_status() -> dict[str, Any]:
        # Do not acquire the PLC control lock while close is waiting for actual
        # feedback. Status must remain available throughout preparation.
        return {**hub.shutdown.snapshot(), "plc": dict(hub.plc.shutdown_status)}

    def require_shutdown_access(request: Request, token: str | None) -> None:
        expected = os.environ.get("RP1_FACTORY_SHUTDOWN_TOKEN", "")
        if (request.client is None or request.client.host not in {"127.0.0.1", "::1"}
                or not expected or not secrets.compare_digest(token or "", expected)):
            raise HTTPException(status_code=403, detail="Private launcher shutdown authorization required")

    @app.get(LIFECYCLE_PATH)
    def get_shutdown(request: Request, x_rp1_shutdown_token: str | None = Header(default=None)):
        require_shutdown_access(request, x_rp1_shutdown_token)
        return shutdown_status()

    @app.post(LIFECYCLE_PATH)
    def prepare_shutdown(request: Request, x_rp1_shutdown_token: str | None = Header(default=None),
                         site_isolated: str | None = Header(default=None, alias=SITE_ISOLATED_HEADER)):
        require_shutdown_access(request, x_rp1_shutdown_token)
        if site_isolated not in (None, "1"):
            raise HTTPException(status_code=422, detail="隔离后退出必须由本机启动器明确确认")
        try:
            hub.shutdown.request(site_isolated=site_isolated == "1")
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return JSONResponse(status_code=200 if hub.shutdown.snapshot()["ready"] else 202,
                            content=shutdown_status())

    @app.get("/api/v1/health")
    def health(
        request: Request,
        x_rp1_client_id: str | None = Header(default=None),
    ) -> dict[str, Any]:
        if hub.shutdown.snapshot()["state"] != "running":
            return {"ok": True, "service": "rp1-factory-gateway",
                    "software": dict(app.state.software_identity), "shutdown": shutdown_status()}
        runtime = None if hub.isolate_stations and not x_rp1_client_id else (
            hub.session(owner_id(request, x_rp1_client_id))
            if x_rp1_client_id
            else hub.current()
        )
        return {
            "ok": True,
            "service": "rp1-factory-gateway",
            "software": dict(app.state.software_identity),
            "platform_connection": dict(app.state.platform_connection),
            "snapshot": (runtime.snapshot() if runtime is not None else {"state": "disconnected", "connected": False}),
            "sessions": len(hub._sessions),
            "station_processes": [r._process.pid for r in tuple(hub._sessions.values()) if r._process and r._process.pid],
            "outbox": {
                "path": str(hub.outbox.path),
                "migration_errors": list(hub.outbox_migration_errors),
            },
        }

    @app.get("/api/v1/snapshot")
    def snapshot(
        request: Request,
        x_rp1_client_id: str | None = Header(default=None),
    ) -> Any:
        runtime = hub.session(owner_id(request, x_rp1_client_id)) if x_rp1_client_id else hub.current()
        if runtime.display is None:
            return runtime.snapshot()
        frame = runtime.display.latest(max_age_s=1.0)
        if frame is None:
            raise HTTPException(503, "尚无新鲜工位快照")
        return Response(frame.text, media_type="application/json", headers={"Cache-Control": "no-store"})

    @app.post("/api/v1/station/close")
    def close_station(request: Request, x_rp1_client_id: str | None = Header(default=None),
                      x_rp1_operator_token: str | None = Header(default=None),
                      x_rp1_lease_generation: int | None = Header(default=None)):
        require_token(x_rp1_operator_token)
        if not x_rp1_client_id:
            raise HTTPException(422, "缺少工位窗口身份")
        try:
            hub.close_station(owner_id(request, x_rp1_client_id), x_rp1_lease_generation)
        except StationUnavailable as exc:
            raise HTTPException(503, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(409, detail=str(exc)) from exc
        return {"ok": True, "result": {"released": True}}

    @app.get("/api/v1/plc/snapshot")
    def plc_snapshot(include_history: bool = True) -> dict[str, Any]:
        return hub.plc.snapshot(include_history=include_history)

    @app.get("/api/v1/platform/options")
    def platform_options(
        x_rp1_operator_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        require_token(x_rp1_operator_token)
        return {"ok": True, "result": hub._platform.options()}

    @app.get("/api/v1/platform/samples")
    def platform_samples(x_rp1_operator_token: str | None = Header(default=None)) -> dict[str, Any]:
        require_token(x_rp1_operator_token)
        return {"ok": True, "result": hub._platform.samples()}

    @app.get("/api/v1/software-updates/check")
    def software_update_check(x_rp1_operator_token: str | None = Header(default=None)) -> dict[str, Any]:
        require_token(x_rp1_operator_token)
        try:
            return {"ok": True, "result": hub.software_updates.check()}
        except Exception as exc:
            # A separate optional channel: unavailable updates must not fail
            # platform login, presence, or any control operation.
            return {"ok": False, "result": {"available": False, "reason": str(exc)}}

    def motor_observation(request: Request, client_id: str | None, index: int):
        runtime = hub.session(owner_id(request, client_id))
        snapshot = runtime._invoke(("snapshot", "get_snapshot"))
        if hasattr(snapshot, "to_dict"):
            snapshot = snapshot.to_dict()
        for row in snapshot.get("motor_versions", []):
            if row.get("index") == index:
                return row
        raise ValueError("当前窗口未读取到所选电机实际版本")

    def maintenance(request, client_id):
        from factory_hmi.core.motor_maintenance import ModuleFirmwareMaintenance
        from factory_hmi.core.motor_ota_transport import write_firmware, read_version
        from .motor_maintenance import authorize, artifact
        runtime = hub.session(owner_id(request, client_id))
        service = runtime.controller
        if not hasattr(service, "maintenance_targets"):
            raise ValueError("当前服务不支持模块固件维护")
        with service._lifecycle_lock:
            service._require_open()
            if service._maintenance is None:
                class Reservation:
                    def __init__(self):
                        self.guard_owned = False
                        self.transport = None

                    def __enter__(self):
                        if not app.state.motor_maintenance_guard.acquire(blocking=False):
                            raise RuntimeError("本机已有另一个模块固件维护任务")
                        self.guard_owned = True
                        service.maintenance_ready()
                        self.transport = service.controller.backend.maintenance_transport()
                        self.transport.__enter__()
                        return self

                    def close(self):
                        # A failed transport close retains both claims for an
                        # explicit cancel/close retry; no finally-release here.
                        if self.transport is not None:
                            self.transport.close()
                            self.transport = None
                        if self.guard_owned:
                            app.state.motor_maintenance_guard.release()
                            self.guard_owned = False

                    def __exit__(self, exc_type, exc, traceback):
                        self.close()

                service._maintenance = ModuleFirmwareMaintenance(
                    service.data_root / "motor-maintenance", service.maintenance_targets,
                    lambda: service.controller.backend.motor_versions(),
                    lambda: authorize(hub.motor_firmware),
                    lambda release_id, row: artifact(hub.motor_firmware, release_id, row),
                    Reservation, write_firmware, read_version,
                    authorize_local=runtime.authorize_local_maintenance)
        return runtime, service, service._maintenance

    app.state.motor_maintenance_guard = threading.Lock()

    @app.get("/api/v1/motor-maintenance")
    def maintenance_status(request: Request, x_rp1_client_id: str | None = Header(default=None),
                           x_rp1_operator_token: str | None = Header(default=None), local: bool = False):
        require_token(x_rp1_operator_token)
        try:
            runtime, service, task = maintenance(request, x_rp1_client_id)
            local_allowed = local and local_maintenance_allowed(request, x_rp1_client_id)
            actor = ({**runtime.local_maintenance_actor, "lease_owner": owner_id(request, x_rp1_client_id)}
                     if local_allowed else None) if local else task.authorize()
            from .motor_maintenance import visible_job
            job = visible_job(task, actor)
            from .motor_maintenance import cached_releases, cached_109_releases
            from factory_hmi.core.motor_maintenance import confirmed_legacy_108, digest, generation_for_target
            observed = {r["index"]: r for r in service.controller.backend.motor_versions()}
            targets = service.maintenance_targets()
            configuration = digest(targets)
            for row in targets:
                observation = observed.get(row["index"], {})
                generation = generation_for_target(row, observation)
                numeric_108 = generation is None and confirmed_legacy_108(row, observation)
                row.update(observation=observation, firmware_generation=generation,
                           cached_releases=[], upgrade_109_releases=[])
                if numeric_108:
                    row.update(confirmed_firmware_generation=108,
                               firmware_confirmation_source="local_numeric_evidence")
                    if not local:
                        row["eligibility_error"] = "请切换到本机维护方式，使用已签名的 0.1.8 OTA 映射"
                # Polling during a job needs no repeated disk/openssl lookups.
                if job["active"]:
                    continue
                try:
                    choices = cached_releases(hub.motor_firmware, observation)
                    if not numeric_108:
                        row["cached_releases"] = choices
                    if generation == 108 or local and numeric_108:
                        row["upgrade_109_releases"] = cached_109_releases(
                            hub.motor_firmware, observation, choices)
                        if not row["upgrade_109_releases"]:
                            row["eligibility_error"] = ("缺少适用 0.1.8 的签名 109 固件或 OTA 映射" if numeric_108
                                                        else "本机尚无适配此电机的签名 109 固件；请导入或从平台下载")
                except (ValueError, OSError) as exc:
                    row["eligibility_error"] = str(exc)
            return {"ok": True, "result": {"targets": targets, "job": job,
                                            "configuration_sha256": configuration,
                                            "scan_required": not service.controller.backend.connected,
                                            "write_authorized": not local or local_allowed}}
        except (ValueError, RuntimeError, OSError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/v1/motor-maintenance/{action}")
    def maintenance_action(action: str, payload: dict, request: Request,
                           x_rp1_client_id: str | None = Header(default=None),
                           x_rp1_operator_token: str | None = Header(default=None), local: bool = False):
        if local:
            require_local_maintenance(request, x_rp1_client_id)
        def perform(runtime):
            _, service, task = maintenance(request, x_rp1_client_id)
            with service._lifecycle_lock:
                service._require_open()
                if action in {"preview", "start"} and service._parameters is not None and service._parameters.active:
                    raise RuntimeError("当前实例正在维护参数")
                if action == "preview":
                    service.maintenance_ready()
                    if not service.controller.backend.connected:
                        raise ValueError("电机扫描连接已关闭，请点击刷新版本后再更新")
                    return task.preview(payload["selections"], mode=payload.get("mode"),
                                        configuration_sha256=payload.get("configuration_sha256"), local=local)
                if action == "start":
                    service.maintenance_ready()
                    return task.start(payload["preview_id"], payload.get("confirmed"), local=local)
                if action == "confirm-power-and-readback":
                    return task.confirm_power_and_readback(payload["job_id"], payload.get("confirmed"), local=local)
                if action == "acknowledge":
                    if payload.get("confirmed") is not True:
                        raise ValueError("需人工明确确认已重新上下电")
                    return task.acknowledge(payload["job_id"], local=local)
                if action == "readback":
                    return task.readback(payload["job_id"], local=local)
                if action == "cancel":
                    task._require_job(payload["job_id"], local=local)
                    return task.cancel()
                raise ValueError("未知的固件维护动作")
        try:
            # Lock order: account transition -> lease -> service -> task.
            # Login/logout use this same outer boundary before cancellation and
            # revocation. The worker never takes it, so cancellation can join.
            # Heartbeat uses neither this boundary nor the service/task locks.
            with hub.diagnostics.login_lock:
                return mutate(request, x_rp1_client_id, x_rp1_operator_token, perform, require_active_lease=local)
        except (KeyError, TypeError) as exc:
            raise HTTPException(status_code=422, detail="维护请求字段不完整") from exc

    def parameters(request, client_id):
        from factory_hmi.core.motor_parameters import ModuleParameterMaintenance
        from factory_hmi.core.motor_parameter_transport import read_parameter, write_parameter
        from factory_hmi.core.motor_ota_transport import read_version
        from .motor_parameters import Templates, LocalTemplates
        from .motor_maintenance import authorize
        runtime = hub.session(owner_id(request, client_id))
        service = runtime.controller
        if not hasattr(service, "maintenance_targets"):
            raise ValueError("当前实例不支持参数维护")
        with service._lifecycle_lock:
            service._require_open()
            if service._parameters is None:
                class Reservation:
                    def __init__(self):
                        self.guard_owned = False
                        self.transport = None
                    def __enter__(self):
                        if not app.state.motor_maintenance_guard.acquire(blocking=False):
                            raise RuntimeError("本机已有固件或参数维护任务")
                        self.guard_owned = True
                        service.maintenance_ready()
                        self.transport = service.controller.backend.maintenance_transport()
                        self.transport.__enter__()
                        return self
                    def close(self):
                        if self.transport is not None:
                            self.transport.close()
                            self.transport = None
                        if self.guard_owned:
                            app.state.motor_maintenance_guard.release()
                            self.guard_owned = False
                    def __exit__(self, *args):
                        self.close()
                templates = Templates(hub.motor_firmware)
                local_templates = LocalTemplates(hub.motor_firmware, root=hub.data_root / "motor-parameter-templates")
                service._parameters = ModuleParameterMaintenance(
                    service.data_root / "motor-parameters", service.maintenance_targets,
                    lambda: service.controller.backend.motor_versions(),
                    lambda: authorize(hub.motor_firmware), templates.get,
                    Reservation, write_parameter, read_parameter, read_version,
                    pn_quarantine_root=service.report_manager.data_root / 'pn-quarantine',
                    authorize_local=runtime.authorize_local_maintenance,
                    local_template=local_templates.get)
        return runtime, service, service._parameters

    @app.get("/api/v1/motor-parameters")
    def parameters_status(request: Request, x_rp1_client_id: str | None = Header(default=None),
                          x_rp1_operator_token: str | None = Header(default=None), local: bool = False):
        require_token(x_rp1_operator_token)
        try:
            runtime, service, task = parameters(request, x_rp1_client_id)
            local_allowed = local and local_maintenance_allowed(request, x_rp1_client_id)
            actor = ({**runtime.local_maintenance_actor, "lease_owner": owner_id(request, x_rp1_client_id)}
                     if local_allowed else None) if local else task.authorize()
            from .motor_maintenance import visible_job
            from factory_hmi.core.motor_maintenance import confirmed_legacy_108, digest, generation_for_target
            observed = {r["index"]: r for r in service.controller.backend.motor_versions()}
            targets = service.maintenance_targets()
            configuration = digest(targets)
            for row in targets:
                observation = observed.get(row["index"], {})
                generation = generation_for_target(row, observation)
                if generation is None and generation_for_target(row, observation, require_protocol=False) == 108:
                    generation = 108
                if local and generation is None and confirmed_legacy_108(row, observation):
                    generation = 108
                row.update(observation=observation, firmware_generation=generation)
            return {"ok": True, "result": {"targets": targets,
                                            "job": visible_job(task, actor),
                                            "configuration_sha256": configuration,
                                            "write_authorized": not local or local_allowed}}
        except (ValueError, RuntimeError, OSError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.get("/api/v1/motor-parameters/local-targets/{model}")
    def local_target_values(model: str, request: Request, x_rp1_client_id: str | None = Header(default=None),
                            x_rp1_operator_token: str | None = Header(default=None)):
        require_token(x_rp1_operator_token)
        require_local_maintenance(request, x_rp1_client_id)
        from factory_hmi.core.local_motor_targets import LocalMotorTargets
        try:
            store = LocalMotorTargets(hub.data_root / "motor-parameter-templates")
            return {"ok": True, "result": store.profile(model)}
        except (ValueError, OSError) as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.put("/api/v1/motor-parameters/local-targets/{model}")
    def save_local_target_values(model: str, payload: dict, request: Request,
                                 x_rp1_client_id: str | None = Header(default=None),
                                 x_rp1_operator_token: str | None = Header(default=None)):
        require_token(x_rp1_operator_token)
        require_local_maintenance(request, x_rp1_client_id)
        if set(payload) != {"revision", "values"}:
            raise HTTPException(422, "仅接受当前编辑版本和该型号的目标值")
        from factory_hmi.core.local_motor_targets import LocalMotorTargets
        if not app.state.motor_maintenance_guard.acquire(blocking=False):
            raise HTTPException(409, "请等待本机维护任务结束后再保存目标")
        try:
            store = LocalMotorTargets(hub.data_root / "motor-parameter-templates")
            return {"ok": True, "result": store.save(model, payload["revision"], payload["values"])}
        except (ValueError, OSError) as exc:
            raise HTTPException(409, str(exc)) from exc
        finally:
            app.state.motor_maintenance_guard.release()

    @app.get("/api/v1/motor-parameters/{index}/templates")
    def parameter_templates(index: int, request: Request, x_rp1_client_id: str | None = Header(default=None),
                            x_rp1_operator_token: str | None = Header(default=None), local: bool = False):
        require_token(x_rp1_operator_token)
        from .motor_parameters import Templates, LocalTemplates
        if local:
            require_local_maintenance(request, x_rp1_client_id)
        try:
            templates = (LocalTemplates(hub.motor_firmware, root=hub.data_root / "motor-parameter-templates")
                         if local else Templates(hub.motor_firmware))
            return {"ok": True, "result": {"templates": templates.query(motor_observation(request, x_rp1_client_id, index))}}
        except (ValueError, RuntimeError, OSError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/v1/motor-parameters/import")
    def parameter_import(payload: dict, request: Request, x_rp1_client_id: str | None = Header(default=None),
                         x_rp1_operator_token: str | None = Header(default=None)):
        require_token(x_rp1_operator_token)
        require_local_maintenance(request, x_rp1_client_id)
        from .motor_parameters import LocalTemplates
        path = payload.get("manifest_path")
        if not isinstance(path, str) or not path:
            raise HTTPException(422, "请选择本机签名参数模板")
        try:
            templates = LocalTemplates(hub.motor_firmware, root=hub.data_root / "motor-parameter-templates")
            if not app.state.motor_maintenance_guard.acquire(blocking=False):
                raise ValueError("请等待本机维护任务结束后再导入模板")
            try:
                return {"ok": True, "result": templates.install(path)}
            finally:
                app.state.motor_maintenance_guard.release()
        except (ValueError, RuntimeError, OSError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/v1/motor-parameters/{action}")
    def parameter_action(action: str, payload: dict, request: Request,
                         x_rp1_client_id: str | None = Header(default=None),
                         x_rp1_operator_token: str | None = Header(default=None), local: bool = False):
        if local:
            require_local_maintenance(request, x_rp1_client_id)
        def perform(runtime):
            _, service, task = parameters(request, x_rp1_client_id)
            with service._lifecycle_lock:
                service._require_open()
                if action in {"read", "read-reference", "preview", "start"}:
                    service.maintenance_ready()
                    if service._maintenance is not None and service._maintenance.active:
                        raise RuntimeError("当前实例正在维护固件")
                if action == "read":
                    return task.read(payload["selections"], configuration_sha256=payload.get("configuration_sha256"), local=local)
                if action == "read-reference":
                    return task.read_reference(payload["indices"], payload["configuration_sha256"], local=local)
                if action == "preview":
                    if "selections" not in payload:
                        return task.preview(payload["read_job_id"], local=local)
                    if not isinstance(payload["selections"], list):
                        raise ValueError("请选择需要更新的电机")
                    return task.preview(payload["read_job_id"], selections=payload["selections"], local=local)
                if action == "start": return task.start(payload["preview_id"], payload.get("confirmed"), local=local)
                if action == "acknowledge":
                    if payload.get("confirmed") is not True: raise ValueError("需人工明确确认重新上下电")
                    return task.acknowledge(payload["job_id"], local=local)
                if action == "readback": return task.readback(payload["job_id"], local=local)
                if action == "cancel":
                    task._require_job(payload["job_id"], local=local)
                    return task.cancel()
                raise ValueError("未知参数维护动作")
        try:
            with hub.diagnostics.login_lock:
                return mutate(request, x_rp1_client_id, x_rp1_operator_token, perform, require_active_lease=local)
        except (KeyError, TypeError) as exc:
            raise HTTPException(status_code=422, detail="参数维护请求字段不完整") from exc

    @app.get("/api/v1/motor-firmware/{index}/releases")
    def motor_releases(index: int, request: Request, x_rp1_client_id: str | None = Header(default=None),
                       x_rp1_operator_token: str | None = Header(default=None)):
        require_token(x_rp1_operator_token)
        try:
            return {"ok": True, "result": hub.motor_firmware.check(motor_observation(request, x_rp1_client_id, index))}
        except (ValueError, RuntimeError, OSError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.get("/api/v1/motor-firmware/{index}/cached-releases")
    def motor_cached_releases(index: int, request: Request, x_rp1_client_id: str | None = Header(default=None),
                              x_rp1_operator_token: str | None = Header(default=None)):
        require_token(x_rp1_operator_token)
        from .motor_maintenance import cached_releases
        try:
            observation = motor_observation(request, x_rp1_client_id, index)
            releases = cached_releases(hub.motor_firmware, observation, verify_bytes=True)
            return {"ok": True, "result": {"releases": [{"manifest": item} for item in releases]}}
        except (ValueError, RuntimeError, OSError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/v1/motor-firmware/{index}/import")
    def motor_import(index: int, payload: dict, request: Request, x_rp1_client_id: str | None = Header(default=None),
                     x_rp1_operator_token: str | None = Header(default=None)):
        require_token(x_rp1_operator_token)
        require_local_maintenance(request, x_rp1_client_id)
        path = payload.get("manifest_path")
        if not isinstance(path, str) or not path:
            raise HTTPException(422, "请选择本机签名固件清单")
        try:
            observation = motor_observation(request, x_rp1_client_id, index)
            if not app.state.motor_maintenance_guard.acquire(blocking=False):
                raise ValueError("请等待本机维护任务结束后再导入固件")
            try:
                return {"ok": True, "result": hub.motor_firmware.import_signed_release(path, observation)}
            finally:
                app.state.motor_maintenance_guard.release()
        except (ValueError, RuntimeError, OSError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/v1/motor-firmware/{index}/{release_id}/download")
    def motor_download(index: int, release_id: str, request: Request, x_rp1_client_id: str | None = Header(default=None),
                       x_rp1_operator_token: str | None = Header(default=None)):
        require_token(x_rp1_operator_token)
        try:
            return {"ok": True, "result": hub.motor_firmware.download(release_id, motor_observation(request, x_rp1_client_id, index))}
        except (ValueError, RuntimeError, OSError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.get("/api/v1/motor-firmware-resources/releases")
    def motor_resource_releases(x_rp1_operator_token: str | None = Header(default=None)):
        require_token(x_rp1_operator_token)
        try:
            return {"ok": True, "result": hub.motor_firmware_resources.check()}
        except (ValueError, RuntimeError, OSError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/v1/motor-firmware-resources/{release_id}/download")
    def motor_resource_download(release_id: str, x_rp1_operator_token: str | None = Header(default=None)):
        require_token(x_rp1_operator_token)
        try:
            return {"ok": True, "result": hub.motor_firmware_resources.download(release_id)}
        except (ValueError, RuntimeError, OSError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/v1/software-updates/{release_id}/download")
    def software_update_download(release_id: str, x_rp1_operator_token: str | None = Header(default=None)) -> dict[str, Any]:
        require_token(x_rp1_operator_token)
        try:
            return {"ok": True, "result": hub.software_updates.download(release_id)}
        except (ValueError, RuntimeError, OSError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.get("/api/v1/software-updates/installation-readiness")
    def software_update_readiness(x_rp1_operator_token: str | None = Header(default=None)) -> dict[str, Any]:
        require_token(x_rp1_operator_token)
        try:
            hub.software_updates._session()
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"ok": True, "result": installation_readiness(hub)}

    @app.exception_handler(PlcRequestConflict)
    async def plc_request_conflict(_request: Request, exc: PlcRequestConflict) -> JSONResponse:
        snapshot = await asyncio.to_thread(hub.plc.snapshot)
        return JSONResponse(status_code=409, content={"detail": {
            "code": exc.code, "message": str(exc), "snapshot": snapshot,
        }})

    def plc_mutate(operation: str, body: PlcOperatorRequest, client_id: str | None,
                   token: str | None, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        require_token(token)
        readonly_enable = operation == "connect" and hub.plc.read_only is True
        if monitor_only and operation not in {"stop", "all-stop", "disconnect"} and not readonly_enable:
            raise HTTPException(status_code=403, detail="更新后的监控实例禁止控制设备；请正常退出后启动常规实例。")
        # Register authenticated safety intent before entering the PLC lock.
        # A close that has not started must yield too, not just an active one.
        # Endpoint schema and coordinator identity/revision checks still apply
        # before any device write; other operations cannot set this intent.
        safety = (hub.plc.shutdown_safety_request()
                  if operation in {"stop", "all-stop"} and client_id and body.request_id
                  else nullcontext())
        with safety:
            return hub.plc.coordination.execute(
                operation, payload or {}, user=body.user, client_id=client_id,
                request_id=body.request_id, expected_epoch=body.expected_epoch,
                expected_revision=body.expected_revision,
            )

    @app.post("/api/v1/plc/connect")
    def plc_connect(
        body: PlcOperatorRequest,
        x_rp1_client_id: str | None = Header(default=None),
        x_rp1_operator_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        return plc_mutate("connect", body, x_rp1_client_id, x_rp1_operator_token)

    @app.post("/api/v1/plc/disconnect")
    def plc_disconnect(
        body: PlcOperatorRequest,
        x_rp1_client_id: str | None = Header(default=None),
        x_rp1_operator_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        return plc_mutate("disconnect", body, x_rp1_client_id, x_rp1_operator_token)

    @app.post("/api/v1/plc/start")
    def plc_start(
        body: PlcStartRequest,
        x_rp1_client_id: str | None = Header(default=None),
        x_rp1_operator_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        return plc_mutate("start", body, x_rp1_client_id, x_rp1_operator_token, {"channels": body.channels, "voltage": body.voltage, "current": body.current})

    @app.post("/api/v1/plc/stop")
    def plc_stop(
        body: PlcOperatorRequest,
        x_rp1_client_id: str | None = Header(default=None),
        x_rp1_operator_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        return plc_mutate("stop", body, x_rp1_client_id, x_rp1_operator_token)

    @app.post("/api/v1/plc/all-stop")
    def plc_all_stop(
        body: PlcOperatorRequest,
        x_rp1_client_id: str | None = Header(default=None),
        x_rp1_operator_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        return plc_mutate("all-stop", body, x_rp1_client_id, x_rp1_operator_token)

    @app.post("/api/v1/plc/reset-fault")
    def plc_reset_fault(
        body: PlcOperatorRequest,
        x_rp1_client_id: str | None = Header(default=None),
        x_rp1_operator_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        return plc_mutate("reset-fault", body, x_rp1_client_id, x_rp1_operator_token)

    @app.post("/api/v1/plc/channels/{channel}")
    def plc_channel(
        channel: int,
        body: PlcChannelRequest,
        x_rp1_client_id: str | None = Header(default=None),
        x_rp1_operator_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        if channel not in {1, 2, 3, 4}:
            raise HTTPException(status_code=422, detail="channel must be in [1, 4]")
        return plc_mutate("channel", body, x_rp1_client_id, x_rp1_operator_token, {"channel": channel, "enabled": body.enabled})

    @app.post("/api/v1/plc/setpoints")
    def plc_setpoints(
        body: PlcSetpointRequest,
        x_rp1_client_id: str | None = Header(default=None),
        x_rp1_operator_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        return plc_mutate("setpoints", body, x_rp1_client_id, x_rp1_operator_token, {"voltage": body.voltage, "current": body.current})

    @app.get("/api/v1/configs")
    def configs() -> dict[str, Any]:
        return {"items": hub.current().config_profiles()}

    @app.post("/api/v1/config/preview")
    def preview_config(
        body: ConfigPreviewRequest,
        request: Request,
        x_rp1_client_id: str | None = Header(default=None),
        x_rp1_operator_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        require_token(x_rp1_operator_token)
        runtime = (
            hub.session(owner_id(request, x_rp1_client_id))
            if x_rp1_client_id
            else hub.current()
        )
        return {"ok": True, "result": runtime.preview_config(body)}

    @app.post("/api/v1/config/upload")
    async def upload_config(
        request: Request,
        x_filename: str = Header(),
        x_rp1_limb: str = Header(),
        x_rp1_client_id: str | None = Header(default=None),
        x_rp1_operator_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        require_token(x_rp1_operator_token)
        runtime = hub.session(owner_id(request, x_rp1_client_id))
        filename = Path(x_filename).name
        if Path(filename).suffix.lower() not in {".yaml", ".yml"}:
            raise HTTPException(
                status_code=400,
                detail="motor configuration filename must end with .yaml or .yml",
            )
        body = await request.body()
        if not body or len(body) > 1024 * 1024:
            raise HTTPException(
                status_code=413,
                detail="motor configuration must be 1 byte to 1 MiB",
            )
        runtime.config_root.mkdir(parents=True, exist_ok=True)
        target = runtime.config_root / filename
        temporary = target.with_name(f".{target.stem}.part{target.suffix}")
        temporary.write_bytes(body)
        try:
            result = runtime.preview_config(
                ConfigPreviewRequest(config_path=str(temporary), limb=x_rp1_limb)
            )
        except (ValueError, RuntimeError) as exc:
            temporary.unlink(missing_ok=True)
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        temporary.replace(target)
        result["config_path"] = f"uploaded/{target.name}"
        return {"ok": True, "result": result}

    @app.get("/api/v1/can/status")
    def can_status(
        request: Request,
        x_rp1_client_id: str | None = Header(default=None),
        x_rp1_operator_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        require_token(x_rp1_operator_token)
        runtime = hub.session(owner_id(request, x_rp1_client_id))
        return {
            "ok": True,
            "result": _json_result(runtime._invoke(("can_status",))),
        }

    @app.get("/api/v1/can/interfaces")
    def can_interfaces(
        request: Request,
        x_rp1_client_id: str | None = Header(default=None),
        x_rp1_operator_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        require_token(x_rp1_operator_token)
        runtime = (
            hub.session(owner_id(request, x_rp1_client_id))
            if x_rp1_client_id
            else hub.current()
        )
        result = runtime._invoke(("can_interfaces",))
        if not isinstance(result, dict):
            raise HTTPException(status_code=500, detail="invalid CAN discovery result")
        owners = hub.interface_owners()
        items = []
        for raw in result.get("items", []):
            item = dict(raw) if isinstance(raw, dict) else {}
            item["owner"] = owners.get(str(item.get("interface", "")))
            items.append(item)
        result = dict(result)
        result["items"] = items
        return {"ok": True, "result": result}

    def quick_for(runtime, owner):
        if runtime.quick is None:
            runtime.quick = QuickRun(runtime, hub, owner)
        return runtime.quick

    @app.get("/api/v1/quick/profiles")
    def quick_profiles():
        return {"items": quick_catalog()}

    @app.get("/api/v1/quick/status")
    def quick_status(request: Request, x_rp1_client_id: str | None = Header(default=None)):
        owner = owner_id(request, x_rp1_client_id)
        runtime = hub.session(owner)
        return quick_for(runtime, owner).snapshot()

    @app.post("/api/v1/quick/prepare")
    def quick_prepare(body: QuickPrepareRequest, request: Request,
                      x_rp1_client_id: str | None = Header(default=None),
                      x_rp1_operator_token: str | None = Header(default=None)):
        owner = owner_id(request, x_rp1_client_id)
        def operation(runtime):
            quick = quick_for(runtime, owner)
            if quick.snapshot()['active']:
                raise RuntimeError('请先结束当前快速验证')
            try:
                return quick.prepare(body.profile, body.interfaces, body.backend)
            except Exception as exc:
                quick._state('fault', str(exc), active=False)
                raise
        return mutate(request, x_rp1_client_id, x_rp1_operator_token, operation, claim=True)

    @app.post("/api/v1/quick/start")
    def quick_start(body: QuickStartRequest, request: Request,
                    x_rp1_client_id: str | None = Header(default=None),
                    x_rp1_operator_token: str | None = Header(default=None)):
        owner = owner_id(request, x_rp1_client_id)
        return mutate(request, x_rp1_client_id, x_rp1_operator_token,
            lambda runtime: quick_for(runtime, owner).start(body.duration_hours, body.physical_estop_confirmed, body.sample_id,
                power_source=body.power_source, completion_mode=body.completion_mode,
                parking_pose_confirmed=body.parking_pose_confirmed, data_domain=body.data_domain,
                bench_id=body.bench_id, operator_id=body.operator_id),
            motion_command=True)

    @app.post("/api/v1/quick/end")
    def quick_end(request: Request,
                  x_rp1_client_id: str | None = Header(default=None),
                  x_rp1_operator_token: str | None = Header(default=None)):
        owner = owner_id(request, x_rp1_client_id)
        return mutate(request, x_rp1_client_id, x_rp1_operator_token,
            lambda runtime: quick_for(runtime, owner).end(), motion_command=True)

    @app.post("/api/v1/quick/abort")
    def quick_abort(request: Request,
                    x_rp1_client_id: str | None = Header(default=None),
                    x_rp1_operator_token: str | None = Header(default=None)):
        owner = owner_id(request, x_rp1_client_id)
        return mutate(request, x_rp1_client_id, x_rp1_operator_token,
            lambda runtime: quick_for(runtime, owner).abort(), preempt_motion=True)

    @app.post("/api/v1/zero/rp")
    def rp_zero(
        body: RpZeroRequest, request: Request,
        x_rp1_client_id: str | None = Header(default=None),
        x_rp1_operator_token: str | None = Header(default=None),
    ):
        return mutate(
            request, x_rp1_client_id, x_rp1_operator_token,
            lambda runtime: runtime._invoke(("rp_zero",), body.model_dump()),
            require_active_lease=True, action_receipt_only=True, motion_command=True,
        )

    @app.post("/api/v1/motor-chain")
    def motor_chain(
        body: ChainAction, request: Request,
        x_rp1_client_id: str | None = Header(default=None),
        x_rp1_operator_token: str | None = Header(default=None),
    ):
        return mutate(
            request, x_rp1_client_id, x_rp1_operator_token,
            lambda runtime: runtime._invoke(("chain_action",), body.action, body.revision,
                                            body.model_dump(exclude={"action", "revision"})),
            require_active_lease=True, action_receipt_only=body.action == "scan",
            motion_command=body.action != "scan",
        )

    @app.post("/api/v1/configure")
    def configure(
        body: ConfigureRequest,
        request: Request,
        x_rp1_client_id: str | None = Header(default=None),
        x_rp1_operator_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        return mutate(
            request,
            x_rp1_client_id,
            x_rp1_operator_token,
            lambda runtime: hub.configure(
                owner_id(request, x_rp1_client_id),
                runtime,
                body,
            ),
            claim=True,
        )

    def simple_route(
        path: str,
        method_names: tuple[str, ...],
        *,
        release: bool = False,
        preempt_motion: bool = False,
    ) -> None:
        def endpoint(
            request: Request,
            x_rp1_client_id: str | None = Header(default=None),
            x_rp1_operator_token: str | None = Header(default=None),
        ) -> dict[str, Any]:
            owner = owner_id(request, x_rp1_client_id)
            def release_after_command():
                if release:
                    hub.release_session(owner)
                if "can_disconnect" in method_names or "clear_configuration" in method_names:
                    hub.release_interfaces(hub._key(owner))

            return mutate(
                request,
                x_rp1_client_id,
                x_rp1_operator_token,
                lambda runtime: runtime._invoke(method_names),
                preempt_motion=preempt_motion,
                motion_command=not preempt_motion,
                after_command=release_after_command,
            )

        app.post(path, name=path.rsplit("/", 1)[-1])(endpoint)

    simple_route("/api/v1/connect", ("connect",))
    simple_route(
        "/api/v1/configuration/clear",
        ("clear_configuration",),
        release=True,
    )
    simple_route("/api/v1/can/disconnect", ("can_disconnect",))
    simple_route("/api/v1/can/recover", ("can_recover",))
    simple_route("/api/v1/motors/discover", ("discover_motors",))

    @app.post("/api/v1/motor-versions/refresh")
    def request_motor_version_refresh(request: Request, x_rp1_client_id: str | None = Header(default=None),
                                      x_rp1_operator_token: str | None = Header(default=None)):
        if not x_rp1_client_id or not x_rp1_client_id.strip():
            raise HTTPException(422, "缺少工位窗口身份")
        return mutate(request, x_rp1_client_id, x_rp1_operator_token,
                      lambda runtime: runtime._invoke(("request_motor_version_refresh",)),
                      require_active_lease=True, action_receipt_only=True)

    @app.get("/api/v1/motor-versions/refresh")
    def motor_version_refresh_status(request: Request, x_rp1_client_id: str | None = Header(default=None),
                                     x_rp1_operator_token: str | None = Header(default=None)):
        require_token(x_rp1_operator_token)
        if not x_rp1_client_id or not x_rp1_client_id.strip():
            raise HTTPException(422, "缺少工位窗口身份")
        runtime = hub.session(owner_id(request, x_rp1_client_id), create=False)
        if runtime is None:
            raise HTTPException(404, "工位已关闭，请重新连接并扫描")
        try:
            result = runtime._invoke(("motor_version_refresh_status",))
        except (ValueError, RuntimeError) as exc:
            raise HTTPException(409, detail=str(exc)) from exc
        return {"ok": True, "result": result}

    simple_route("/api/v1/motors/reset-fault", ("reset_motor_fault",))
    simple_route("/api/v1/motors/disable", ("disable_motors", "disable"), preempt_motion=True)
    simple_route("/api/v1/disconnect", ("disconnect",), release=True, preempt_motion=True)
    simple_route("/api/v1/arm", ("arm",))
    simple_route("/api/v1/playback/pause", ("pause",))
    simple_route("/api/v1/playback/resume", ("resume",))
    simple_route("/api/v1/playback/stop", ("finish",))
    simple_route("/api/v1/playback/next", ("prepare_next_run",))
    simple_route("/api/v1/playback/reset", ("reset", "reset_to_default"))
    simple_route("/api/v1/playback/disable", ("disable", "emergency_disable"), preempt_motion=True)
    simple_route("/api/v1/manual/stop", ("manual_stop",))
    @app.post("/api/v1/zero/all")
    def zero_all_motors(
        request: Request, body: ZeroAssembly | None = None,
        x_rp1_client_id: str | None = Header(default=None),
        x_rp1_operator_token: str | None = Header(default=None),
    ):
        context = {"assembly": body.model_dump()} if body else {}
        return mutate(
            request, x_rp1_client_id, x_rp1_operator_token,
            lambda runtime: runtime._invoke(("zero_all_motors",), **context),
            require_active_lease=bool(context), motion_command=True,
        )

    simple_route("/api/v1/zero/read", ("zero_read",))
    simple_route("/api/v1/zero/skip", ("zero_skip",))
    simple_route("/api/v1/zero/abort", ("zero_abort",))

    @app.post("/api/v1/can/connect")
    def connect_can(
        request: Request,
        body: CanConnectRequest | None = None,
        x_rp1_client_id: str | None = Header(default=None),
        x_rp1_operator_token: str | None = Header(default=None),
    ):
        bindings = (
            None
            if body is None or body.bus_bindings is None
            else [item.model_dump() for item in body.bus_bindings]
        )
        owner = owner_id(request, x_rp1_client_id)
        if body is None or body.command_id is None:
            response = mutate(
                request, x_rp1_client_id, x_rp1_operator_token,
                lambda runtime: hub.connect_can(owner, runtime, bindings),
                action_receipt_only=True,
            )
            # Legacy clients can render the verified CAN evidence as a partial snapshot.
            return {**response, "snapshot": response["result"]}

        require_token(x_rp1_operator_token)
        if monitor_only or hub.shutdown.snapshot()["state"] != "running":
            raise HTTPException(409, "当前网关不接受新的 CAN 连接")
        if body.expected_config_revision is None or body.expected_lease_generation is None:
            raise HTTPException(422, "请先刷新工位配置版本和控制代次")
        runtime = hub.session(owner, create=False)
        command_id = body.command_id
        generation = body.expected_lease_generation
        payload = {"expected_config_revision": body.expected_config_revision,
                   "expected_lease_generation": generation, "bus_bindings": bindings}
        with runtime._motion_epoch_guard:
            epoch = runtime._motion_epoch
        def operation(current: GatewayRuntime):
            if current is not runtime or hub.shutdown.snapshot()["state"] != "running":
                raise LeaseConflict("工位已关闭或正在退出，连接命令已取消")
            with current._motion_epoch_guard:
                if current._motion_epoch != epoch or current._motion_interrupts_pending:
                    raise LeaseConflict("已有新的安全操作，原连接命令已取消")
            return hub.connect_can(owner, current, bindings,
                                   expected_config_revision=body.expected_config_revision,
                                   command_id=command_id, lease_generation=generation)

        def execute():
            return mutate(request, x_rp1_client_id, x_rp1_operator_token, operation,
                          action_receipt_only=True, expected_lease_generation=generation)["result"]

        receipt = runtime.can_connect_commands.submit(owner, command_id, payload, execute)
        return JSONResponse({"ok": True, "result": receipt},
                            status_code=202 if receipt["status"] == "pending" else 200,
                            headers={"Cache-Control": "no-store"})

    @app.get("/api/v1/can/connect/receipts/{command_id}")
    def can_connect_receipt(command_id: str, request: Request,
                            x_rp1_client_id: str | None = Header(default=None),
                            x_rp1_operator_token: str | None = Header(default=None)):
        require_token(x_rp1_operator_token)
        if re.fullmatch(r"[A-Za-z0-9._-]{8,128}", command_id) is None:
            raise HTTPException(422, "连接请求编号无效")
        owner = owner_id(request, x_rp1_client_id)
        runtime = hub.session(owner, create=False)
        return JSONResponse({"ok": True, "result": runtime.can_connect_commands.get(owner, command_id)},
                            headers={"Cache-Control": "no-store"})

    @app.post("/api/v1/motors/enable")
    def enable_motors(
        body: EnableMotorsRequest,
        request: Request,
        x_rp1_client_id: str | None = Header(default=None),
        x_rp1_operator_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        return mutate(
            request,
            x_rp1_client_id,
            x_rp1_operator_token,
            lambda runtime: runtime._invoke(
                ("enable_motors",),
                physical_estop_confirmed=body.physical_estop_confirmed,
            ),
            motion_command=True,
        )

    @app.post("/api/v1/trajectory/import")
    def import_trajectory(
        body: TrajectoryImportRequest,
        request: Request,
        x_rp1_client_id: str | None = Header(default=None),
        x_rp1_operator_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        return mutate(
            request,
            x_rp1_client_id,
            x_rp1_operator_token,
            lambda runtime: runtime.import_trajectory(body.path),
        )

    @app.post("/api/v1/trajectory/upload")
    async def upload_trajectory(
        request: Request,
        x_filename: str = Header(),
        x_rp1_client_id: str | None = Header(default=None),
        x_rp1_operator_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        require_token(x_rp1_operator_token)
        owner = owner_id(request, x_rp1_client_id)
        runtime = hub.session(owner)
        try:
            runtime.lease.refresh(owner)
        except LeaseConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        filename = Path(x_filename).name
        if not filename.lower().endswith(".npz"):
            raise HTTPException(
                status_code=400, detail="trajectory filename must end with .npz"
            )
        temporary, received_bytes = await receive_trajectory(
            request, runtime.trajectory_root, trajectory_limit,
        )
        target = runtime.trajectory_root / filename

        def import_in_worker() -> tuple[Any, dict[str, Any]]:
            with runtime._lease_guard:
                runtime.lease.refresh(owner)
                hub.device_access.check_arm_command(owner, request.url.path)
                previous = temporary.with_suffix(".previous")
                if target.exists():
                    target.replace(previous)
                try:
                    temporary.replace(target)
                    result = runtime.import_trajectory(str(target))
                except BaseException:
                    target.unlink(missing_ok=True)
                    if previous.exists():
                        previous.replace(target)
                    raise
                else:
                    previous.unlink(missing_ok=True)
                runtime.lease.refresh(owner)
                return result, runtime.snapshot()

        try:
            result, snapshot = await run_in_threadpool(import_in_worker)
        except (ValueError, RuntimeError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        finally:
            temporary.unlink(missing_ok=True)
        logger.info(
            "trajectory upload completed: owner=%s filename=%s bytes=%d limit=%d",
            owner, filename, received_bytes, trajectory_limit,
        )
        return {
            "ok": True,
            "result": _json_result(result),
            "snapshot": snapshot,
        }

    @app.get("/api/v1/playback/commands/{command_id}")
    def start_receipt(command_id: str, request: Request,
                      x_rp1_client_id: str | None = Header(default=None),
                      x_rp1_operator_token: str | None = Header(default=None)) -> dict[str, Any]:
        require_token(x_rp1_operator_token)
        # Read-only lookup in the caller's own station; no lease claim/refresh.
        runtime = hub.session(owner_id(request, x_rp1_client_id))
        return runtime._invoke(("start_receipt",), command_id)

    @app.post("/api/v1/playback/start")
    def start(
        body: PlaybackStartRequest,
        request: Request,
        x_rp1_client_id: str | None = Header(default=None),
        x_rp1_operator_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        return mutate(
            request,
            x_rp1_client_id,
            x_rp1_operator_token,
            lambda runtime: runtime._invoke(("start",), **body.model_dump()),
            motion_command=True,
        )

    def require_limit_runtime(request, client_id, token):
        require_token(token)
        require_local_maintenance(request, client_id)
        runtime = hub.session(owner_id(request, client_id), create=False)
        if runtime._process is None:
            raise HTTPException(status_code=409, detail="真机限位试点要求独立工位进程")
        return runtime

    @app.get("/api/v1/limit-probe")
    def limit_probe_status(request: Request, report: bool = False, preparation_id: str | None = None,
                           x_rp1_client_id: str | None = Header(default=None),
                           x_rp1_operator_token: str | None = Header(default=None)):
        runtime = require_limit_runtime(request, x_rp1_client_id, x_rp1_operator_token)
        try:
            if preparation_id is not None:
                return {"ok": True, "result": runtime._invoke(("limit_module_preparation",), preparation_id)}
            return {"ok": True, "result": runtime._invoke(("limit_probe_status",), report=report)}
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/v1/limit-probe/{action}")
    def limit_probe_action(action: Literal["preview", "reset"], body: LimitProbeRequest, request: Request,
                           x_rp1_client_id: str | None = Header(default=None),
                           x_rp1_operator_token: str | None = Header(default=None)):
        require_limit_runtime(request, x_rp1_client_id, x_rp1_operator_token)
        payload = body.model_dump(exclude={"digest", "confirmed"} if action == "preview" else set())
        return mutate(request, x_rp1_client_id, x_rp1_operator_token,
                      lambda runtime: runtime._invoke(("limit_probe_" + action,), **payload),
                      motion_command=action == "reset", require_active_lease=True)

    @app.post("/api/v1/limit-probe-start")
    def limit_probe_start(body: LimitProbeStartRequest, request: Request,
                          x_rp1_client_id: str | None = Header(default=None),
                          x_rp1_operator_token: str | None = Header(default=None)):
        require_limit_runtime(request, x_rp1_client_id, x_rp1_operator_token)
        return mutate(request, x_rp1_client_id, x_rp1_operator_token,
                      lambda runtime: runtime._invoke(("limit_probe_start",), body.digest),
                      motion_command=True, require_active_lease=True)

    @app.post("/api/v1/limit-module/{action}")
    def limit_module_action(action: Literal["preview", "start"], body: LimitModuleRequest, request: Request,
                            x_rp1_client_id: str | None = Header(default=None),
                            x_rp1_operator_token: str | None = Header(default=None)):
        require_limit_runtime(request, x_rp1_client_id, x_rp1_operator_token)
        payload = body.model_dump(exclude={"digest", "confirmed"} if action == "preview" else set(), exclude_none=True)
        if action == "start":
            payload["digest"] = body.digest
        operation = "prepare" if action == "preview" and body.preparation_id else action
        return mutate(request, x_rp1_client_id, x_rp1_operator_token,
                      lambda runtime: runtime._invoke(("limit_module_" + operation,), **payload),
                      action_receipt_only=body.preparation_id is not None,
                      motion_command=action == "start", require_active_lease=True)

    @app.post("/api/v1/manual/move")
    def manual_move(
        body: ManualMoveRequest,
        request: Request,
        x_rp1_client_id: str | None = Header(default=None),
        x_rp1_operator_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        return mutate(
            request,
            x_rp1_client_id,
            x_rp1_operator_token,
            lambda runtime: runtime._invoke(
                ("manual_move",),
                targets_deg=body.targets_deg,
                speed_deg_s=body.speed_deg_s,
            ),
            motion_command=True,
        )

    @app.get("/api/v1/records/current.csv")
    def current_record(
        request: Request,
        x_rp1_client_id: str | None = Header(default=None),
        x_rp1_operator_token: str | None = Header(default=None),
    ) -> FileResponse:
        require_token(x_rp1_operator_token)
        runtime = hub.session(owner_id(request, x_rp1_client_id))
        try:
            path = runtime._invoke(("record_file",))
        except (ValueError, RuntimeError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        if not isinstance(path, Path):
            path = Path(str(path))
        return FileResponse(
            path,
            media_type="text/csv",
            filename=path.name,
        )

    @app.get("/api/v1/platform/bench")
    def read_bench(
        x_rp1_operator_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        require_token(x_rp1_operator_token)
        path = hub.data_root / "bench-code"
        code = path.read_text(encoding="utf-8").strip() if path.is_file() else ""
        return {"ok": True, "bench_code": code}

    @app.post("/api/v1/platform/bench")
    def write_bench(
        body: BenchCodeRequest,
        x_rp1_operator_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        require_token(x_rp1_operator_token)
        path = hub.data_root / "bench-code"
        path.parent.mkdir(parents=True, exist_ok=True)
        code = body.bench_code.strip().upper()
        with hub._platform._lock:
            if hub._platform._identity and hub._platform._bench != code:
                raise HTTPException(409, "台架与登录会话绑定，请重新登录验证新台架。")
            tmp = path.with_name(".bench-" + secrets.token_hex(8))
            try:
                tmp.write_text(code + "\n", encoding="utf-8")
                os.replace(tmp, path)
            finally:
                tmp.unlink(missing_ok=True)
        return {"ok": True, "bench_code": code}

    def cancel_account_maintenance():
        with hub._lock:
            services = [r.controller for r in hub._sessions.values()]
        for service in services:
            for task in (getattr(service, "_maintenance", None), getattr(service, "_parameters", None)):
                if task is not None and task.active and not task.snapshot().get("local"):
                    task.cancel()

    @app.post("/api/v1/platform/login")
    def platform_login(
        body: PlatformLoginRequest,
        request: Request,
        x_rp1_client_id: str | None = Header(default=None),
        x_rp1_operator_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        require_token(x_rp1_operator_token)
        owner = owner_id(request, x_rp1_client_id)
        runtime = hub.session(owner)
        with hub.diagnostics.login_lock:
            cancel_account_maintenance()
            hub.diagnostics.revoke()
            try:
                result = runtime.platform_login(body)
            except PlatformLoginError as exc:
                raise HTTPException(status_code=exc.gateway_status, detail=exc.detail) from None
            with hub._platform._lock:
                uploader = hub._platform._uploader
                if hub._platform._mode == "reliability_v1" and uploader is not None:
                    hub.diagnostics.bind(uploader.client, owner, result["operator"], body.station_id or "")
        return {"ok": True, "result": result}

    @app.post("/api/v1/platform/logout")
    def platform_logout(
        request: Request,
        x_rp1_client_id: str | None = Header(default=None),
        x_rp1_operator_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        require_token(x_rp1_operator_token)
        runtime = hub.session(owner_id(request, x_rp1_client_id))
        with hub.diagnostics.login_lock:
            cancel_account_maintenance()
            hub.diagnostics.revoke()
            result = runtime.platform_logout()
        return {"ok": True, "result": result}

    @app.post("/api/v1/diagnostics/{action}")
    async def diagnostic_action(
        action: str, request: Request,
        x_rp1_client_id: str | None = Header(default=None),
        x_rp1_operator_token: str | None = Header(default=None),
        x_rp1_diagnostic_generation: str | None = Header(default=None),
        x_rp1_diagnostic_upload_id: str | None = Header(default=None),
    ) -> dict[str, Any]:
        require_token(x_rp1_operator_token)
        owner = owner_id(request, x_rp1_client_id)
        raw = bytearray()
        async for chunk in request.stream():
            raw.extend(chunk)
            if len(raw) > (32 * 1024**2 if action == "upload" else 128000):
                raise HTTPException(413, "诊断请求过大。")
        try:
            if action == "upload":
                from urllib.parse import unquote
                encoded = request.headers.get("x-filename-utf8")
                filename = unquote(encoded, encoding="utf-8", errors="strict") if encoded is not None else None
                payload = {"generation": x_rp1_diagnostic_generation}
                if x_rp1_diagnostic_upload_id is not None: payload["upload_id"] = x_rp1_diagnostic_upload_id
                result = await run_in_threadpool(hub.diagnostics.call, owner, action, payload,
                                                bytes(raw), request.headers.get("content-type", ""), filename)
            else:
                import json
                payload = json.loads(raw or b"{}")
                if not isinstance(payload, dict):
                    raise ValueError("invalid diagnostic payload")
                result = await run_in_threadpool(hub.diagnostics.call, owner, action, payload)
            return {"ok": True, "result": result}
        except (ValueError, TypeError) as exc:
            raise HTTPException(422, "诊断请求格式无效。") from exc

    @app.get("/api/v1/executions")
    def execution_history(
        request: Request,
        limit: int = Query(default=100, ge=1, le=1000),
        offset: int = Query(default=0, ge=0),
        start_at: str = "",
        end_at: str = "",
        sn: str = Query(default="", max_length=200),
        data_domain: str = Query(default="", pattern=r"^(?:RESEARCH|FACTORY|UNCLASSIFIED)?$"),
        bench: str = Query(default="", max_length=64),
        x_rp1_client_id: str | None = Header(default=None),
        x_rp1_operator_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        require_token(x_rp1_operator_token)
        runtime = hub.session(owner_id(request, x_rp1_client_id))
        try:
            result = runtime._invoke(("execution_history_page",), limit, offset=offset,
                                   start_at=start_at, end_at=end_at, sn=sn, data_domain=data_domain, bench=bench)
            identity = runtime._platform.confirmation()["expected_operator"]
            for item in result.get("items", []):
                owner = item.pop("_submission_owner", "")
                item["waiting_for_owner"] = bool(owner and owner != identity)
            return result
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @app.get("/api/v1/executions/export.csv")
    def export_execution_history(
        request: Request, start_at: str = "", end_at: str = "", sn: str = Query(default="", max_length=200),
        data_domain: str = Query(default="", pattern=r"^(?:RESEARCH|FACTORY|UNCLASSIFIED)?$"), bench: str = Query(default="", max_length=64),
        x_rp1_client_id: str | None = Header(default=None),
        x_rp1_operator_token: str | None = Header(default=None),
    ) -> StreamingResponse:
        require_token(x_rp1_operator_token)
        runtime = hub.session(owner_id(request, x_rp1_client_id))
        try:
            items = runtime._invoke(("iter_execution_history",), start_at=start_at, end_at=end_at, sn=sn, data_domain=data_domain, bench=bench)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        from factory_hmi.standard_record_export import standard_history_csv
        return StreamingResponse(standard_history_csv(items), media_type="text/csv; charset=utf-8",
                                 headers={"Content-Disposition": 'attachment; filename="rp1-test-records.csv"',
                                          "X-RP1-CSV-Schema": "rp1-test-record-v2",
                                          "Cache-Control": "no-store"})

    @app.get("/api/v1/records/location")
    def execution_location(
        request: Request, test_id: str = "",
        x_rp1_client_id: str | None = Header(default=None),
        x_rp1_operator_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        require_token(x_rp1_operator_token)
        runtime = hub.session(owner_id(request, x_rp1_client_id))
        try:
            return {"result": runtime._invoke(("execution_location",), test_id)}
        except (ValueError, RuntimeError, FileNotFoundError) as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get("/api/v1/executions/{test_id}/local-corrections")
    def execution_local_corrections(test_id: str, request: Request,
        x_rp1_client_id: str | None = Header(default=None),
        x_rp1_operator_token: str | None = Header(default=None)):
        require_token(x_rp1_operator_token)
        runtime = hub.session(owner_id(request, x_rp1_client_id))
        try:
            return {'ok': True, 'result': runtime._invoke(('execution_local_corrections',), test_id)}
        except (ValueError, OSError, KeyError, TypeError) as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.post("/api/v1/executions/{test_id}/local-corrections")
    def save_local_correction(test_id: str, body: LocalCorrectionRequest, request: Request,
        x_rp1_client_id: str | None = Header(default=None),
        x_rp1_operator_token: str | None = Header(default=None)):
        require_token(x_rp1_operator_token)
        owner = owner_id(request, x_rp1_client_id)
        runtime = hub.session(owner)
        try:
            return {'ok': True, 'result': runtime.correct_execution_locally(test_id, body, owner)}
        except (ValueError, OSError, KeyError, TypeError) as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.get("/api/v1/executions/{test_id}/summary")
    def execution_summary(
        test_id: str,
        request: Request,
        x_rp1_client_id: str | None = Header(default=None),
        x_rp1_operator_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        require_token(x_rp1_operator_token)
        runtime = hub.session(owner_id(request, x_rp1_client_id))
        try:
            summary = runtime._invoke(("execution_summary",), test_id)
            return {**summary, "confirmation": {**runtime._platform.confirmation(),
                "record_version": (summary.get("review_context") or {}).get("record_version", "")}}
        except (ValueError, RuntimeError, FileNotFoundError) as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get("/api/v1/executions/{test_id}/analysis-revisions")
    def execution_analysis_revisions(
        test_id: str, request: Request,
        x_rp1_client_id: str | None = Header(default=None),
        x_rp1_operator_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        require_token(x_rp1_operator_token)
        runtime = hub.session(owner_id(request, x_rp1_client_id))
        try:
            return runtime._invoke(("execution_analysis_versions",), test_id)
        except (ValueError, RuntimeError, FileNotFoundError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    def execution_file(
        test_id: str,
        request: Request,
        client_id: str | None,
        token: str | None,
        method: str,
        media_type: str,
    ) -> FileResponse:
        require_token(token)
        runtime = hub.session(owner_id(request, client_id))
        try:
            path = runtime._invoke((method,), test_id)
        except (ValueError, RuntimeError, FileNotFoundError) as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        resolved = path if isinstance(path, Path) else Path(str(path))
        return FileResponse(
            resolved,
            media_type=media_type,
            filename=resolved.name,
        )

    @app.get("/api/v1/executions/{test_id}/report")
    def execution_report(
        test_id: str,
        request: Request,
        x_rp1_client_id: str | None = Header(default=None),
        x_rp1_operator_token: str | None = Header(default=None),
    ) -> FileResponse:
        return execution_file(
            test_id,
            request,
            x_rp1_client_id,
            x_rp1_operator_token,
            "execution_report_file",
            "text/markdown",
        )

    @app.get("/api/v1/executions/{test_id}/bundle")
    def execution_bundle(
        test_id: str,
        request: Request,
        x_rp1_client_id: str | None = Header(default=None),
        x_rp1_operator_token: str | None = Header(default=None),
    ) -> FileResponse:
        return execution_file(
            test_id,
            request,
            x_rp1_client_id,
            x_rp1_operator_token,
            "execution_bundle_file",
            "application/gzip",
        )

    @app.get("/api/v1/executions/{test_id}/sync")
    def execution_sync_status(
        test_id: str,
        request: Request,
        x_rp1_client_id: str | None = Header(default=None),
        x_rp1_operator_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        require_token(x_rp1_operator_token)
        runtime = hub.session(owner_id(request, x_rp1_client_id))
        return runtime._invoke(("sync_status",), test_id)

    @app.post("/api/v1/executions/rebuild")
    async def rebuild_execution(
        body: ExecutionActionRequest,
        request: Request,
        x_rp1_client_id: str | None = Header(default=None),
        x_rp1_operator_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        require_token(x_rp1_operator_token)
        runtime = hub.session(owner_id(request, x_rp1_client_id))
        try:
            result = await asyncio.to_thread(
                runtime.rebuild_execution,
                body.test_id,
                body.reason,
            )
        except (ValueError, RuntimeError, FileNotFoundError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"ok": True, "result": result}

    @app.post("/api/v1/executions/submit")
    def submit_execution(
        body: ExecutionActionRequest,
        request: Request,
        x_rp1_client_id: str | None = Header(default=None),
        x_rp1_operator_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        require_token(x_rp1_operator_token)
        runtime = hub.session(owner_id(request, x_rp1_client_id))
        try:
            result = runtime.submit_execution(
                body.test_id,
                confirmation={key: getattr(body, key) for key in
                              ("expected_operator", "expected_session", "expected_bench", "record_version")},
                reason=body.reason,
                verified_status=body.verified_status,
                operator_summary=body.operator_summary,
                review={
                    "tester": body.tester,
                    "bench": body.bench,
                    "outcome": body.outcome,
                    "notes": body.notes,
                    "analysis": body.analysis,
                    "verified_status": body.verified_status,
                    "station_id": body.station_id,
                    "discrepancy_reason": body.discrepancy_reason,
                    "test_name": body.test_name,
                    "actual_object": body.actual_object,
                } if body.verified_status else None,
            )
        except (ValueError, RuntimeError, FileNotFoundError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"ok": True, "result": result}

    @app.post("/api/v1/executions/import-history")
    def import_history(body: HistoryImportRequest, request: Request,
        x_rp1_client_id: str | None = Header(default=None),
        x_rp1_operator_token: str | None = Header(default=None)) -> dict[str, Any]:
        require_token(x_rp1_operator_token)
        runtime = hub.session(owner_id(request, x_rp1_client_id))
        try:
            result = runtime._invoke(("import_history",), body.paths, body.model_dump(exclude={"paths"}))
        except (ValueError, RuntimeError, OSError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"ok": True, "items": result}

    @app.post("/api/v1/executions/retry")
    def retry_execution(
        body: ExecutionActionRequest,
        request: Request,
        x_rp1_client_id: str | None = Header(default=None),
        x_rp1_operator_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        require_token(x_rp1_operator_token)
        runtime = hub.session(owner_id(request, x_rp1_client_id))
        try:
            result = runtime.submit_execution(body.test_id, retry=True)
        except (ValueError, RuntimeError, FileNotFoundError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"ok": True, "result": result}

    @app.post("/api/v1/lease/heartbeat")
    def heartbeat(
        request: Request,
        x_rp1_client_id: str | None = Header(default=None),
        x_rp1_operator_token: str | None = Header(default=None),
        x_rp1_lease_generation: int | None = Header(default=None),
    ) -> dict[str, Any]:
        require_token(x_rp1_operator_token)
        owner = owner_id(request, x_rp1_client_id)
        runtime = hub.session(owner, create=not hub.isolate_stations)
        try:
            if x_rp1_lease_generation is None:
                raise LeaseConflict("lease heartbeat requires generation; update the desktop client")
            runtime.lease.refresh(owner, generation=x_rp1_lease_generation, require_active=True)
        except LeaseConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"ok": True, "lease": runtime.lease_snapshot()}

    @app.post("/api/v1/lease/protective-stop/disable")
    def disable_protective_stop(request: Request, body: dict[str, Any],
                               x_rp1_client_id: str | None = Header(default=None),
                               x_rp1_operator_token: str | None = Header(default=None)):
        require_token(x_rp1_operator_token)
        if monitor_only:raise HTTPException(403, "监控实例禁止设备控制")
        if body.get("mechanical_support_confirmed") is not True:
            raise HTTPException(422, "请先确认机构已可靠支撑，失能将撤去阻尼")
        owner = owner_id(request, x_rp1_client_id)
        runtime = hub.session(owner, create=False)
        with runtime._lease_guard:
            lease = runtime.lease.snapshot()
            generation = body.get("generation")
            if (lease.owner != owner or not lease.revoked or isinstance(generation,bool)
                    or not isinstance(generation,int) or generation != lease.generation):
                raise HTTPException(409, "保护停止身份或控制代次不匹配")
            observe = getattr(runtime.controller,"protective_damping_snapshot",None)
            status = observe() if callable(observe) else None
            if not isinstance(status,dict) or status.get("active") is not True:
                raise HTTPException(409, "当前没有活动的保护阻尼")
            if runtime._process is not None:
                hub.device_access.tools.stop_owner(owner)
                runtime._process.disable_protection()
            else:
                runtime._invoke(("disable_motors",))
                runtime._cleanup_job = None
                if not runtime._safe_release():raise HTTPException(409, runtime._cleanup_error)
        return {"ok":True,"lease":runtime.lease_snapshot()}

    @app.post("/api/v1/lease/recover")
    def recover_lease(request: Request,
                      x_rp1_client_id: str | None = Header(default=None),
                      x_rp1_operator_token: str | None = Header(default=None)) -> dict[str, Any]:
        require_token(x_rp1_operator_token)
        runtime = hub.session(owner_id(request, x_rp1_client_id), create=False)
        with runtime._lease_guard:
            cleanup = runtime.lease_snapshot().get("cleanup_error") if runtime._process else runtime._cleanup_error
            if cleanup is None:
                raise HTTPException(status_code=409, detail="no quarantined cleanup to retry")
            if not runtime._safe_release():
                raise HTTPException(status_code=409, detail=runtime._cleanup_error)
        return {"ok": True, "lease": runtime.lease_snapshot()}

    @app.post("/api/v1/zero/prepare")
    def zero_prepare(
        body: ZeroPrepareRequest,
        request: Request,
        x_rp1_client_id: str | None = Header(default=None),
        x_rp1_operator_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        return mutate(
            request,
            x_rp1_client_id,
            x_rp1_operator_token,
            lambda runtime: runtime._invoke(("zero_prepare",), body.motor_index),
        )

    @app.post("/api/v1/zero/motor")
    def zero_motor(
        body: ZeroMotorRequest,
        request: Request,
        x_rp1_client_id: str | None = Header(default=None),
        x_rp1_operator_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        return mutate(
            request,
            x_rp1_client_id,
            x_rp1_operator_token,
            lambda runtime: runtime._invoke(
                ("zero_motor",), body.motor_index,
                **({"assembly": body.assembly.model_dump()} if body.assembly else {}),
            ),
            require_active_lease=bool(body.assembly), motion_command=True,
        )

    @app.post("/api/v1/zero/confirm")
    def zero_confirm(
        body: ZeroConfirmRequest,
        request: Request,
        x_rp1_client_id: str | None = Header(default=None),
        x_rp1_operator_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        return mutate(
            request,
            x_rp1_client_id,
            x_rp1_operator_token,
            lambda runtime: runtime._invoke(
                ("zero_confirm",),
                allow_on_fault=body.allow_on_fault,
            ),
        )

    @app.websocket("/ws/status")
    async def status_socket(websocket: WebSocket) -> None:
        expected = os.environ.get("RP1_FACTORY_OPERATOR_TOKEN", "").strip()
        supplied = websocket.query_params.get("token", "")
        if expected and supplied != expected:
            await websocket.close(code=1008, reason="invalid operator token")
            return
        client_id = websocket.query_params.get("client_id", "").strip()
        try:
            runtime = hub.session(client_id) if client_id else hub.current()
        except HTTPException as exc:
            await websocket.close(code=1008, reason=str(exc.detail))
            return
        await websocket.accept()
        period = 1.0 / max(1.0, runtime.status_rate_hz)
        try:
            sequence = 0
            empty_slots = 0
            while True:
                if runtime.display is None:
                    snapshot = await asyncio.to_thread(runtime.snapshot)
                    await websocket.send_json(snapshot)
                    await asyncio.sleep(period)
                    continue
                frame = runtime.display.latest(max_age_s=1.0)
                if frame is not None:
                    empty_slots = 0
                    if frame.sequence != sequence:
                        await asyncio.wait_for(websocket.send_text(frame.text), timeout=1)
                        sequence = frame.sequence
                else:
                    empty_slots += 1
                    if empty_slots * period > 4:
                        await websocket.close(code=1013)
                        return
                try:
                    if (await asyncio.wait_for(websocket.receive(), timeout=period))["type"] == "websocket.disconnect":
                        return
                except TimeoutError:
                    pass
        except (WebSocketDisconnect, TimeoutError):
            return

    @app.post("/api/v1/report-jobs/{job_id}/cancel")
    def cancel_report(job_id: str, request: Request, x_rp1_client_id: str | None = Header(default=None), x_rp1_operator_token: str | None = Header(default=None)):
        require_token(x_rp1_operator_token)
        runtime = hub.session(owner_id(request, x_rp1_client_id), create=False)
        from factory_hmi.core.report_jobs import cancel_report_job
        try:return cancel_report_job(runtime.controller.report_manager.data_root, job_id)
        except ValueError as exc:raise HTTPException(404,str(exc)) from exc

    from .preview import attach_preview
    attach_preview(app, hub, require_token, owner_id)
    return app
