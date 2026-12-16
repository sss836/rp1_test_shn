"""Exclusive motor backends for Linux hardware and deterministic tests."""

from __future__ import annotations

from .lro_fixed_profiles import fixed_profile
from .torque_estimation import estimate as estimate_torque

import math
import logging
import copy
import threading
import time
from dataclasses import replace
from abc import ABC, abstractmethod
from typing import Any, Callable, Iterable

import numpy as np

from factory_hmi.models import MotorSample, MotorZeroResult
from scripts.rp1_limb_common import (
    RP_SLOTS,
    ChainMotorEntry,
    check_lro_chain_handles,
    validate_rp_buses,
    validate_rp_command,
)
from .control_watchdog import CommandWatchdog
from .motor_versions import MotorVersions, decode_version, firmware_generation
from .lro_local_evidence import LocalLegacyEvidence

from ._legacy import (
    MotorEntry,
    add_motors_python_paths,
    command_mit as legacy_command_mit,
    create_motor_driver,
)


class MotorBackendError(RuntimeError):
    pass


class BackendNotConnectedError(MotorBackendError):
    pass


class BackendInUseError(MotorBackendError):
    pass


class MotorSafetyError(MotorBackendError):
    pass


class MotorDisableError(MotorSafetyError):
    """One or more drives failed the current disable handshake."""

    def __init__(self, message, *, send_failed):
        super().__init__(message)
        self.send_failed = send_failed


class MotorProtocolPending(MotorBackendError):
    """Read-only protocol discovery is incomplete; no enable was sent."""


class _MaintenanceTransport:
    """Retryable ownership handle; close marks completion only after release."""
    def __init__(self, backend):
        self.backend = backend
        self.closed = False

    def __enter__(self):
        self.backend._begin_maintenance_transport(self)
        return self

    def close(self):
        if not self.closed:
            self.backend._finish_maintenance_transport(self)
            self.closed = True

    def __exit__(self, exc_type, exc, traceback):
        self.close()


_RESOURCE_LOCK = threading.Lock()
_RESOURCE_OWNERS: dict[str, int] = {}


class MotorBackend(ABC):
    """Thread-safe, exclusive connection to one configured motor group."""

    def __init__(self, entries: Iterable[MotorEntry]) -> None:
        self.entries = tuple(entries)
        if not self.entries:
            raise ValueError("motor backend requires at least one motor entry")
        self._lock = threading.RLock()
        self._connected = False
        self._chain_probe_owner = None
        self.rp_journal = None
        self._enabled = False
        self._claimed_resources: tuple[str, ...] = ()
        self._command_inhibit = threading.Event()
        self._inhibit_lock = threading.Lock()
        self._control_generation = 0
        self._control_generation_lock = threading.Lock()
        self._damping_owner_generation = None
        self._damping_owner = None
        self._damping_cancelled = threading.Event()
        self._command_watchdog: CommandWatchdog | None = None
        self._mit_dispatch = ("尚无 MIT 下发", 0., 0.)
        self._dispatch_owner = None
        self._dispatch_group = None
        self.last_mit_success_s = None
        self.pending_enable_motor_ids = ()
        self.control_stop_error: str | None = None
        self._versions = None

    def motor_versions(self) -> list[dict]:
        if self._versions is not None:
            return self._versions.snapshot(connected=self._connected)
        return [{k: v for k, v in MotorVersions._empty(e).items() if k != "_monotonic"}
                for e in self.entries]

    def version_query_events(self, since=None) -> list[dict]:
        versions = self._versions
        return versions.events_snapshot(since) if versions is not None else []

    def request_motor_version_refresh(self) -> dict:
        with self._lock:
            if self._enabled:
                raise ValueError("请先停止测试并失能电机，再刷新固件版本")
            if not self._connected or self._versions is None:
                raise ValueError("当前电机版本查询未运行，请先连接并扫描电机")
            return self._versions.request_refresh()

    def motor_version_refresh_status(self) -> dict:
        versions = self._versions
        status = getattr(versions, "refresh_status", None)
        if self._connected and callable(status):
            return status()
        return MotorVersions.idle_refresh(len(self.entries))

    @property
    def commands_inhibited(self) -> bool:
        return self._command_inhibit.is_set()

    def set_control_watchdog(self, timeout_s: float, on_fault: Any) -> None:
        def trip(message: str, generation: int) -> None:
            # Latch before acquiring any motor/controller lock. If a native
            # dispatch is stuck, future commands stay fenced when it returns.
            with self._inhibit_lock:
                if not self._command_watchdog.is_current(generation):
                    return
                self._command_inhibit.set()
                stage, since, previous_duration = self._mit_dispatch
                age = time.monotonic() - since if since else 0.
                message += f"，MIT 最近阶段 {stage}，距今 {age:.3f} s，上次成功调用耗时 {previous_duration:.3f} s"
                message += (f"; sender={self._dispatch_owner} sdk_group={self._dispatch_group}"
                            f" pending_enable_ids={self.pending_enable_motor_ids}")
                try:
                    on_fault(message)
                except Exception as exc:
                    self.control_stop_error = f"control fault notification failed: {exc}"
            try:
                with self._lock:
                    if not self._command_watchdog.is_current(generation):
                        return
                    self.disable()
            except Exception as exc:
                self.control_stop_error = str(exc)
            finally:
                logging.getLogger(__name__).error("%s", message)
        self._command_watchdog = CommandWatchdog(timeout_s, trip)

    @property
    def connected(self) -> bool:
        with self._lock:
            return self._connected

    @property
    def motors_enabled(self) -> bool:
        with self._lock:
            return self._enabled

    @property
    @abstractmethod
    def motors(self) -> list[Any]:
        """Raw motor handles used by the existing watchdog and recorder."""

    def _exclusive_resources(self) -> tuple[str, ...]:
        return ()

    def connect(self) -> None:
        """Backward-compatible transport-open plus motor-enable operation."""

        self.open_transport()
        try:
            self.enable_motors()
        except Exception:
            self.close_transport()
            raise

    def open_chain_probe(self, owner) -> None:
        """Claim a query-only connection. Closing drops handles without sending setup commands."""
        with self._lock:
            if (owner is None or self._chain_probe_owner is not None or self._enabled
                    or getattr(self, "_maintenance_active", False) or getattr(self, "_maintenance_quarantined", False)):
                raise BackendInUseError("只读扫描要求未使能、未被占用的电机链")
            if self._connected:
                if (getattr(self, "_host_enable_attempt_epoch", None) is not None
                        or getattr(self, "_disable_status_data", {}).get("motors")):
                    raise BackendInUseError("请先正常停止并断开控制连接，再使用只读扫描")
                if self._versions is not None:
                    # Only a never-enabled connection may be adopted. Stop its
                    # background reader before sharing the SDK's pending query.
                    self._versions.close()
                    self._versions = None
            self._chain_probe_owner = owner
            self._command_inhibit.set()
            try:
                if not self._connected:
                    self.open_transport()
            except BaseException:
                self._chain_probe_owner = None
                raise

    def open_transport(self) -> None:
        with self._lock:
            if getattr(self, "_maintenance_active", False) or getattr(self, "_maintenance_quarantined", False):
                raise BackendInUseError("firmware maintenance owns or quarantines this backend")
            if self._connected:
                raise BackendInUseError("this backend is already connected")
            resources = tuple(sorted(set(self._exclusive_resources())))
            with _RESOURCE_LOCK:
                conflicts = [
                    resource
                    for resource in resources
                    if resource in _RESOURCE_OWNERS
                    and _RESOURCE_OWNERS[resource] != id(self)
                ]
                if conflicts:
                    raise BackendInUseError(
                        "motor interface already owned: " + ", ".join(conflicts)
                    )
                for resource in resources:
                    _RESOURCE_OWNERS[resource] = id(self)
            self._claimed_resources = resources
            try:
                self._open_transport_impl()
            except Exception:
                self._release_resources()
                raise
            self._connected = True

    @property
    def first_command_deadline(self) -> float | None:
        return self._command_watchdog.first_deadline if self._command_watchdog else None

    def enable_motors(self) -> list[MotorSample] | None:
        with self._lock:
            if getattr(self, "_maintenance_quarantined", False):
                raise MotorSafetyError("maintenance transport close failed; normal disconnect recovery required")
            self._require_connected()
            if self._enabled:
                raise BackendInUseError("motors are already enabled")
            self.check_rp_zero_pending()
            self._prepare_enable()
            try:
                handshake = self._enable_motors_impl()
            except Exception:
                self._command_inhibit.set()
                cleanup_confirmed = False
                try:
                    self._disable_impl(None)
                    cleanup_confirmed = True
                except Exception as cleanup_error:
                    self.control_stop_error = str(cleanup_error)
                # A failed enable can leave a subset active. Do not turn a
                # failed rollback into a global disabled claim.
                self._enabled = not cleanup_confirmed
                raise
            self._mit_dispatch = ("等待首条 MIT 下发", time.monotonic(), 0.)
            self._dispatch_owner = self._dispatch_group = None
            self.last_mit_success_s = None
            self.pending_enable_motor_ids = tuple(entry.motor_id for entry in self.entries)
            self._enabled = True
            with self._control_generation_lock:self._control_generation += 1
            self._damping_owner = None
            with self._inhibit_lock:
                self._command_inhibit.clear()
                self.control_stop_error = None
                if self._command_watchdog is not None:
                    self._command_watchdog.arm()
            return handshake

    def prepare_motor_protocols(self, check_cancelled: Callable[[], None] | None = None) -> None:
        """Confirm any drive-specific control protocols before enabling motors."""

    def _prepare_enable(self):
        self.prepare_motor_protocols()

    def motor_protocols_pending(self) -> bool:
        """Whether initial background protocol observation is incomplete."""
        return False

    def disable_motors(self) -> None:
        self._revoke_damping()
        self._command_inhibit.set()
        if self._command_watchdog is not None:
            self._command_watchdog.disarm()
        with self._lock:
            self._require_connected()
            self._damping_owner = None
            if not self._enabled:
                return
            self._disable_impl(None)
            self._enabled = False

    def disconnect(self) -> None:
        self.close_transport()

    def disconnect_site_isolated(self) -> None:
        """Trusted shutdown entry only; ordinary callers use disconnect()."""
        self.close_transport()

    def close_transport(self) -> None:
        self._revoke_damping()
        if getattr(self, "_maintenance_active", False):
            raise BackendInUseError("cancel and join maintenance before closing transport")
        self._command_inhibit.set()
        if self._command_watchdog is not None:
            self._command_watchdog.disarm()
        with self._lock:
            self._damping_owner = None
            if not self._connected:
                self._release_resources()
                self._maintenance_owner = None
                return
            self._prepare_transport_release()
            self._close_transport_impl()
            self._chain_probe_owner = None
            self._connected = False
            self._maintenance_quarantined = False
            self._release_resources()
            self._maintenance_owner = None

    def maintenance_transport(self):
        """A retryable claim held through the caller's terminal persistence."""
        return _MaintenanceTransport(self)

    def _prepare_transport_release(self, *, maintenance: bool = False) -> None:
        """Stop before closing handles or transferring them to maintenance."""
        if self._enabled:
            self._disable_impl(None)
            self._enabled = False

    def _begin_maintenance_transport(self, owner):
        with self._lock:
            if self._chain_probe_owner is not None:
                raise BackendInUseError("请先断开只读电机链扫描")
            if self._enabled or getattr(self, "_maintenance_active", False) or getattr(self, "_maintenance_quarantined", False):
                raise MotorSafetyError("maintenance requires disabled motors and an idle backend")
            if self._connected:
                self._prepare_transport_release(maintenance=True)
            resources = tuple(sorted(set(self._exclusive_resources())))
            with _RESOURCE_LOCK:
                if any(_RESOURCE_OWNERS.get(r) not in (None, id(self)) for r in resources):
                    raise BackendInUseError("maintenance interface is owned by another station")
                for resource in resources:
                    _RESOURCE_OWNERS[resource] = id(self)
            self._claimed_resources = resources
            self._maintenance_active = True
            self._maintenance_owner = owner
            try:
                if self._connected:
                    self._close_transport_impl()
                    self._connected = False
            except Exception:
                # Keep ownership but allow a subsequent normal close to retry.
                self._maintenance_active = False
                self._maintenance_quarantined = True
                raise

    def _finish_maintenance_transport(self, owner):
        with self._lock:
            if getattr(self, "_maintenance_owner", None) is not owner:
                return
            if getattr(self, "_maintenance_quarantined", False):
                # An entry close failed; retry normal cleanup before releasing.
                self.close_transport()
            else:
                # Keep the active fence if releasing ownership itself fails.
                self._release_resources()
            self._maintenance_active = False
            self._maintenance_owner = None

    def _release_resources(self) -> None:
        with _RESOURCE_LOCK:
            for resource in self._claimed_resources:
                if _RESOURCE_OWNERS.get(resource) == id(self):
                    del _RESOURCE_OWNERS[resource]
        self._claimed_resources = ()

    def _require_connected(self) -> None:
        if self._chain_probe_owner is not None:
            raise MotorSafetyError("只读扫描期间不可使用常规电机接口，请先断开")
        if not self._connected:
            raise BackendNotConnectedError("motor backend is not connected")

    def _require_enabled(self) -> None:
        self._require_connected()
        if self._command_inhibit.is_set():
            raise MotorSafetyError("motor commands inhibited; explicit recovery and enable required")
        if not self._enabled:
            raise MotorSafetyError("motor command rejected while motors are disabled")

    def command_mit(
        self,
        target: np.ndarray | list[float],
        *,
        torque: np.ndarray | list[float] | None = None,
        kp_scale: float = 1.0,
        kd_scale: float = 1.0,
        expected_generation: int | None = None,
        dispatch_before: float | None = None,
        cancelled: threading.Event | None = None,
    ) -> None:
        target_array = np.asarray(target, dtype=np.float64).reshape(-1)
        if target_array.shape != (len(self.entries),):
            raise ValueError(
                f"MIT target must contain {len(self.entries)} values, got {target_array.size}"
            )
        if not np.all(np.isfinite(target_array)):
            raise ValueError("MIT target contains NaN or inf")
        torque_array = None
        if torque is not None:
            torque_array = np.asarray(torque, dtype=np.float64).reshape(-1)
            if torque_array.shape != target_array.shape:
                raise ValueError("MIT torque count does not match motor count")
            if not np.all(np.isfinite(torque_array)):
                raise ValueError("MIT torque contains NaN or inf")
        previous_duration = self._mit_dispatch[2]
        self._dispatch_owner = threading.current_thread().name
        self._dispatch_group = None
        self._mit_dispatch = ("等待设备锁", time.monotonic(), previous_duration)
        with self._lock:
            self._require_enabled()
            began = time.monotonic()
            if expected_generation is not None and self.control_generation != expected_generation:
                raise MotorSafetyError("控制代次已变化，首条指令已取消")
            if cancelled is not None and cancelled.is_set():
                raise MotorSafetyError("控制操作已取消，首条指令未下发")
            if dispatch_before is not None and began >= dispatch_before:
                raise MotorSafetyError("控制首帧已过期，未下发")
            self._mit_dispatch = ("调用电机后端", began, previous_duration)
            try:
                self._command_mit_impl(
                    target_array,
                    torque=torque_array,
                    kp_scale=float(kp_scale),
                    kd_scale=float(kd_scale),
                )
            except Exception as exc:
                self._mit_dispatch = (f"下发失败 {exc}", time.monotonic(), previous_duration)
                raise
            finished = time.monotonic()
            self.last_mit_success_s = finished
            self._mit_dispatch = ("下发已返回", finished, finished - began)
            if self._command_watchdog is not None:
                self._command_watchdog.touch()

    @property
    def control_generation(self):
        with self._control_generation_lock:return self._control_generation

    def _revoke_damping(self):
        self._damping_cancelled.set()
        with self._control_generation_lock:self._control_generation += 1

    def begin_protective_damping(self, expected_generation=None, *, limit_stop=None):
        """Fence normal commands; this never connects or enables a motor."""
        with self._lock:
            self._require_connected()
            if not self._enabled:
                raise MotorSafetyError("protective damping cannot enable disabled motors")
            if expected_generation is not None and expected_generation != self.control_generation:
                raise MotorSafetyError("protective damping request belongs to an old control generation")
            if self._damping_owner is not None and self._damping_cancelled.is_set():
                raise MotorSafetyError("protective damping was explicitly cancelled")
            if self._damping_owner is None:
                if self._command_inhibit.is_set():
                    raise MotorSafetyError("emergency inhibit cannot be overridden by damping")
                self._damping_owner = object()
                self._damping_limit_stop = limit_stop
                self._damping_owner_generation = self.control_generation
                self._damping_cancelled.clear()
            self._command_inhibit.set()
            return self._damping_owner

    def command_protective_damping(self, owner, kd: float = 1.0, *, feedback_deadline=None) -> None:
        # Absolute Kd, not a multiplier on the trajectory's configured gains.
        with self._lock:
            self._require_connected()
            if owner is None or owner is not self._damping_owner or not self._enabled or self._damping_cancelled.is_set() or self._damping_owner_generation != self.control_generation:
                raise MotorSafetyError("protective damping authority is no longer active")
            stop = self._damping_limit_stop
            if stop is not None and stop.is_set():
                raise MotorSafetyError("限位保护阻尼已被显式停止")
            if stop is not None and (feedback_deadline is None or not math.isfinite(feedback_deadline)
                                     or time.monotonic() >= feedback_deadline):
                raise MotorSafetyError("限位保护阻尼发送前反馈已过期")
            maximum = 2.0 if stop is not None else 1.0
            if not math.isfinite(kd) or not 0 < kd <= maximum:
                raise ValueError(f"protective damping Kd must be in (0, {maximum:g}]")
            self._command_protective_damping_impl(kd)
            if self._command_watchdog is not None:
                self._command_watchdog.touch()

    def _command_protective_damping_impl(self, kd: float) -> None:
        raise MotorSafetyError("backend does not support protective damping")

    def cancel_protective_damping(self) -> None:
        """Latch explicit cancellation without waiting behind native I/O."""
        self._revoke_damping()

    def disable_protective_owner(self, owner):
        with self._lock:
            if (owner is None or owner is not self._damping_owner
                    or self._damping_owner_generation != self.control_generation
                    or self._damping_cancelled.is_set()):
                return False
            self.disable_motors()
            return True

    def end_protective_damping(self, owner) -> None:
        with self._lock:
            if owner is self._damping_owner:
                self._damping_owner = None
        # Normal commands remain inhibited until an explicit fresh enable.

    def read_samples(self) -> list[MotorSample]:
        with self._lock:
            self._require_connected()
            samples = self._read_samples_impl()
            if len(samples) != len(self.entries):
                raise MotorBackendError(
                    f"backend returned {len(samples)} samples for {len(self.entries)} motors"
                )
            return samples

    def refresh_feedback(self) -> None:
        """Request read-only feedback without enabling motor torque."""

        with self._lock:
            self._require_connected()
            self._refresh_feedback_impl()

    def check_rp_zero_pending(self):
        if self.rp_journal is not None:
            self.rp_journal.check_enable(self.entries)

    def zero_motor(self, index: int, *, force_on_error: bool = False) -> bool:
        with self._lock:
            # Set-zero is a maintenance command and the LRO protocol requires
            # the drive to be unlocked/disabled before it is issued.
            self._require_connected()
            self._validate_index(index)
            return bool(
                self._zero_motor_impl(int(index), force_on_error=force_on_error)
            )

    def submit_motor_zero(self, index: int, *, force_on_error: bool = False) -> MotorZeroResult:
        if self.zero_motor(index, force_on_error=force_on_error):
            return MotorZeroResult.CONFIRMED
        return MotorZeroResult.UNCONFIRMED

    def clear_errors(self, index: int | None = None) -> None:
        with self._lock:
            self._require_connected()
            if index is not None:
                self._validate_index(index)
            self._clear_errors_impl(index)

    def disable_feedback(self) -> str:
        """No transport acknowledgement is available; command flags are not feedback."""
        return "unknown"

    def disable_status(self) -> dict:
        return {"state": self.disable_feedback(), "motors": []}

    def disable(self, index: int | None = None) -> None:
        self._revoke_damping()
        if index is None:
            self._command_inhibit.set()
            if self._command_watchdog is not None:
                self._command_watchdog.disarm()
        with self._lock:
            self._require_connected()
            self._damping_owner = None
            if index is not None:
                self._validate_index(index)
            self._disable_impl(index)
            if index is None:
                self._enabled = False

    def _validate_index(self, index: int) -> None:
        if isinstance(index, bool) or not 0 <= int(index) < len(self.entries):
            raise IndexError(f"motor index {index} is out of range")

    @abstractmethod
    def _open_transport_impl(self) -> None:
        pass

    @abstractmethod
    def _enable_motors_impl(self) -> list[MotorSample] | None:
        pass

    @abstractmethod
    def _close_transport_impl(self) -> None:
        pass

    @abstractmethod
    def _command_mit_impl(
        self,
        target: np.ndarray,
        *,
        torque: np.ndarray | None,
        kp_scale: float,
        kd_scale: float,
    ) -> None:
        pass

    @abstractmethod
    def _read_samples_impl(self) -> list[MotorSample]:
        pass

    def _refresh_feedback_impl(self) -> None:
        """Backend hook for a safe status request while motors are disabled."""

    @abstractmethod
    def _zero_motor_impl(self, index: int, *, force_on_error: bool) -> bool:
        pass

    @abstractmethod
    def _clear_errors_impl(self, index: int | None) -> None:
        pass

    @abstractmethod
    def _disable_impl(self, index: int | None) -> None:
        pass


def _optional_float(motor: Any, method: str) -> float:
    getter = getattr(motor, method, None)
    if getter is None:
        return float("nan")
    try:
        return float(getter())
    except Exception:
        return float("nan")


class MotorsPyBackend(MotorBackend):
    """Linux backend using the repository-bundled ``motors_py`` SDK."""

    _READ_ONLY_REFRESH_TYPES = frozenset({"DM", "LRO", "XYN", "RP"})
    _FEEDBACK_QUERY_TIMEOUT_S = 0.03
    _DISABLE_CONFIRM_TIMEOUT_S = .45
    _DISABLE_RETRY_INTERVAL_S = .06
    _DISABLE_MAX_ATTEMPTS = 3

    def __init__(self, entries: Iterable[MotorEntry], *, station_config=None,
                 local_evidence: LocalLegacyEvidence | None = None) -> None:
        super().__init__(entries)
        validate_rp_buses(self.entries)
        self._is_chain = any(isinstance(e, ChainMotorEntry) for e in self.entries)
        if (self._is_chain or getattr(station_config, "limb", None) == "motor_chain") and (
            not all(isinstance(e, ChainMotorEntry) for e in self.entries)
            or len({(e.motor_type, e.scan_only) for e in self.entries}) != 1
            or self.entries[0].motor_type not in {"LRO", "RP"}
            or station_config is not None and (
                station_config.limb != "motor_chain" or tuple(station_config.entries) != self.entries
            )
        ):
            raise MotorSafetyError("电机链驱动条目与工位配置不符")
        self._addressed_lro = self._is_chain and self.entries[0].motor_type == "LRO"
        self._rp_indices = tuple(i for i, e in enumerate(self.entries) if e.motor_type == "RP")
        self._local_evidence = None
        if station_config is not None and local_evidence is not None:
            from .motion_completion import configuration_sha256
            if (tuple(station_config.entries) == tuple(self.entries)
                    and station_config.limb == local_evidence.limb
                    and configuration_sha256(station_config) == local_evidence.configuration_sha256):
                self._local_evidence = local_evidence
        self._motors: list[Any] = []
        self._motors_py: Any = None
        self._last_command = np.full(len(self.entries), np.nan, dtype=np.float64)
        self.init_error_ids: list[int] = []
        self._last_response_counts: list[int | None] = [None] * len(self.entries)
        self._last_feedback_counts: list[int | None] = [None] * len(self.entries)
        self._last_feedback_at = np.zeros(len(self.entries), dtype=np.float64)
        self._last_mit_command_at = 0.0
        self._protocol_observation_lock = threading.Lock()
        self._protocol_observations: list[dict | None] = [None] * len(self.entries)
        self._protocol_conflicts: list[str | None] = [None] * len(self.entries)
        self._protocol_conflict = threading.Event()
        self._selected_protocols: list[str | None] = [None] * len(self.entries)
        self._selected_protocol_sources: list[str | None] = [None] * len(self.entries)
        self._enable_evidence = None
        self._configured_v103_protocols = {
            entry.lro_protocol.protocol for entry in self.entries if entry.lro_protocol_profile == "v1.03"
        }
        self._pending_motor_zero: set[int] = set()
        self._disable_status_data = {"state": "unknown", "motors": []}
        self._disable_confirmation_key = None
        self._enable_open_epoch = 0
        self._disable_confirmation_epoch = None
        self._host_enable_attempt_epoch = None

    def disable_motors(self) -> None:
        # The software flag may already be false after an old unconfirmed stop.
        # A repeated request must still reach the actual driver handles.
        self._revoke_damping()
        self._command_inhibit.set()
        if self._command_watchdog is not None:
            self._command_watchdog.disarm()
        with self._lock:
            self._require_connected()
            self._damping_owner = None
            self._disable_impl(None)
            self._enabled = False

    def disable_feedback(self) -> str:
        with self._lock:
            return self._disable_status_data["state"]

    def disable_status(self) -> dict:
        with self._lock:
            return copy.deepcopy(self._disable_status_data)

    def _prepare_transport_release(self, *, maintenance: bool = False) -> None:
        # Closing a software-disabled station must not hand still-enabled
        # native drives to maintenance or lose their handles. A previous
        # confirmed stop can be reused after power-off.
        if not maintenance and (self._chain_probe_owner is not None or self._can_release_read_only_transport()):
            self._disable_status_data = {"state": "unknown", "motors": [], "scope": "all",
                "read_only_release": True, "reused_confirmation": False,
                "enable_open_epoch": self._enable_open_epoch,
                "host_enable_attempt_epoch": self._host_enable_attempt_epoch,
                "release_reason": "read_only_transport", "release_requested_at_monotonic_s": time.monotonic()}
            return
        self.disable_motors()

    def _can_release_read_only_transport(self) -> bool:
        # This is explicit host-command provenance, not an inference from the
        # software enabled flag. No prior stop attempt or native enabled bit
        # may be hidden by the read-only close path. Maintenance never uses it.
        if (self._host_enable_attempt_epoch is not None or self._enabled
                or self._disable_status_data.get("motors")
                or self._disable_status_data.get("state") != "unknown"):
            return False
        for motor in self._motors:
            getter = getattr(motor, "get_motor_drive_enabled", None)
            if callable(getter):
                try:
                    if getter() is True:
                        return False
                except Exception:
                    pass  # Never-enabled read-only ownership is still unknown.
        return True

    def disconnect_site_isolated(self) -> None:
        """Release after trusted physical-isolation shutdown, retaining evidence.

        This does not assert that motors acknowledged disable. The trusted
        shutdown caller owns the site-isolation confirmation; normal close and
        maintenance cannot invoke this path implicitly.
        """
        self._revoke_damping()
        if getattr(self, "_maintenance_active", False):
            raise BackendInUseError("cancel and join maintenance before isolated shutdown")
        self._command_inhibit.set()
        if self._command_watchdog is not None:
            self._command_watchdog.disarm()
        with self._lock:
            self._damping_owner = None
            if not self._connected:
                self._release_resources()
                return
            if self._chain_probe_owner is not None:
                self.close_transport()
                return
            disable_error = None
            try:
                self._disable_impl(None)
            except Exception as exc:
                disable_error = str(exc)
                self._disable_status_data["state"] = "unconfirmed"
                self.control_stop_error = disable_error
            self._disable_status_data.update(site_isolated_release=False, site_isolated_release_requested=True,
                release_reason="site_isolated", release_disable_error=disable_error,
                transport_release_error=None)
            try:
                self._close_transport_impl()
            except Exception as exc:
                self._disable_status_data["transport_release_error"] = str(exc)
                # A live versions thread still owns native handles. Physical
                # isolation waives missing drive replies, not a live I/O owner.
                if self._motors:
                    raise
            self._connected = False
            self._enabled = False  # No host control handles remain; see disable evidence.
            self._maintenance_quarantined = False
            self._release_resources()
            self._maintenance_owner = None
            self._disable_confirmation_key = None
            self._disable_confirmation_epoch = None
            self._disable_status_data["site_isolated_release"] = True
            self._disable_status_data["released_at_monotonic_s"] = time.monotonic()

    def _invalidate_disable_confirmation(self) -> None:
        # Permission revocations (stop/cancel/watchdog) deliberately do not
        # change this epoch: only a new open or enable attempt can erase a
        # confirmed stop of the same driver handles.
        self._enable_open_epoch += 1
        self._disable_status_data = {"state": "unknown", "motors": []}
        self._disable_confirmation_key = None
        self._disable_confirmation_epoch = None

    @property
    def motors(self) -> list[Any]:
        return self._motors

    def _exclusive_resources(self) -> tuple[str, ...]:
        # Both RP interface names resolve to MotorsCANFD::get(interface).
        # Claim both aliases so another backend cannot bind the same broadcast bus.
        return tuple(
            f"{entry.backend}:{kind}:{entry.interface}"
            for entry in self.entries
            for kind in (("canfd", "ethercanfd") if entry.motor_type == "RP" else (entry.interface_type,))
        )

    def _open_transport_impl(self) -> None:
        self._invalidate_disable_confirmation()
        self._enable_evidence = None
        self._host_enable_attempt_epoch = None
        try:
            import motors_py
        except ImportError:
            # Development-only fallback; production builds embed motors_py.
            add_motors_python_paths()
            try:
                import motors_py
            except Exception as exc:
                raise MotorBackendError(
                    f"failed to import motors_py; rebuild the bundled SDK: {exc}"
                ) from exc

        driver_type = getattr(motors_py, "MotorDriver", None)
        if (driver_type is not None and any(e.motor_type.upper() == "LRO" for e in self.entries)
                and not hasattr(driver_type, "get_lro_feedback_observation")):
            raise MotorBackendError("当前 LRO SDK 缺少接收时间和主机写入回执，请使用配套构建。")
        if self._rp_indices and (
                getattr(motors_py, "RP_BATCH_SLOTS", None) != RP_SLOTS
                or not hasattr(driver_type, "get_rp_feedback_observation")):
            raise MotorBackendError("当前 SDK 缺少 RP 七轴批量指令或完整反馈，请使用配套构建。")
        self._motors_py = motors_py
        if self._chain_probe_owner is not None:
            # Probe ownership is independent of motion discovery. No mode
            # selection, deinit on failure, enable, MIT or version worker.
            self._versions = None
            self._motors = [None] * len(self.entries)
            self._ensure_probe_handles()
            return
        if self._is_chain and self.entries[0].scan_only:
            raise MotorSafetyError("只读扫描只能通过专用探测入口打开")
        created: list[Any] = []
        try:
            for entry in self.entries:
                motor = create_motor_driver(entry, motors_py)
                created.append(motor)
        except Exception:
            for motor in reversed(created):
                try:
                    motor.deinit_motor()
                except Exception:
                    pass
            raise
        self._motors = created
        # Creating a driver only opens the transport.  It does not prove that a
        # motor has returned a frame, so keep feedback stale until a reply is
        # observed.
        self._last_feedback_at[:] = 0.0
        self._last_response_counts = [
            self._response_count(motor) for motor in self._motors
        ]
        self._last_feedback_counts = [
            self._feedback_count(entry, motor)
            for entry, motor in zip(self.entries, self._motors)
        ]
        # LRO's read-only status request is encoded as a zero-gain MIT frame.
        # Selecting MIT here only changes the SDK's local encoder; it does not
        # send an enable command or apply torque.
        for entry, motor in zip(self.entries, self._motors):
            if entry.motor_type.upper() != "LRO":
                continue
            setter = getattr(motor, "set_motor_control_mode", None)
            if setter is not None:
                setter(self._motors_py.MotorControlMode.MIT)

        self._protocol_observations = [None] * len(self.entries)
        self._protocol_conflicts = [None] * len(self.entries)
        self._protocol_conflict.clear()
        self._selected_protocols = [None] * len(self.entries)
        self._selected_protocol_sources = [None] * len(self.entries)
        self._versions = MotorVersions(self.entries, self._motors, on_observation=self._observe_motor_protocol,
                                       numeric_nodes=self._local_evidence.nodes if self._local_evidence else frozenset())
        self._versions.start()

    def _ensure_probe_handles(self):
        """Called while holding _lock. A failed receiver can recover on a later scan."""
        if self._chain_probe_owner is None:
            raise MotorSafetyError("电机链未进入只读扫描")
        for index, entry in enumerate(self.entries):
            if self._motors[index] is None:
                try:
                    self._motors[index] = create_motor_driver(entry, self._motors_py)
                except Exception:
                    self._motors[index] = None

    def motor_versions(self) -> list[dict]:
        rows = super().motor_versions()
        with self._protocol_observation_lock:
            for index, (entry, row) in enumerate(zip(self.entries, rows)):
                if entry.motor_type.upper() != "LRO":
                    continue
                row["configured_profile"] = entry.lro_protocol_profile if entry.lro_protocol is not None else "auto (108/109)"
                row["active_profile"] = self._selected_protocols[index] if (
                    self._connected and not self._protocol_conflicts[index]
                ) else None
                row["profile_error"] = self._protocol_conflicts[index]
                row["bound_to_enable"] = self._enable_evidence is not None and row["active_profile"] is not None
                row["protocol_confirmation_source"] = self._selected_protocol_sources[index] if row["active_profile"] else None
                row["protocol_confirmation_evidence"] = (self._local_evidence.evidence
                    if row["protocol_confirmation_source"] == "local_numeric_evidence" and self._local_evidence else None)
                observed = self._protocol_observations[index]
                # The worker publishes its snapshot before calling the observer.
                # Expose local identity only after this same observation is checked.
                if (self._connected and not self._protocol_conflicts[index]
                        and row["status"] == "known" and row.get("raw_firmware") is None
                        and observed is not None and observed.get("confirmed_firmware_generation") == 108
                        and row.get("observed_at") is not None and row["observed_at"] == observed.get("observed_at")
                        and row.get("raw_responses") == observed.get("raw_responses")):
                    row["confirmed_firmware_generation"] = 108
                    row["firmware_confirmation_source"] = "local_numeric_evidence"
        return rows

    def _local_legacy_match(self, index: int, row: dict) -> bool:
        """Accept only this station/node's confirmed numeric response after 0x31 timeout."""
        evidence = self._local_evidence
        entry = self.entries[index]
        observed_at = row.get("_monotonic")
        if (evidence is None or entry.lro_protocol is not None
                or entry.lro_protocol_profile != "legacy" or row.get("raw_firmware") is not None
                or row.get("status") != "known" or not isinstance(row.get("errors"), dict)
                or "0x1e" in row["errors"]
                or (row.get("firmware_read_state") not in {"timeout", "station_numeric"}
                    and row["errors"].get("0x31") != "版本查询超时")
                or "0x31" in (row.get("raw_responses") or {})
                or not isinstance(row.get("raw_responses"), dict)
                or self._versions is None or type(observed_at) not in {float, int}
                or not math.isfinite(observed_at)
                or not 0 <= time.monotonic() - observed_at <= self._versions.stale):
            return False
        try:
            raw = bytes.fromhex(row["raw_responses"]["0x1e"])
            decoded = decode_version(raw)
        except (KeyError, TypeError, ValueError):
            return False
        numeric, hardware, protocol = (row.get(name) for name in ("numeric_software", "hardware", "protocol"))
        if (decoded.get("software"), decoded.get("hardware"), decoded.get("protocol")) != (numeric, hardware, protocol):
            return False
        return (entry.interface, entry.motor_id, entry.motor_model, numeric, hardware, protocol) in evidence.nodes

    def _observe_motor_protocol(self, index: int, row: dict) -> None:
        entry = self.entries[index]
        if entry.motor_type.upper() != "LRO":
            return
        expected = entry.lro_protocol
        conflict = row.get("errors", {}).get("0x1e") if row.get("status") == "conflict" else None
        generation = firmware_generation(row.get("raw_firmware"))
        if expected is not None and entry.lro_protocol_profile == "legacy" and (
            generation == 109 or row.get("protocol") in self._configured_v103_protocols
        ):
            conflict = "读到 109 固件或已核实的 V1.03 协议，需为该节点配置并核对 V1.03"
        elif expected is None and row.get("status") == "known" and fixed_profile(row) is None:
            conflict = "版本读回不属于已支持的108/109或数值与完整版本冲突"
        elif expected is not None:
            mismatched = [
                name for name in ("raw_firmware", "numeric_software", "hardware", "protocol")
                if row.get(name) is not None and row[name] != getattr(expected, name)
            ]
            if mismatched:
                conflict = "LRO 身份与工位核实值不符（" + ", ".join(mismatched) + "）"
        with self._protocol_observation_lock:
            local_match = self._local_legacy_match(index, row)
            if self._enable_evidence is not None:
                bound = self._enable_evidence[1][index] or {}
                fields = ("raw_firmware", "numeric_software", "hardware", "protocol", "torque_kt_nm_a")
                if any(row.get(k) is not None and bound.get(k) is not None and row[k] != bound[k] for k in fields):
                    conflict = "读回与本次使能绑定的身份或 Kt 不符，请停机后重新核对"
            if expected is None and self._selected_protocols[index] is not None:
                new_profile = {108:"legacy",109:"v1.03"}.get(generation) or fixed_profile(row)
                if new_profile is not None and new_profile != self._selected_protocols[index]:
                    conflict = "连接期间固件版本变化，请断开后重新扫描；不在运行中切换换算表"
            if self._selected_protocol_sources[index] == "local_numeric_evidence":
                if generation == 108:
                    self._selected_protocol_sources[index] = "firmware_readback"
                elif row.get("raw_firmware") is None and not local_match and not row.get("last_refresh_errors"):
                    conflict = conflict or "本地核实身份的版本回读已变化或不可用"
            self._protocol_observations[index] = ({**row, "confirmed_firmware_generation": 108}
                                                   if local_match else row)
            if conflict is not None:
                self._protocol_conflicts[index] = conflict
                self._protocol_conflict.set()

    def _check_protocol_conflicts(self, index: int | None = None) -> None:
        # Binding is created only after the reader has gone idle and all
        # identities were verified. Explicit conflicts always win.
        if self._enable_evidence is not None and not self._protocol_conflict.is_set():
            return
        if not self._protocol_conflict.is_set() and not any(
                source in {"local_numeric_evidence", "automatic_numeric_version"}
                for source in self._selected_protocol_sources):
            return
        with self._protocol_observation_lock:
            # Local numeric evidence only remains valid while the background
            # version reader is delivering fresh observations. In particular,
            # if its worker wedges or exits without a callback, do not keep
            # sending motion commands indefinitely using the last identity.
            now = time.monotonic()
            sources = self._selected_protocol_sources if self._enable_evidence is None else ()
            for i, source in enumerate(sources):
                if source not in {"local_numeric_evidence", "automatic_numeric_version"}:
                    continue
                row = self._protocol_observations[i]
                seen = row.get("_monotonic") if isinstance(row, dict) else None
                if (self._versions is None or type(seen) not in {int, float}
                        or not math.isfinite(seen)
                        or not 0 <= now - seen <= self._versions.stale):
                    self._protocol_conflicts[i] = "本地核实身份的版本回读已过期"
                    self._protocol_conflict.set()
            if not self._protocol_conflict.is_set():
                return
            for motor_index, reason in enumerate(self._protocol_conflicts):
                if reason and index in (None, motor_index):
                    entry = self.entries[motor_index]
                    raise MotorSafetyError(f"{entry.interface}#{entry.motor_id} {reason}")

    def _select_verified_protocol(self, index: int) -> bool:
        """Apply the profile only when the read-back identity supports it."""
        entry = self.entries[index]
        profile = entry.lro_protocol_profile
        if profile is None:
            return True
        expected = entry.lro_protocol
        with self._protocol_observation_lock:
            row = self._protocol_observations[index]
            if self._protocol_conflicts[index] or row is None or row.get("status") != "known":
                return False
            observed_at = row.get("_monotonic")
            if (type(observed_at) not in (float, int)
                    or not 0 <= time.monotonic() - observed_at <= self._versions.stale):
                return False
            if expected is None:
                profile = fixed_profile(row)
                matches = profile is not None
                local_match = profile == "legacy" and self._local_legacy_match(index, row)
                source = ("local_numeric_evidence" if local_match else "automatic_firmware_version"
                          if row.get("raw_firmware") else "automatic_numeric_version")
            else:
                matches = all(row.get(name) == getattr(expected, name)
                              for name in ("raw_firmware", "numeric_software", "hardware", "protocol"))
                source = "configured_identity"
            if not matches:
                return False
            if self._selected_protocols[index] == profile:
                self._selected_protocol_sources[index] = source
                return True
        motor = self._motors[index]
        if profile == "v1.03":
            setter = getattr(motor, "set_lro_protocol_profile", None)
            if setter is None or not setter(profile):
                return False
            self._last_feedback_at[index] = 0.0
            self._last_feedback_counts[index] = self._feedback_count(entry, motor)
        with self._protocol_observation_lock:
            self._selected_protocols[index] = profile
            self._selected_protocol_sources[index] = source
        return True

    def motor_protocols_pending(self) -> bool:
        if self._connected and getattr(self._versions, "refresh_pending", False):
            return True
        with self._protocol_observation_lock:
            return any(entry.motor_type.upper() == "LRO" and self._protocol_observations[i] is None
                       for i, entry in enumerate(self.entries))

    def prepare_motor_protocols(self, check_cancelled: Callable[[], None] | None = None) -> None:
        with self._lock:
            self._require_connected()
            indices = [i for i, entry in enumerate(self.entries) if entry.motor_type.upper() == "LRO"]
            if not indices:
                return
            if self._versions is None:
                raise MotorSafetyError("LRO 版本查询未启动")
            if self._enable_evidence is None and isinstance(self._versions, MotorVersions):
                now = time.monotonic()
                with self._protocol_observation_lock:
                    expired = any(
                        value is not None and not 0 <= now - value <= self._versions.stale
                        for i in indices for value in (
                            (self._protocol_observations[i] or {}).get("_monotonic"),
                            (self._protocol_observations[i] or {}).get("kt_monotonic")))
                    retryable = any((self._protocol_observations[i] or {}).get("status") == "timeout"
                                    or (self._protocol_observations[i] or {}).get("kt_error") == "Kt读取失败：版本查询超时"
                                    for i in indices)
                if (expired or retryable) and not self._protocol_conflict.is_set():
                    self._versions.request_refresh()
                    raise MotorProtocolPending("使能前身份或 Kt 已过期或上次读取超时，正在重新读取，本次未使能")
            # Extend individual reads without extending the pre-existing
            # control-path wait budget. In particular fault reset reopens the
            # transport and may otherwise outlive the desktop request. An
            # incomplete scan at this deadline still rejects the operation.
            per_motor_budget = min(2 * self._versions.timeout, .7)
            deadline = time.monotonic() + 0.25 + per_motor_budget * len(indices)
            while True:
                if check_cancelled is not None:
                    check_cancelled()
                self._check_protocol_conflicts()
                with self._protocol_observation_lock:
                    pending = [i for i in indices if self._protocol_observations[i] is None]
                if not pending or time.monotonic() >= deadline:
                    break
                time.sleep(0.01)
            for index in indices:
                entry = self.entries[index]
                if index in pending or not self._select_verified_protocol(index):
                    raise MotorSafetyError(
                        f"{entry.interface}#{entry.motor_id} 电机协议未确认，"
                        "请核对固件、硬件、协议读回及当前 SDK"
                    )
            self._check_protocol_conflicts()

    def _require_new_rp_feedback(self, phase: str, generation: int) -> None:
        """Require a fresh type-6 observation per node, never infer an enable bit."""
        if not self._rp_indices:
            return
        deadline = time.monotonic() + .1
        baseline = {}
        for i in self._rp_indices:
            self._check_enable_generation(generation)
            count = self._feedback_count(self.entries[i], self._motors[i])
            if count is None or count < 0:
                raise MotorSafetyError(f"{phase} RP 缺少有效收帧计数")
            baseline[i] = (count, time.monotonic())
            self._motors[i].refresh_motor_status()
        while True:
            self._check_enable_generation(generation)
            pending = []
            # Re-read even earlier responders. A fresh fault can arrive while
            # waiting for the slowest axis, or an early observation can expire.
            for i, (count, requested_at) in baseline.items():
                sample = self._read_rp_sample(i)
                if (sample.feedback_sequence is None or sample.feedback_sequence <= count
                        or sample.timestamp_s < requested_at or sample.feedback_issue(.1)):
                    pending.append(i)
                elif sample.error_id:
                    raise MotorSafetyError(f"{phase} {sample.bus}#{sample.motor_id} RP 故障码 {sample.error_id}")
            self._check_enable_generation(generation)
            if time.monotonic() >= deadline:
                missing = ", ".join(f"{self.entries[i].interface}#{self.entries[i].motor_id}"
                                    for i in pending or self._rp_indices)
                raise MotorSafetyError(f"{phase} RP 缺少本次有效反馈：{missing}")
            if not pending:
                return
            time.sleep(.001)

    def _prepare_enable(self):
        generation = self.control_generation
        if self._addressed_lro:
            check_lro_chain_handles(self._motors, self.entries)
        self.prepare_motor_protocols()
        self._require_new_rp_feedback("使能前", generation)
        versions = self._versions
        if versions is None or not any(e.motor_type.upper() == "LRO" for e in self.entries):
            return
        if not versions.pause_for_enable():
            raise MotorProtocolPending("电机版本查询尚未结束，本次未下发使能")
        try:
            # A final callback can land between the earlier check and pausing.
            self._check_protocol_conflicts()
            now = time.monotonic()
            for i, entry in enumerate(self.entries):
                if entry.motor_type.upper() != "LRO":
                    continue
                if not self._select_verified_protocol(i):
                    raise MotorSafetyError(f"{entry.interface}#{entry.motor_id} 使能前协议身份未确认")
                if self._selected_protocols[i] == "v1.03":
                    _, kt, source = estimate_torque(entry, self._protocol_observations[i], 0.,
                                                    stale=versions.stale, now=now)
                    if not math.isfinite(kt):
                        raise MotorSafetyError(f"{entry.interface}#{entry.motor_id} 使能前 Kt 未确认（{source}）")
            self._enable_evidence = (now, copy.deepcopy(self._protocol_observations))
        except BaseException:
            versions.resume_after_disable()
            raise

    def _end_enable_evidence(self):
        self._enable_evidence = None
        if isinstance(self._versions, MotorVersions):
            self._versions.resume_after_disable()

    def _enable_motors_impl(self) -> list[MotorSample] | None:
        self._invalidate_disable_confirmation()
        self._host_enable_attempt_epoch = self._enable_open_epoch
        errors: list[int] = []
        initialized: list[Any] = []
        generation = self.control_generation
        try:
            self._require_disabled_v103()
            baseline = {i: self._feedback_count(entry, motor)
                        for i, (entry, motor) in enumerate(zip(self.entries, self._motors))
                        if self._selected_protocols[i] == "v1.03"}
            for index, (entry, motor) in enumerate(zip(self.entries, self._motors)):
                self._check_enable_generation(generation)
                self._check_protocol_conflicts()
                # Include the attempted node in rollback even if native init
                # sends enable and then raises or returns a hardware error.
                initialized.append(motor)
                previous_count = self._feedback_count(entry, motor)
                init_started = time.monotonic()
                error_id = int(motor.init_motor())
                if entry.motor_type == "RP" and error_id == 255:
                    # init_motor has an 8-bit ABI. Recover the 16-bit fault only
                    # from an actual response received during this init call.
                    sample = self._read_rp_sample(index)
                    if (previous_count is not None and sample.feedback_sequence is not None
                            and sample.feedback_sequence > previous_count and sample.timestamp_s >= init_started
                            and not sample.feedback_issue(.1) and sample.error_id > 255):
                        error_id = sample.error_id
                errors.append(error_id)
                if error_id != 0:
                    if entry.motor_type.upper() == "LRO" and hasattr(motor, "get_lro_feedback_observation"):
                        sample = self._read_samples_impl()[index]
                        if (previous_count is None or sample.feedback_sequence is None
                                or sample.feedback_sequence <= previous_count or sample.timestamp_s < init_started
                                or sample.feedback_issue(.1) or sample.error_id != error_id):
                            raise MotorSafetyError(f"{entry.interface}#{entry.motor_id} 使能中止，"
                                                   "缺少本次使能期间与返回码一致的新鲜驱动反馈")
                    raise MotorSafetyError(
                        f"motor[{entry.index}] bus={entry.interface} id={entry.motor_id} "
                        f"failed to enable with error_id={error_id} protocol_profile={self._selected_protocols[index]}"
                    )
                motor.set_motor_control_mode(self._motors_py.MotorControlMode.MIT)
            handshake = self._confirm_enabled_v103(baseline, generation)
            self._require_new_rp_feedback("使能后", generation)
        except Exception:
            for motor in reversed(initialized):
                try:
                    motor.deinit_motor()
                except Exception:
                    pass
            self.init_error_ids = errors
            raise
        self.init_error_ids = errors
        return handshake

    def _check_enable_generation(self, generation):
        if self.control_generation != generation:
            raise MotorSafetyError("使能等待已被停止请求中断")

    def _confirm_enabled_v103(self, baseline, generation):
        if not baseline:return
        # One bounded window for the entire module, not a timeout per node.
        # Native init returns after 5 ms sleeps; its last cache may still show
        # disabled. Refresh sends zero gains/torque, never another enable.
        started = time.monotonic()
        deadline = started + .3
        pending = {}
        while True:
            self._check_enable_generation(generation)
            self._check_protocol_conflicts()
            self._refresh_feedback_impl()
            self._check_enable_generation(generation)
            samples = self._read_samples_impl()
            pending = {}
            for index, count in baseline.items():
                sample = samples[index]
                current = (sample.feedback_sequence if sample.feedback_sequence is not None
                           else self._feedback_count(self.entries[index], self._motors[index]))
                fresh = (count is not None and current is not None and current > count
                         and math.isfinite(sample.feedback_age_s) and 0 <= sample.feedback_age_s <= .1)
                if fresh and sample.error_id != 0:
                    raise MotorSafetyError(f"{sample.bus}#{sample.motor_id} 使能反馈硬件故障 error_id={sample.error_id}")
                if not fresh or not sample.fault_code_available or sample.drive_enabled is not True:
                    pending[index] = (sample, current)
            if not pending:
                logging.getLogger(__name__).info("109 enable feedback confirmed: motors=%d elapsed_s=%.3f",
                                                len(baseline), time.monotonic()-started)
                # Legacy nodes do not have the verified 109 enable handshake.
                # Mixed modules go through the normal whole-module read.
                return samples if len(baseline) == len(samples) else None
            if time.monotonic() >= deadline:
                detail = "; ".join(
                    f"{sample.bus}#{sample.motor_id} enabled={sample.drive_enabled} "
                    f"header={sample.feedback_header} feedback={baseline[index]}->{count} age_s={sample.feedback_age_s:.3f}"
                    for index, (sample, count) in pending.items())
                logging.getLogger(__name__).warning("109 enable feedback timed out: %s", detail)
                raise MotorSafetyError("等待109使能反馈超时（300毫秒）；" + detail)
            time.sleep(.005)

    def _mark_dispatch_group(self, group):
        self._dispatch_group = group
        if self._addressed_lro:
            # A watchdog or explicit stop can latch during a native write.
            self._require_enabled()

    def _before_chain_damping(self, group):
        self._dispatch_group = group
        if (self._damping_cancelled.is_set() or self._damping_owner_generation != self.control_generation
                or self._damping_limit_stop is not None and self._damping_limit_stop.is_set()):
            raise MotorSafetyError("电机链阻尼已取消")

    def _require_disabled_v103(self) -> None:
        if "v1.03" not in self._selected_protocols:
            return
        before = self._read_samples_impl()
        self._refresh_feedback_impl()
        for prior, sample in zip(before, self._read_samples_impl()):
            if sample.lro_protocol_profile == "v1.03" and (
                sample.drive_enabled is not False or sample.feedback_age_s > 0.1
                or sample.timestamp_s <= prior.timestamp_s
            ):
                raise MotorSafetyError(f"{sample.bus}#{sample.motor_id} 未收到新鲜的驱动失能反馈")

    def _close_transport_impl(self) -> None:
        if self._chain_probe_owner is not None:
            # LRO/RP destructors detach callbacks only. deinit_motor() would
            # transmit a disable request, which a read-only session must not do.
            self._motors = []
            self._disable_status_data["released_at_monotonic_s"] = time.monotonic()
            return
        first_error: Exception | None = None
        self._enable_evidence = None
        if self._versions is not None:
            self._versions.close()
        for motor in self._motors:
            try:
                motor.deinit_motor()
            except Exception as exc:
                first_error = first_error or exc
        self._motors = []
        if first_error is not None:
            raise MotorBackendError(f"failed to disable one or more motors: {first_error}")
        if self._disable_status_data.get("read_only_release"):
            self._disable_status_data["released_at_monotonic_s"] = time.monotonic()

    def _command_mit_impl(
        self,
        target: np.ndarray,
        *,
        torque: np.ndarray | None,
        kp_scale: float,
        kd_scale: float,
    ) -> None:
        self._check_protocol_conflicts()
        legacy_command_mit(
            self._motors,
            list(self.entries),
            target,
            torque=torque,
            kp_scale=kp_scale,
            kd_scale=kd_scale,
            on_group=self._mark_dispatch_group,
        )
        self._last_command[:] = target
        self._last_mit_command_at = time.monotonic()

    def _command_protective_damping_impl(self, kd: float) -> None:
        self._check_protocol_conflicts()
        count = len(self.entries)
        damping_entries = [replace(e, kp=0.0, kd=kd) for e in self.entries]
        legacy_command_mit(self._motors, damping_entries, np.zeros(count),
                           velocity=np.zeros(count), torque=np.zeros(count),
                           on_group=self._before_chain_damping if self._addressed_lro else None)
        self._last_command[:] = np.nan
        self._last_mit_command_at = time.monotonic()

    def _refresh_feedback_impl(self) -> None:
        if self._enabled:
            return

        pending: set[int] = set()
        for index, (entry, motor) in enumerate(zip(self.entries, self._motors)):
            # EVO's current SDK implementation of refresh_motor_status sends
            # an enable frame.  Never invoke it from this read-only path.
            if entry.motor_type.upper() not in self._READ_ONLY_REFRESH_TYPES:
                continue
            if entry.lro_protocol_profile is not None:
                self._select_verified_protocol(index)
            refresh = getattr(motor, "refresh_motor_status", None)
            feedback_count = self._feedback_count(entry, motor)
            if (
                refresh is None
                or (
                    feedback_count is None
                    and self._response_count(motor) is None
                )
            ):
                continue
            if entry.motor_type == "RP":
                self._last_feedback_counts[index] = feedback_count
            refresh()
            pending.add(index)

        deadline = time.monotonic() + self._FEEDBACK_QUERY_TIMEOUT_S
        while pending and time.monotonic() < deadline:
            received_at = time.monotonic()
            for index in tuple(pending):
                feedback_count = self._feedback_count(
                    self.entries[index], self._motors[index]
                )
                if (
                    feedback_count is not None
                    and feedback_count != self._last_feedback_counts[index]
                ):
                    self._last_feedback_counts[index] = feedback_count
                    self._last_feedback_at[index] = received_at
                    pending.remove(index)
                    continue
                response_count = self._response_count(self._motors[index])
                # motors_py increments this counter when requesting status and
                # resets it to zero only when that motor's feedback arrives.
                if feedback_count is None and response_count == 0:
                    self._last_response_counts[index] = 0
                    self._last_feedback_at[index] = received_at
                    pending.remove(index)
            if pending:
                time.sleep(0.001)

    def limit_probe_samples(self) -> list[MotorSample]:
        """No response-counter fallback for hard-stop inspection."""
        with self._lock:
            self._require_enabled()
            before = [self._feedback_count(entry, motor)
                      for entry, motor in zip(self.entries, self._motors, strict=True)]
            if any(value is None for value in before):
                raise MotorSafetyError("限位试点需要每台电机可验证的原生收帧序号")
            rows = self._read_samples_impl()
            after = [self._feedback_count(entry, motor)
                     for entry, motor in zip(self.entries, self._motors, strict=True)]
            if before != after:
                return []  # RX raced the sample read. The caller retries without commanding.
            problems = []
            for row in rows:
                axis = f"电机 {row.bus}#{row.motor_id} {row.joint_name}"
                if row.lro_protocol_profile not in {"legacy", "v1.03"}:
                    reason = "的 LRO 反馈协议未确认"
                elif row.torque_source not in {"drive_reported", "device_kt_times_iq"}:
                    reason = "的力矩来源未确认"
                elif not math.isfinite(row.torque_nm):
                    reason = "力矩反馈无效"
                else:
                    continue
                problems.append(f"{axis} {reason}（协议 {row.lro_protocol_profile}，力矩来源 {row.torque_source}）")
            if problems:
                raise MotorSafetyError("；".join(problems))
            return rows

    def _query_rp_zero(self, index):
        self._motors[index].refresh_motor_status()

    def _submit_rp_zero(self, index):
        # True only acknowledges transmission. Never call the generic flash API.
        if not self.connected or self.motors_enabled or self.entries[index].motor_type != "RP":
            raise MotorSafetyError("RP 标零的连接或失能条件已变化")
        return self._motors[index].set_motor_zero()

    def _read_rp_sample(self, index: int) -> MotorSample:
        entry = self.entries[index]
        observation = self._motors[index].get_rp_feedback_observation()
        # Read a single packet under the native receive lock. A transmit or
        # a command ACK must never refresh a previously received measurement.
        if observation is None:
            seq, stamp, error = None, 0., 0
            pos = speed = current = temp = mos_temp = math.nan
        else:
            seq, stamp, pos, speed, current, temp, mos_temp, error = observation
            if (not all(math.isfinite(x) for x in (stamp, pos, speed, current, temp, mos_temp))
                    or type(seq) is not int or seq <= 0 or type(error) is not int or not 0 <= error <= 65535):
                raise MotorSafetyError(f"{entry.interface}#{entry.motor_id} RP 反馈格式无效")
        age = time.monotonic() - stamp
        return MotorSample(
            pos_rad=pos, cmd_pos_rad=float(self._last_command[index]), spd_rad_s=speed,
            torque_nm=math.nan, torque_source="rp_current_only",
            motor_current_a=current, mos_temperature_c=mos_temp, temp_c=temp, error_id=error,
            motor_id=entry.motor_id, index=index, joint_name=entry.joint_name,
            bus=entry.interface, timestamp_s=stamp, feedback_sequence=seq,
            feedback_age_s=age if stamp > 0 and age >= 0 else math.inf,
            fault_code_available=observation is not None,
        )

    def _read_samples_impl(self) -> list[MotorSample]:
        now = time.monotonic()
        result: list[MotorSample] = []
        for index, (entry, motor) in enumerate(zip(self.entries, self._motors)):
            if entry.motor_type == "RP":
                result.append(self._read_rp_sample(index))
                continue
            is_lro = entry.motor_type.upper() == "LRO"
            observe = getattr(motor, "get_lro_feedback_observation", None) if is_lro else None
            count = None
            if observe is not None:
                observation = observe()
                if observation is None:
                    feedback_at, header = 0.0, None
                else:
                    count, feedback_at, header = observation
                    self._last_feedback_counts[index] = count
                self._last_feedback_at[index] = feedback_at
            else:
                feedback_at = self._legacy_feedback_timestamp(index, entry, motor, now)
                read_header = getattr(motor, "get_motor_feedback_header", None) if is_lro else None
                header = read_header() if read_header else None
            profile = self._selected_protocols[index]
            if is_lro and self._versions is not None and (
                self._protocol_conflicts[index] or self._protocol_observations[index] is None
            ):
                profile = None
            v103 = profile == "v1.03"
            known_units = not is_lro or self._versions is None or profile is not None
            if observe is not None:
                known_units = known_units and header is not None
                error_id = (header & (0x07 if v103 else 0x1F)) if known_units else 0
                enabled = bool(header & 0x10) if v103 and header is not None else None
            else:
                error_id = int(motor.get_error_id()) if known_units else 0
                enabled = motor.get_motor_drive_enabled() if v103 else None
            iq = _optional_float(motor, "get_motor_iq_current") if v103 else float("nan")
            kt, torque_status = float("nan"), "drive_reported" if known_units else "unknown_protocol"
            torque = float(motor.get_motor_current()) if known_units and not v103 else float("nan")
            if v103:
                with self._protocol_observation_lock:
                    if self._enable_evidence is None:
                        kt_check_time, observation = now, self._protocol_observations[index]
                    else:
                        kt_check_time, bound = self._enable_evidence
                        observation = bound[index]
                torque, kt, torque_status = estimate_torque(entry, observation, iq,
                    stale=self._versions.stale if self._versions else 180., now=kt_check_time)
            age = time.monotonic() - feedback_at
            result.append(
                MotorSample(
                    pos_rad=float(motor.get_motor_pos()),
                    cmd_pos_rad=float(self._last_command[index]),
                    spd_rad_s=float(motor.get_motor_spd()) if known_units else float("nan"),
                    torque_nm=torque,
                    torque_is_estimated=v103,
                    torque_kt_nm_a=kt,
                    torque_source=torque_status,
                    temp_c=float(motor.get_motor_temperature()),
                    error_id=error_id,
                    bus_voltage_v=_optional_float(motor, "get_motor_dc_bus_voltage") if known_units else float("nan"),
                    bus_current_a=_optional_float(motor, "get_motor_dc_bus_current") if known_units else float("nan"),
                    motor_id=int(entry.motor_id),
                    index=index,
                    joint_name=entry.joint_name,
                    bus=entry.interface,
                    timestamp_s=feedback_at,
                    feedback_age_s=age if feedback_at > 0 and age >= 0 else math.inf,
                    iq_current_a=iq,
                    drive_enabled=enabled,
                    feedback_header=header,
                    lro_protocol_profile=profile,
                    fault_code_available=known_units,
                    feedback_sequence=count,
                )
            )
        return result

    def _legacy_feedback_timestamp(self, index: int, entry: MotorEntry, motor: Any, now: float) -> float:
        feedback_count = self._feedback_count(entry, motor)
        if feedback_count is not None:
            if feedback_count != self._last_feedback_counts[index]:
                self._last_feedback_counts[index] = feedback_count
                self._last_feedback_at[index] = now
        elif self._enabled:
            response_count = self._response_count(motor)
            if response_count is not None:
                self._last_response_counts[index] = response_count
                if response_count == 0 and now - self._last_mit_command_at <= 0.1:
                    self._last_feedback_at[index] = now
        return float(self._last_feedback_at[index])

    @staticmethod
    def _response_count(motor: Any) -> int | None:
        getter = getattr(motor, "get_response_count", None)
        if getter is None:
            return None
        try:
            return int(getter())
        except Exception:
            return None

    @staticmethod
    def _feedback_count(entry: MotorEntry, motor: Any) -> int | None:
        if entry.motor_type.upper() not in {"LRO", "RP"}:
            return None
        getter = getattr(motor, "get_feedback_count", None)
        if getter is None:
            return None
        try:
            return int(getter())
        except Exception:
            return None

    def _zero_motor_impl(self, index: int, *, force_on_error: bool) -> bool:
        self._check_protocol_conflicts(index)
        if self.entries[index].motor_type == "RP":
            raise MotorSafetyError("RP 缺少可验证的失能及标零回执，未发送标零命令")
        if (self.entries[index].motor_type.upper() == "LRO" and self._versions is not None
                and not self._select_verified_protocol(index)):
            raise MotorSafetyError("LRO 版本未识别，不能标零")
        if self._selected_protocols[index] == "v1.03":
            raise MotorSafetyError("V1.03 标零必须使用支持待重新上电状态的接口")
        motor = self._motors[index]
        error_id = int(motor.get_error_id())
        if error_id != 0 and not force_on_error:
            raise MotorSafetyError(
                f"refusing to zero motor[{index}] while error_id={error_id}"
            )
        try:
            motor.unlock_motor()
        except Exception:
            pass
        time.sleep(0.05)
        if error_id:
            motor.clear_motor_error()
            time.sleep(0.05)
        result = bool(motor.set_motor_zero())
        time.sleep(0.05)
        return result

    def submit_motor_zero(self, index: int, *, force_on_error: bool = False) -> MotorZeroResult:
        with self._lock:
            self._require_connected()
            self._validate_index(index)
            index = int(index)
            self._check_protocol_conflicts(index)
            if self.entries[index].motor_type.upper() == "LRO" and not self._select_verified_protocol(index):
                raise MotorSafetyError("LRO 版本未识别，不能标零")
            if self._selected_protocols[index] != "v1.03":
                return super().submit_motor_zero(index, force_on_error=force_on_error)
            if self._enabled:
                raise MotorSafetyError("V1.03 标零要求工位驱动处于失能状态")
            if index in self._pending_motor_zero:
                raise MotorSafetyError("该节点已提交标零，等待重新上电和现场核验")
            if not self._select_verified_protocol(index):
                raise MotorSafetyError("未核实节点 V1.03 身份，不能标零")
            before = self._read_samples_impl()[index]
            self._refresh_feedback_impl()
            sample = self._read_samples_impl()[index]
            if (sample.drive_enabled is not False or sample.feedback_age_s > 0.1 or sample.error_id != 0
                    or sample.timestamp_s <= before.timestamp_s):
                raise MotorSafetyError("V1.03 标零要求新鲜的失能及无故障反馈")
            self._check_protocol_conflicts(index)
            self._pending_motor_zero.add(index)
            try:
                submitted = self._motors[index].request_lro_zero()
            except Exception as exc:
                raise MotorSafetyError("V1.03 标零发送状态不明，需在现场核验") from exc
            if not submitted:
                self._pending_motor_zero.remove(index)
                return MotorZeroResult.UNCONFIRMED
            return MotorZeroResult.SUBMITTED_PENDING_REBOOT

    def _clear_errors_impl(self, index: int | None) -> None:
        motors = self._motors if index is None else [self._motors[index]]
        for motor in motors:
            motor.clear_motor_error()

    def _reuse_confirmed_disable(self) -> bool:
        """Reuse a prior stop fact after power-off, never invent a fresh reply."""
        generation = self.control_generation
        key = (tuple(id(m) for m in self._motors), tuple(self._selected_protocols))
        if (self._enabled or not self._command_inhibit.is_set()
                or self._disable_confirmation_key != key
                or self._disable_confirmation_epoch != self._enable_open_epoch):
            return False
        rows = self._disable_status_data.get("motors", [])
        if not rows or self._disable_status_data.get("scope") != "all":
            return False
        for row in rows:
            if row["request_error"] or (row["requires_confirmation"] and row["state"] != "confirmed"):
                return False
            if row["requires_confirmation"]:
                try:
                    if self._motors[row["index"]].get_motor_drive_enabled() is True:
                        return False
                except Exception:
                    # A missing reply after already confirmed power-off does
                    # not erase that stop fact. Its original time is retained.
                    pass
        self._disable_status_data.update(reused_confirmation=True,
            reused_at_monotonic_s=time.monotonic(), control_generation=generation)
        return True

    def _disable_impl(self, index: int | None) -> None:
        if index is None and self._reuse_confirmed_disable():
            self._end_enable_evidence()
            return
        indices = list(range(len(self._motors))) if index is None else [index]
        started = time.monotonic()
        deadline = started + self._DISABLE_CONFIRM_TIMEOUT_S
        rows = {}
        for i in indices:
            entry, motor = self.entries[i], self._motors[i]
            profile = self._selected_protocols[i]
            getter = getattr(motor, "get_lro_protocol_profile", None)
            if entry.motor_type.upper() == "LRO" and profile is None and callable(getter):
                try:
                    profile = getter()
                except Exception:
                    pass
            rows[i] = {"index": i, "bus": entry.interface, "motor_id": entry.motor_id,
                "joint_name": entry.joint_name, "protocol_profile": profile,
                "requires_confirmation": entry.motor_type.upper() == "LRO" and profile == "v1.03",
                "state": "pending", "attempts": 0, "drive_enabled": None,
                "feedback_count": None, "request_feedback_count": None,
                "request_error": None, "feedback_error": None}
        self._disable_status_data = {"state": "pending", "scope": "all" if index is None else "selected",
            "requested_indices": indices, "started_at_monotonic_s": started,
            "budget_s": self._DISABLE_CONFIRM_TIMEOUT_S, "motors": list(rows.values()),
            "reused_confirmation": False, "control_generation": self.control_generation,
            "enable_open_epoch": self._enable_open_epoch,
            "host_enable_attempt_epoch": self._host_enable_attempt_epoch}

        def send(i):
            row, motor = rows[i], self._motors[i]
            row["attempts"] += 1
            try:
                # Native deinit includes its ordinary inter-command spacing;
                # direct unlock previously queued all 7 setup frames at once.
                deinit = getattr(motor, "deinit_motor", None)
                if callable(deinit):
                    deinit()
                else:
                    motor.unlock_motor()
                row["request_error"] = None
            except Exception as exc:
                try:
                    motor.unlock_motor()
                    row["request_error"] = None
                except Exception as fallback:
                    row["request_error"] = f"{exc}; {fallback}"
            row["request_feedback_count"] = self._feedback_count(self.entries[i], motor)
            row["requested_at_monotonic_s"] = time.monotonic()
            row["observed_feedback_count"] = None
            row["observed_at_monotonic_s"] = None
            row["query_feedback_count"] = None
            row["query_started_at_monotonic_s"] = None

        for i in indices:
            send(i)
        pending = {i for i in indices if rows[i]["requires_confirmation"]}
        next_retry = time.monotonic() + self._DISABLE_RETRY_INTERVAL_S
        while pending and time.monotonic() < deadline:
            for i in tuple(pending):
                row, motor = rows[i], self._motors[i]
                try:
                    # LRO refresh is a zero-gain/zero-torque status request,
                    # never an enable. Do not call other vendors' refresh here.
                    now = time.monotonic()
                    query_at = row["query_started_at_monotonic_s"]
                    if query_at is None or now-query_at > .1:
                        row["query_feedback_count"] = self._feedback_count(self.entries[i], motor)
                        row["query_started_at_monotonic_s"] = now
                        motor.refresh_motor_status()
                    count = self._feedback_count(self.entries[i], motor)
                    enabled = motor.get_motor_drive_enabled()
                    after = self._feedback_count(self.entries[i], motor)
                    row["drive_enabled"], row["feedback_count"] = enabled, after
                    row["feedback_error"] = None
                    baseline = row["request_feedback_count"]
                    observed = row["observed_feedback_count"]
                    query_baseline = row["query_feedback_count"]
                    now = time.monotonic()
                    age = now-row["query_started_at_monotonic_s"]
                    fresh = (baseline is not None and count is not None and count == after and count > baseline
                             and query_baseline is not None and count > query_baseline
                             and count != observed and 0 <= age <= .1 and now <= deadline)
                    if fresh:
                        self._last_feedback_counts[i] = count
                        self._last_feedback_at[i] = now
                        # Upper bound from this zero-torque query, not a
                        # cached status relabelled as a new frame.
                        row["feedback_age_s"] = age
                        row["observed_at_monotonic_s"] = now
                        row["observed_feedback_count"] = count
                        row["query_started_at_monotonic_s"] = None
                    elif row["observed_at_monotonic_s"] is not None:
                        row["feedback_age_s"] = time.monotonic()-row["observed_at_monotonic_s"]
                    if fresh and enabled is False and not row["request_error"]:
                        row["state"] = "confirmed"
                        pending.remove(i)
                except Exception as exc:
                    row["feedback_error"] = str(exc)
            if not pending:
                break
            now = time.monotonic()
            if now >= next_retry:
                for i in tuple(pending):
                    if rows[i]["attempts"] < self._DISABLE_MAX_ATTEMPTS:
                        send(i)
                next_retry = time.monotonic() + self._DISABLE_RETRY_INTERVAL_S
            time.sleep(.005)
        for i, row in rows.items():
            if row["state"] != "confirmed":
                row["state"] = "unconfirmed" if row["requires_confirmation"] else (
                    "request_failed" if row["request_error"] else "unknown")
        failed = [r for r in rows.values() if r["state"] in {"unconfirmed", "request_failed"}]
        state = "unconfirmed" if failed else "confirmed" if rows and all(
            r["state"] == "confirmed" for r in rows.values()) else "unknown"
        self._disable_status_data.update(state=state, finished_at_monotonic_s=time.monotonic(),
                                        elapsed_s=time.monotonic()-started)
        if failed:
            self._disable_confirmation_key = None
            self._disable_confirmation_epoch = None
            self._command_inhibit.set()
            # This is conservative any-motor-active/unconfirmed state, never
            # permission to command: the inhibit latch above remains set.
            self._enabled = True
            detail = "; ".join(f"{r['bus']}#{r['motor_id']} enabled={r['drive_enabled']} "
                f"feedback={r['request_feedback_count']}->{r['feedback_count']} attempts={r['attempts']} "
                f"{r['request_error'] or r['feedback_error'] or ''}" for r in failed)
            raise MotorDisableError("电机失能反馈未确认：" + detail,
                                    send_failed=any(row["request_error"] for row in failed))
        if index is None:
            self._end_enable_evidence()
            if self._rp_indices:
                # RP has a host write receipt, but no disable acknowledgment.
                # Never suppress a later stop by caching an unknown result.
                self._disable_confirmation_key = None
                self._disable_confirmation_epoch = None
                return
            self._disable_confirmation_key = (tuple(id(m) for m in self._motors), tuple(self._selected_protocols))
            self._disable_confirmation_epoch = self._enable_open_epoch
            self._disable_status_data["confirmation_generation"] = self.control_generation
            self._disable_status_data["confirmation_enable_open_epoch"] = self._enable_open_epoch


# Descriptive alias used by callers selecting a platform backend.
LinuxMotorsPyBackend = MotorsPyBackend


class _FakeMotorHandle:
    def __init__(self, backend: "FakeMotorBackend", index: int) -> None:
        self.backend = backend
        self.index = index

    def refresh_motor_status(self) -> None:
        return None

    def get_motor_pos(self) -> float:
        return float(self.backend.positions[self.index])

    def get_motor_cmd_pos(self) -> float:
        return float(self.backend.commanded[self.index])

    def get_motor_spd(self) -> float:
        return float(self.backend.speeds[self.index])

    def get_motor_current(self) -> float:
        if self.backend.entries[self.index].motor_type == "RP":
            return float(self.backend.motor_currents[self.index])
        return float(self.backend.torques[self.index])

    def get_motor_mos_temperature(self) -> float:
        return float(self.backend.mos_temperatures[self.index])

    def get_rp_feedback_observation(self):
        with self.backend._lock:
            if self.backend.entries[self.index].motor_type != "RP" or not self.backend.connected:
                return None
            return (int(self.backend._rp_sequences[self.index]),
                    float(self.backend.feedback_timestamps[self.index]),
                    self.get_motor_pos(), self.get_motor_spd(), self.get_motor_current(),
                    self.get_motor_temperature(), self.get_motor_mos_temperature(), self.get_error_id())

    def get_motor_temperature(self) -> float:
        return float(self.backend.temperatures[self.index])

    def get_motor_dc_bus_voltage(self) -> float:
        return float(self.backend.bus_voltages[self.index])

    def get_motor_dc_bus_current(self) -> float:
        return float(self.backend.bus_currents[self.index])

    def get_error_id(self) -> int:
        return int(self.backend.error_ids[self.index])


def _fake_entries(count: int) -> tuple[MotorEntry, ...]:
    return tuple(
        MotorEntry(
            index=index,
            motor_id=index + 1,
            interface_type="fake",
            interface="fake0",
            motor_type="FAKE",
            motor_model=0,
            master_id_offset=0,
            zero_offset=0.0,
            kp=1.0,
            kd=0.1,
            sign=1.0,
            joint_name=f"motor_{index}_joint",
        )
        for index in range(count)
    )


class FakeMotorBackend(MotorBackend):
    """In-memory backend with fault and stale-feedback injection hooks."""

    def __init__(
        self,
        entries: Iterable[MotorEntry] | int,
        *,
        initial_positions: Iterable[float] | None = None,
        response_ratio: float = 1.0,
    ) -> None:
        actual_entries = _fake_entries(entries) if isinstance(entries, int) else tuple(entries)
        super().__init__(actual_entries)
        validate_rp_buses(self.entries)
        self._rp_indices = tuple(i for i, entry in enumerate(self.entries) if entry.motor_type == "RP")
        count = len(self.entries)
        initial = (
            np.zeros(count, dtype=np.float64)
            if initial_positions is None
            else np.asarray(list(initial_positions), dtype=np.float64).reshape(-1)
        )
        if initial.shape != (count,) or not np.all(np.isfinite(initial)):
            raise ValueError(f"initial_positions must contain {count} finite values")
        if not math.isfinite(float(response_ratio)) or not 0.0 <= response_ratio <= 1.0:
            raise ValueError("response_ratio must be in [0, 1]")
        self.response_ratio = float(response_ratio)
        self.positions = initial.copy()
        self.commanded = initial.copy()
        self.speeds = np.zeros(count, dtype=np.float64)
        self.torques = np.zeros(count, dtype=np.float64)
        self.temperatures = np.full(count, 25.0, dtype=np.float64)
        self.bus_voltages = np.full(count, 48.0, dtype=np.float64)
        self.bus_currents = np.zeros(count, dtype=np.float64)
        self.motor_currents = np.full(count, np.nan)
        self.mos_temperatures = np.full(count, np.nan)
        self._rp_sequences = np.zeros(count, dtype=np.int64)
        for i in self._rp_indices:
            # Independent synthetic measurements, never torque converted to A.
            self.bus_voltages[i] = self.bus_currents[i] = np.nan
            self.motor_currents[i] = 0.
            self.mos_temperatures[i] = 25.
        self.error_ids = np.zeros(count, dtype=np.int64)
        self.enabled = np.zeros(count, dtype=np.bool_)
        self.stale = np.zeros(count, dtype=np.bool_)
        self.feedback_timestamps = np.zeros(count, dtype=np.float64)
        self.command_history: list[dict[str, Any]] = []
        self.zeroed_indices: list[int] = []
        self._motors = [
            _FakeMotorHandle(self, index) for index in range(len(self.entries))
        ]
        self._command_condition = threading.Condition(self._lock)

    @property
    def motors(self) -> list[Any]:
        return self._motors

    def _open_transport_impl(self) -> None:
        now = time.monotonic()
        self.enabled[:] = False
        self.feedback_timestamps[:] = now
        self._rp_sequences[:] = 1

    def _enable_motors_impl(self) -> None:
        for i in self._rp_indices:
            if self.stale[i] or self.error_ids[i]:
                raise MotorSafetyError(f"模拟 RP {self.entries[i].interface}#{self.entries[i].motor_id} 反馈过期或存在故障")
        self.enabled[:] = True

    def _query_rp_zero(self, index):
        self._refresh_feedback_impl()

    def _read_rp_sample(self, index):
        return self._read_samples_impl()[index]

    def _submit_rp_zero(self, index):
        self.zeroed_indices.append(index)
        self.positions[index] = float(self.entries[index].zero_offset)
        return True

    def _refresh_feedback_impl(self) -> None:
        now = time.monotonic()
        self.feedback_timestamps[~self.stale] = now
        if self._rp_indices:
            self._rp_sequences[~self.stale] += 1

    def _close_transport_impl(self) -> None:
        self.enabled[:] = False

    def _command_mit_impl(
        self,
        target: np.ndarray,
        *,
        torque: np.ndarray | None,
        kp_scale: float,
        kd_scale: float,
    ) -> None:
        if not np.all(self.enabled):
            raise MotorSafetyError("MIT command rejected while a fake motor is disabled")
        for i in self._rp_indices:
            entry = self.entries[i]
            validate_rp_command(entry, target[i], 0., entry.kp * kp_scale, entry.kd * kd_scale,
                                0. if torque is None else torque[i])
        now = time.monotonic()
        old = self.positions.copy()
        self.commanded[:] = target
        for index in range(len(self.entries)):
            if not self.stale[index]:
                self.positions[index] += (
                    target[index] - self.positions[index]
                ) * self.response_ratio
                self.feedback_timestamps[index] = now
                if self.entries[index].motor_type == "RP":
                    self._rp_sequences[index] += 1
        self.speeds[:] = self.positions - old
        self.torques[:] = 0.0 if torque is None else torque
        self.command_history.append(
            {
                "timestamp_s": now,
                "target": target.copy(),
                "torque": self.torques.copy(),
                "kp_scale": float(kp_scale),
                "kd_scale": float(kd_scale),
            }
        )
        self._command_condition.notify_all()

    def _command_protective_damping_impl(self, kd: float) -> None:
        if not np.all(self.enabled):
            raise MotorSafetyError("protective damping rejected while a fake motor is disabled")
        now = time.monotonic()
        self.commanded[:] = np.nan
        self.torques[:] = -kd * self.speeds
        self.feedback_timestamps[~self.stale] = now
        if self._rp_indices:
            self._rp_sequences[~self.stale] += 1
        if len(self.command_history) >= 4096:
            del self.command_history[:len(self.command_history)-4095]
        self.command_history.append({"timestamp_s": now, "mode": "protective_damping",
            "target": np.zeros(len(self.entries)), "velocity": np.zeros(len(self.entries)),
            "kp": np.zeros(len(self.entries)), "kd": np.full(len(self.entries), kd),
            "feedforward_torque": np.zeros(len(self.entries))})
        self._command_condition.notify_all()

    def _read_samples_impl(self) -> list[MotorSample]:
        now = time.monotonic()
        return [
            MotorSample(
                pos_rad=float(self.positions[index]),
                cmd_pos_rad=float(self.commanded[index]),
                spd_rad_s=float(self.speeds[index]),
                torque_nm=math.nan if entry.motor_type == "RP" else float(self.torques[index]),
                torque_source="rp_current_only" if entry.motor_type == "RP" else "drive_reported",
                motor_current_a=float(self.motor_currents[index]),
                mos_temperature_c=float(self.mos_temperatures[index]),
                feedback_sequence=int(self._rp_sequences[index]) if entry.motor_type == "RP" else None,
                temp_c=float(self.temperatures[index]),
                error_id=int(self.error_ids[index]),
                bus_voltage_v=float(self.bus_voltages[index]),
                bus_current_a=float(self.bus_currents[index]),
                motor_id=int(entry.motor_id),
                index=index,
                joint_name=entry.joint_name,
                bus=entry.interface,
                timestamp_s=float(self.feedback_timestamps[index]),
                feedback_age_s=max(
                    0.0, now - float(self.feedback_timestamps[index])
                ),
            )
            for index, entry in enumerate(self.entries)
        ]

    def _zero_motor_impl(self, index: int, *, force_on_error: bool) -> bool:
        if self.entries[index].motor_type == "RP":
            raise MotorSafetyError("RP 缺少可验证的失能及标零回执，未发送标零命令")
        error_id = int(self.error_ids[index])
        if error_id != 0 and not force_on_error:
            raise MotorSafetyError(
                f"refusing to zero motor[{index}] while error_id={error_id}"
            )
        self.positions[index] = 0.0
        self.commanded[index] = 0.0
        self.zeroed_indices.append(index)
        self.feedback_timestamps[index] = time.monotonic()
        return True

    def _clear_errors_impl(self, index: int | None) -> None:
        if index is None:
            self.error_ids[:] = 0
        else:
            self.error_ids[index] = 0

    def disable_feedback(self) -> str:
        with self._lock:
            return "confirmed_mock" if not self._enabled and not self.enabled.any() else "not_disabled_mock"

    def _disable_impl(self, index: int | None) -> None:
        if index is None:
            self.enabled[:] = False
        else:
            self.enabled[index] = False

    def enable(self, index: int | None = None) -> None:
        with self._lock:
            self._require_connected()
            if index is None:
                self.enabled[:] = True
            else:
                self._validate_index(index)
                self.enabled[index] = True

    def inject_error(self, index: int, error_id: int) -> None:
        with self._lock:
            self._validate_index(index)
            self.error_ids[index] = int(error_id)

    def set_stale(self, indices: int | Iterable[int], stale: bool = True) -> None:
        selected = [indices] if isinstance(indices, int) else list(indices)
        with self._lock:
            for index in selected:
                self._validate_index(index)
                self.stale[index] = bool(stale)

    def wait_for_commands(self, count: int, timeout: float = 1.0) -> bool:
        deadline = time.monotonic() + float(timeout)
        with self._command_condition:
            while len(self.command_history) < int(count):
                remaining = deadline - time.monotonic()
                if remaining <= 0.0:
                    return False
                self._command_condition.wait(remaining)
            return True


__all__ = [
    "BackendInUseError",
    "BackendNotConnectedError",
    "FakeMotorBackend",
    "LinuxMotorsPyBackend",
    "MotorBackend",
    "MotorBackendError",
    "MotorSafetyError",
    "MotorsPyBackend",
]
