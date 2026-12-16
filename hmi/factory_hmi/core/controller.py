"""High-level factory station controller for desktop/web HMI adapters."""

from __future__ import annotations

import threading
import time
import logging
from dataclasses import replace
from pathlib import Path
from typing import Any

import numpy as np

from factory_hmi.models import (
    FaultStatus,
    MotorSample,
    MotorZeroResult,
    PlaybackOptions,
    StationConfig,
    StationState,
    TrajectoryData,
    json_number,
)

from ._legacy import motor_default_positions
from .backend import MotorBackend, MotorProtocolPending, MotorsPyBackend
from .can_fault_trace import CanFaultTrace
from .telemetry_hub import TelemetryHub
from .config import build_station_config, load_station_config
from .fault_response import new_fault_response, request_fault_disable
from .fault_diagnosis import DiagnosisThresholds, FaultDiagnosisEngine
from .discovery import MotorDiscoveryPolicy
from .manual_control import ManualControlSession, motor_positions_to_joint
from .playback import PlaybackController
from .motion_completion import automatic_completion_parameters, motion_readiness
from .first_frame_approach import plan_first_frame_approach
from .state_machine import InvalidStateTransition, StationStateMachine
from .trajectory import (
    import_trajectory,
    preflight_trajectory,
)
from .zeroing import MotorZeroingSession


class FactoryControllerError(RuntimeError):
    pass


logger = logging.getLogger(__name__)


class FactoryController:
    """Coordinates state, backend, trajectory safety, playback, and snapshots."""

    def __init__(
        self,
        config: StationConfig | dict[str, Any] | None = None,
        backend: MotorBackend | None = None,
        *,
        limb: str | None = None,
        config_path: Path | str | None = None,
        control_rate_hz: float | None = None,
        enable_watchdog: bool = True,
        enable_recording: bool = False,
        record_output: Path | str | None = None,
        can_trace_root: Path | None = None,
    ) -> None:
        if isinstance(config, StationConfig):
            station_config = config
        elif isinstance(config, dict):
            if limb is None:
                raise ValueError("limb is required when config is a mapping")
            station_config = build_station_config(
                config,
                limb,
                control_rate_hz=control_rate_hz,
            )
        elif config is None:
            if limb is None:
                raise ValueError("limb is required")
            station_config = load_station_config(
                limb,
                config_path,
                control_rate_hz=control_rate_hz,
            )
        else:
            raise TypeError("config must be StationConfig, mapping, or None")

        self.config = station_config
        self.backend = backend or MotorsPyBackend(station_config.entries)
        if len(self.backend.entries) != len(station_config.entries):
            raise ValueError("backend motor count does not match station config")
        self.state_machine = StationStateMachine()
        self.enable_watchdog = bool(enable_watchdog)
        self.enable_recording = bool(enable_recording)
        self.record_output = Path(record_output) if record_output is not None else None
        self.can_trace_root = can_trace_root
        if self.enable_recording and self.record_output is None:
            raise ValueError("record_output is required when recording is enabled")

        self._lock = threading.RLock()
        self.completion_output: Path | None = None
        self._trajectory: TrajectoryData | None = None
        self._playback: PlaybackController | None = None
        self._manual: ManualControlSession | None = None
        self._zeroing: MotorZeroingSession | None = None
        self._last_samples: list[MotorSample] = []
        self.telemetry_hub = TelemetryHub()
        self._motors_discovered = False
        self._snapshot_read_error: str | None = None
        self._fault: FaultStatus | None = None
        self._fault_response: dict | None = None
        self._diagnosis = FaultDiagnosisEngine(
            DiagnosisThresholds.from_config(station_config.raw)
        )
        self._discovery_policy = MotorDiscoveryPolicy.from_config(station_config.raw)
        self._protective_damping = None
        self._damping_transition = False
        self._damping_guard = threading.RLock()
        self._shutdown_intent_guard = threading.RLock()
        self._protective_requests = 0
        self._shutdown_committed = False
        self._position_dispatch_lock = threading.Lock()
        self._position_hold_stop = threading.Event()
        self._position_hold_thread: threading.Thread | None = None
        self._position_hold_target: np.ndarray | None = None
        self._default_return_active = threading.Event()
        self._default_return_stop = threading.Event()
        self._motor_recovery_active = threading.Event()
        self.backend.set_control_watchdog(
            self._diagnosis.thresholds.heartbeat_stale_seconds,
            self._on_control_timeout,
        )

    def _on_control_timeout(self, message: str) -> None:
        """Publish the fault without waiting for hardware or command locks."""
        self._position_hold_stop.set()
        self._default_return_stop.set()
        manual = self._manual
        if manual is not None:
            manual.request_stop()
        fault = FaultStatus(message=message, kind="ControlTimeout",
                            timestamp_s=time.monotonic())
        self._fault = fault
        playback = self._playback
        if playback is not None:
            playback.signal_fault(fault)
        state = self.state_machine.state
        if state is not StationState.FAULT:
            try:
                self.state_machine.transition(StationState.FAULT, expected=state)
            except InvalidStateTransition:
                pass

    @property
    def state(self) -> StationState:
        return self.state_machine.state

    @property
    def trajectory(self) -> TrajectoryData | None:
        with self._lock:
            return self._trajectory

    @property
    def playback(self) -> PlaybackController | None:
        with self._lock:
            return self._playback

    @property
    def position_hold_active(self) -> bool:
        with self._lock:
            return (
                self._position_hold_thread is not None
                and self._position_hold_thread.is_alive()
            )

    @property
    def manual_control_active(self) -> bool:
        with self._lock:
            return self._manual is not None and self._manual.active

    def connect(self) -> None:
        """Backward-compatible discover plus enable sequence."""

        self.discover_motors()
        self.enable_motors()

    def discover_motors(self) -> None:
        if self.config.raw.get("chain_scan_only"):
            raise FactoryControllerError("只读扫描期间，请在电机串联测试页接入选中电机")
        with self._lock:
            # Maintenance takes exclusive ownership by closing the discovery
            # transport. A later explicit scan must reopen it without enabling.
            if self.state_machine.state is StationState.CONNECTED and not self.backend.connected:
                self.state_machine.transition(StationState.DISCONNECTED, expected=StationState.CONNECTED)
            self.state_machine.require(StationState.DISCONNECTED)
            self._default_return_stop.clear()
            self._motor_recovery_active.set()
            try:
                self._motors_discovered = False
                self.backend.open_transport()
                self._last_samples = self._confirm_motor_feedback(
                    "motor discovery", allow_errors=True,
                    timeout_s=self._discovery_policy.timeout_s,
                    poll_interval_s=self._discovery_policy.poll_interval_s,
                )
                self._fault = None
                self._motors_discovered = True
                self.state_machine.transition(
                    StationState.CONNECTED, expected=StationState.DISCONNECTED
                )
            except Exception as exc:
                self._set_fault(exc, samples=self._last_samples)
                raise
            finally:
                self._motor_recovery_active.clear()

    def enable_motors(self) -> None:
        if self.config.raw.get("chain_scan_only"):
            raise FactoryControllerError("只读扫描不能使能")
        with self._lock:
            self.state_machine.require(StationState.CONNECTED)
            if self.backend.motors_enabled:
                raise FactoryControllerError("motors are already enabled")
            # Never leave a pending physical enable behind a client timeout
            # while read-only version discovery is still in progress.
            if self.backend.motor_protocols_pending():
                raise MotorProtocolPending("电机固件和协议正在读取，本次未下发使能；请稍后重试")
            self._default_return_stop.clear()
            self._motor_recovery_active.set()
            try:
                self.backend.prepare_motor_protocols(self._check_motor_operation_cancelled)
                before = self._confirm_motor_feedback("before motor enable")
                self._check_motor_positions(before)
                self._check_motor_operation_cancelled()
                handshake = self.backend.enable_motors()
                first_deadline = self.backend.first_command_deadline
                self._last_samples = self._confirm_motor_feedback(
                    "after motor enable", baseline=before, updates=1, require_drive_enabled=True,
                    initial_samples=handshake, deadline_s=first_deadline,
                )
                self._check_motor_positions(self._last_samples)
                self._check_motor_operation_cancelled()
                positions = np.asarray(
                    [sample.pos_rad for sample in self._last_samples], dtype=np.float64
                )
                self._start_position_hold(positions, self._last_samples, first_deadline)
            except MotorProtocolPending:
                # This click scheduled a read-only scan or met an in-flight
                # one. No deferred enable and no station fault.
                raise
            except Exception as exc:
                if self.state is not StationState.FAULT or not self._fault or self._fault.kind != "ControlTimeout":
                    self._set_fault(exc, samples=self._last_samples)
                raise
            finally:
                self._motor_recovery_active.clear()

    def _check_motor_operation_cancelled(self) -> None:
        if self._default_return_stop.is_set():
            raise FactoryControllerError("motor operation interrupted by stop request")

    def _check_motor_positions(self, samples: list[MotorSample]) -> None:
        positions = np.asarray([sample.pos_rad for sample in samples], dtype=np.float64)
        if not np.all(np.isfinite(positions)):
            raise FactoryControllerError("motor feedback contains non-finite positions")
        for name, comparison in (("motor_min_rad", np.less), ("motor_max_rad", np.greater)):
            raw = getattr(self.config.safety_limits, name)
            if raw is None:
                continue
            limits = np.asarray(raw, dtype=np.float64)
            if limits.ndim == 0:
                limits = np.full(positions.shape, float(limits))
            else:
                limits = limits.reshape(-1)
            if limits.shape != positions.shape:
                raise FactoryControllerError(
                    f"{name} must be scalar or contain {positions.size} values"
                )
            violating = np.flatnonzero(comparison(positions, limits))
            if violating.size:
                index = int(violating[0])
                raise FactoryControllerError(
                    f"motor[{index}] initial position {positions[index]:.6f} violates {name}={limits[index]:.6f}"
                )

    def _confirm_motor_feedback(
        self,
        phase: str,
        *,
        allow_errors: bool = False,
        baseline: list[MotorSample] | None = None,
        updates: int = 2,
        timeout_s: float | None = None,
        poll_interval_s: float = 0.005,
        require_drive_enabled: bool = False,
        initial_samples: list[MotorSample] | None = None,
        deadline_s: float | None = None,
    ) -> list[MotorSample]:
        """Require new replies from every motor; cached zero errors cannot pass.

        Read-only refresh is backend/type-specific. In particular this never
        calls EVO's enable-producing status query. After enable only passive
        replies are accepted by the hardware backend, before position hold.
        """
        previous = baseline if baseline is not None else self.backend.read_samples()
        if len(previous) != len(self.config.entries):
            raise FactoryControllerError(f"{phase}: feedback motor count does not match configuration")
        stamps = [sample.timestamp_s for sample in previous]
        progress = [0] * len(previous)
        # Only disabled discovery supplies a longer startup budget. Enable and
        # fault-reset gates retain their strict budget and freshness threshold.
        budget = (min(1.0, self._diagnosis.thresholds.stale_seconds)
                  if timeout_s is None else timeout_s)
        started = time.monotonic()
        deadline = started + budget
        if deadline_s is not None:
            # Reserve one control period for submitting the measured-pose hold.
            deadline = min(deadline, deadline_s - 1.0 / self.config.control_rate_hz)
        stale_seconds = self._diagnosis.thresholds.stale_seconds
        logger.info("Motor feedback confirmation started: phase=%s timeout_s=%.3f motors=%d",
                    phase, deadline - started, len(previous))
        while True:
            self._check_motor_operation_cancelled()
            if initial_samples is None:
                self.backend.refresh_feedback()
                samples = self.backend.read_samples()
            else:
                now = time.monotonic()
                samples = [row.with_feedback_age(now) for row in initial_samples]
                initial_samples = None
            if len(samples) != len(previous):
                raise FactoryControllerError(f"{phase}: feedback motor count changed during confirmation")
            self._last_samples = samples
            self.telemetry_hub.publish(samples)
            for index, sample in enumerate(samples):
                entry = self.config.entries[index]
                if require_drive_enabled and (sample.bus, sample.motor_id, sample.joint_name) != (
                        entry.interface, entry.motor_id, entry.joint_name):
                    raise FactoryControllerError(f"{phase}: unexpected feedback identity for {entry.interface}#{entry.motor_id}")
                fresh = (
                    np.isfinite(sample.timestamp_s)
                    and sample.timestamp_s > 0
                    and np.isfinite(sample.feedback_age_s)
                    and 0 <= sample.feedback_age_s < stale_seconds
                )
                if (fresh and sample.timestamp_s > stamps[index] and not allow_errors
                        and sample.fault_code_available and sample.error_id):
                    raise FactoryControllerError(
                        f"{phase}: motor error: bus={sample.bus}:id={sample.motor_id}:error_id={sample.error_id} "
                        f"protocol_profile={sample.lro_protocol_profile}"
                    )
                if (not fresh or (not allow_errors and not sample.fault_code_available)
                        or (require_drive_enabled and sample.lro_protocol_profile == "v1.03"
                            and sample.drive_enabled is not True)):
                    progress[index] = 0
                elif sample.timestamp_s > stamps[index]:
                    if not np.isfinite(sample.pos_rad):
                        raise FactoryControllerError(f"{phase}: non-finite position: bus={sample.bus}:id={sample.motor_id}")
                    # Two replies separated by an expired interval do not
                    # establish stable readiness in the longer startup window.
                    if sample.timestamp_s - stamps[index] >= stale_seconds:
                        progress[index] = 0
                    stamps[index] = sample.timestamp_s
                    progress[index] = min(updates, progress[index] + 1)
            if require_drive_enabled:
                self.backend.pending_enable_motor_ids = tuple(
                    sample.motor_id for sample, count in zip(samples, progress) if count < updates
                )
            self._check_motor_operation_cancelled()
            now = time.monotonic()
            if now >= deadline:
                missing = ",".join(
                    str(sample.motor_id) for index, sample in enumerate(samples)
                    if progress[index] < updates
                ) or "all"
                pending = "; ".join(
                    f"{sample.bus or self.config.entries[index].interface}#{sample.motor_id}"
                    f"[{sample.joint_name or self.config.entries[index].joint_name}]"
                    f"({progress[index]}/{updates},age_s="
                    + (f"{sample.feedback_age_s:.3f}" if sample.timestamp_s > 0
                       and np.isfinite(sample.feedback_age_s) else "none") + ")"
                    for index, sample in enumerate(samples) if progress[index] < updates
                )
                detail = (f"{phase}: fresh feedback timeout: motor_ids={missing}; "
                          f"elapsed_s={now - started:.3f}; pending={pending}")
                logger.warning(detail)
                raise FactoryControllerError(detail)
            if all(count >= updates for count in progress) and all(
                np.isfinite(sample.feedback_age_s)
                and sample.feedback_age_s < stale_seconds
                for sample in samples
            ):
                logger.info("Motor feedback confirmed: phase=%s elapsed_s=%.3f motors=%d",
                            phase, now - started, len(samples))
                return samples
            # Event waiting wakes immediately on software disable/disconnect;
            # no Qt objects or additional worker threads are created per poll.
            self._default_return_stop.wait(min(poll_interval_s, deadline - now))

    def reset_motor_fault(self) -> None:
        """Explicit fault reset only; leave the transport open and torque disabled."""
        # Reject a healthy enabled station before disturbing its position hold.
        with self._lock:
            self.state_machine.require({
                StationState.DISCONNECTED, StationState.CONNECTED,
                StationState.FAULT, StationState.ARMED, StationState.COMPLETED,
            })
            if self.backend.motors_enabled:
                raise FactoryControllerError("disable motors before resetting motor faults")
            playback, zeroing = self._playback, self._zeroing
        if playback is not None and not playback.wait(timeout=1.0):
            raise FactoryControllerError("wait for playback to stop before resetting motor faults")
        if zeroing is not None and zeroing.state.value in {"idle", "prepared", "reading"}:
            zeroing.abort("motor fault reset")
        self._stop_manual_session()
        self._stop_position_hold()
        with self._lock:
            self.state_machine.require({
                StationState.DISCONNECTED, StationState.CONNECTED,
                StationState.FAULT, StationState.ARMED, StationState.COMPLETED,
            })
            if self.backend.motors_enabled:
                raise FactoryControllerError("disable motors before resetting motor faults")
            self._default_return_stop.clear()
            self._motor_recovery_active.set()
            try:
                self._motors_discovered = False
                if self.backend.connected:
                    self.backend.disconnect()
                self.backend.open_transport()
                self.backend.prepare_motor_protocols(self._check_motor_operation_cancelled)
                before = self._confirm_motor_feedback("before fault reset", allow_errors=True)
                self._check_motor_operation_cancelled()
                self.backend.clear_errors()
                self._confirm_motor_feedback("after fault reset", baseline=before)
                self._check_motor_operation_cancelled()
                state = self.state_machine.state
                if state is not StationState.CONNECTED:
                    self.state_machine.transition(StationState.CONNECTED, expected=state)
                self._fault = None
                self._motors_discovered = True
                self._playback = None
                self._zeroing = None
                self._trajectory = None
            except Exception as exc:
                self._set_fault(exc, samples=self._last_samples)
                raise
            finally:
                self._motor_recovery_active.clear()

    def load_trajectory(self, path: Path | str) -> TrajectoryData:
        if self.config.limb == "motor_chain":
            raise FactoryControllerError("独立串联测试不允许整组轨迹回放，请重新配置对应总成")
        with self._lock:
            if self._manual is not None and self._manual.active:
                raise FactoryControllerError(
                    "stop manual control before loading a trajectory"
                )
            self.state_machine.require(
                {
                    StationState.DISCONNECTED,
                    StationState.CONNECTED,
                    StationState.COMPLETED,
                }
            )
            trajectory = import_trajectory(
                path,
                limb=self.config.limb,
                motor_count=len(self.config.entries),
            )
            # Import only performs trajectory-intrinsic checks.  The first-frame
            # delta depends on live feedback and belongs to arm(), where the HMI
            # can offer a controlled return-to-default recovery without losing
            # the newly uploaded trajectory.
            preflight_trajectory(
                trajectory,
                entries=self.config.entries,
                config=self.config.raw,
                limits=self.config.safety_limits,
                current_motor_pos=None,
                check_velocity=False,
            )
            self._trajectory = trajectory
            if self.state_machine.state is StationState.COMPLETED:
                # A new trajectory requires a fresh arm() with live feedback.
                self.state_machine.transition(
                    StationState.CONNECTED, expected=StationState.COMPLETED
                )
            return trajectory

    # Name used by service/RPC layers.
    import_trajectory = load_trajectory

    def arm(self) -> None:
        with self._lock:
            if self._manual is not None and self._manual.active:
                raise FactoryControllerError(
                    "stop manual control before arming playback"
                )
            self.state_machine.require(
                StationState.CONNECTED
            )
            if not self.backend.motors_enabled:
                raise FactoryControllerError("enable motors before arming")
            if self._trajectory is None:
                raise FactoryControllerError("load a trajectory before arming")
            parameters = automatic_completion_parameters(self.config)
            samples = self.backend.read_samples()
            self._last_samples = samples
            self.telemetry_hub.publish(samples)
            for sample in samples:
                issue = sample.feedback_issue(self._diagnosis.thresholds.stale_seconds)
                if issue:
                    error = FactoryControllerError(f"arm feedback: {sample.bus}#{sample.motor_id} {issue}")
                    self._set_fault(error, samples=samples)
                    raise error
            faulted = [sample for sample in samples if sample.error_id != 0]
            if faulted:
                error = FactoryControllerError(
                    "cannot arm while motors report errors: "
                    + ", ".join(
                        f"bus={sample.bus}:id={sample.motor_id}:error_id={sample.error_id}"
                        for sample in faulted
                    )
                )
                self._set_fault(error, samples=samples)
                raise error
            current = np.asarray(
                [sample.pos_rad for sample in samples], dtype=np.float64
            )
            preflight_trajectory(
                self._trajectory,
                entries=self.config.entries,
                config=self.config.raw,
                limits=self.config.safety_limits,
                current_motor_pos=current,
                check_velocity=False,
                check_initial_gap=False,
            )
            if parameters is not None:
                parameters.check_trajectory(self.config, self._trajectory, check_dynamics=False)
            approach = plan_first_frame_approach(self.config, current, self._trajectory.motor_pos[0], parameters=parameters)
            self._trajectory.preflight = replace(self._trajectory.preflight, approach=approach.to_dict())
            self.state_machine.transition(
                StationState.ARMED, expected=self.state_machine.state
            )

    def start(
        self,
        options: PlaybackOptions | None = None,
        *,
        loop: bool = False,
        cycles: int = 0,
        duration_s: float | None = None,
        speed: float = 1.0,
        record_rate_hz: float = 20.0,
        test_id: str | None = None,
        robot_id: str | None = None,
        completion_mode: str = "configured",
        parking_pose_confirmed: bool = False,
    ) -> None:
        with self._lock:
            self.state_machine.require(StationState.ARMED)
            if self._trajectory is None:
                raise FactoryControllerError("no trajectory is loaded")
        self._stop_position_hold()
        try:
            with self._lock:
                self.state_machine.require(StationState.ARMED)
                assert self._trajectory is not None
                playback_options = options or PlaybackOptions(
                    loop=loop,
                    cycles=cycles,
                    duration_s=duration_s,
                    speed=speed,
                    completion_mode=completion_mode,
                    parking_pose_confirmed=parking_pose_confirmed,
                )
                socketcan = tuple(sorted({entry.interface for entry in self.config.entries
                                          if entry.interface_type.lower() in {"can", "canfd"}}))
                can_trace = (CanFaultTrace(self.can_trace_root, socketcan, test_id)
                             if self.can_trace_root is not None and socketcan else None)
                candidate = PlaybackController(
                    self.backend,
                    self.config,
                    self._trajectory,
                    state_machine=self.state_machine,
                    enable_watchdog=self.enable_watchdog,
                    enable_recording=self.enable_recording,
                    record_output=self.record_output,
                    record_rate_hz=record_rate_hz,
                    test_id=test_id,
                    robot_id=robot_id,
                    on_fault=self._on_playback_fault,
                    on_protective_fault=self._request_protective_fault,
                    on_complete=self._on_playback_complete,
                    completion_output=self.completion_output,
                    telemetry_hub=self.telemetry_hub,
                    can_trace=can_trace,
                )
                previous_playback = self._playback
                self._playback = candidate
                try:
                    candidate.start(playback_options)
                except Exception:
                    self._playback = previous_playback
                    raise
        except Exception:
            try:
                if self.state_machine.state is not StationState.FAULT:
                    self._resume_position_hold_from_feedback()
            except Exception:
                pass
            raise

    def pause(self) -> None:
        playback = self._require_playback()
        playback.pause()

    def resume(self) -> None:
        playback = self._require_playback()
        playback.resume()

    def finish(self, reason: str | None = None, *, complete_cycle: bool = False) -> None:
        self._require_playback().finish(reason=reason, complete_cycle=complete_cycle)

    def stop(self, *, wait: bool = True, timeout: float = 2.0, reason: str | None = None) -> None:
        playback = self._require_playback()
        playback.stop(wait=wait, timeout=timeout, reason=reason)

    def manual_move(
        self,
        targets_rad: np.ndarray | list[float],
        *,
        speed_rad_s: float,
    ) -> None:
        with self._lock:
            self.state_machine.require(StationState.CONNECTED)
            if not self.backend.connected or not self.backend.motors_enabled:
                raise FactoryControllerError(
                    "manual control requires discovered and enabled motors"
                )
            if self._zeroing is not None and self._zeroing.state.value in {
                "idle",
                "prepared",
                "reading",
            }:
                raise FactoryControllerError(
                    "manual control is unavailable during motor zeroing"
                )
            manual = self._manual
        chain = self.config.limb == "motor_chain"
        if chain:
            from .chain_session import check_samples
            checked = check_samples(self)
        if manual is None or not manual.active:
            samples = checked if chain else self.backend.read_samples()
            initial = np.asarray(
                [sample.pos_rad for sample in samples],
                dtype=np.float64,
            )
            if not chain:
                self._stop_position_hold()
            manual = ManualControlSession(
                self.backend,
                self.config,
                initial,
                on_fault=self._on_manual_fault,
            )
            manual.move(targets_rad, speed_rad_s=speed_rad_s)
            if chain:
                self._stop_position_hold()
            with self._lock:
                self._manual = manual
                self._last_samples = samples
                self.telemetry_hub.publish(samples)
            try:
                manual.start()
            except Exception:
                with self._lock:
                    if self._manual is manual:
                        self._manual = None
                self._start_position_hold(initial)
                raise
        else:
            manual.move(targets_rad, speed_rad_s=speed_rad_s)

    def manual_stop(self) -> None:
        manual = self._stop_manual_session()
        if manual is None:
            raise FactoryControllerError("manual control is not active")
        if (
            self.backend.connected
            and self.backend.motors_enabled
            and self.state_machine.state is StationState.CONNECTED
        ):
            self._resume_position_hold_from_feedback()

    def prepare_next_run(self) -> None:
        with self._lock:
            self.state_machine.require(StationState.COMPLETED)
            if self._manual is not None and self._manual.active:
                raise FactoryControllerError(
                    "stop manual control before preparing the next run"
                )
            self.state_machine.transition(
                StationState.CONNECTED,
                expected=StationState.COMPLETED,
            )
            self._trajectory = None
            self._playback = None
            self._fault = None

    def reset(self, *, to_default: bool = False) -> None:
        if to_default and self.config.limb == "motor_chain":
            raise FactoryControllerError("串联测试没有机构默认位置")
        if not to_default:
            self.reset_motor_fault()
            return
        with self._lock:
            self.state_machine.require({StationState.CONNECTED, StationState.ARMED, StationState.COMPLETED})
            if not self.backend.connected or not self.backend.motors_enabled:
                raise FactoryControllerError("enable healthy motors before returning to default; reset motor faults separately")
            self._check_default_return_feedback(self.backend.read_samples())
        self._stop_manual_session()
        with self._lock:
            state = self.state_machine.state
            playback = self._playback
            zeroing = self._zeroing
        if state in {StationState.RUNNING, StationState.PAUSED}:
            assert playback is not None
            playback.stop(wait=True)
        if zeroing is not None and zeroing.state.value in {
            "idle",
            "prepared",
            "reading",
        }:
            zeroing.abort("station reset")

        self._stop_position_hold()
        hold_target: np.ndarray | None = None
        with self._lock:
            state = self.state_machine.state
            if state not in {
                StationState.CONNECTED,
                StationState.ARMED,
                StationState.COMPLETED,
                StationState.FAULT,
            }:
                raise InvalidStateTransition(
                    f"reset is not allowed from {state.value}"
                )
            self._default_return_stop.clear()
            if to_default:
                self._default_return_active.set()
            try:
                if state is StationState.FAULT or not self.backend.motors_enabled:
                    raise FactoryControllerError("reset motor faults and explicitly enable before returning to default")
                samples = self.backend.read_samples()
                self._last_samples = samples
                self._check_default_return_feedback(samples)
                faulted = [sample for sample in samples if sample.error_id != 0]
                if faulted:
                    raise FactoryControllerError(
                        "cannot return to default while motors report errors: "
                        + ", ".join(
                            f"id={sample.motor_id}:error_id={sample.error_id}"
                            for sample in faulted
                        )
                    )
                current = np.asarray(
                    [sample.pos_rad for sample in samples],
                    dtype=np.float64,
                )
                if not np.all(np.isfinite(current)):
                    raise FactoryControllerError(
                        "cannot return to default with non-finite motor feedback"
                    )
                hold_target = current.copy()
                if to_default:
                    target = motor_default_positions(
                        self.config.raw, self.config.limb
                    )
                    next_tick = time.monotonic()
                    last_feedback_at = float("-inf")
                    # Match the script's KP schedule; KD stays at its normal
                    # value. Keep a smooth approach during the half-KP stage.
                    for duration_s, kp_scale in ((1.0, 0.5), (2.0, 1.0)):
                        steps = max(2, round(self.config.control_rate_hz * duration_s))
                        for step in range(steps):
                            if self._default_return_stop.is_set():
                                raise FactoryControllerError(
                                    "return to default interrupted by stop request"
                                )
                            now = time.monotonic()
                            if now - last_feedback_at >= 0.05:
                                samples = self.backend.read_samples()
                                self._last_samples = samples
                                self.telemetry_hub.publish(samples)
                                self._check_default_return_feedback(samples)
                                last_feedback_at = now
                            if kp_scale == 0.5:
                                x = float(step + 1) / float(steps)
                                blend = x * x * (3.0 - 2.0 * x)
                                command = current + (target - current) * blend
                            else:
                                command = target
                            self.backend.command_mit(command, kp_scale=kp_scale)
                            next_tick += duration_s / steps
                            delay = next_tick - time.monotonic()
                            if delay > 0.0:
                                time.sleep(delay)
                    hold_target = target.copy()
                self._last_samples = self.backend.read_samples()
                if to_default:
                    if self._default_return_stop.is_set():
                        raise FactoryControllerError(
                            "return to default interrupted by stop request"
                        )
                    self._check_default_return_feedback(self._last_samples)
            except Exception as exc:
                self._set_fault(exc, samples=self._last_samples)
                raise
            finally:
                self._default_return_active.clear()
            if state is not StationState.CONNECTED:
                self.state_machine.transition(
                    StationState.CONNECTED, expected=state
                )
            self._fault = None
            self._playback = None
            self._zeroing = None
        assert hold_target is not None
        try:
            self._start_position_hold(hold_target)
        except Exception as exc:
            with self._lock:
                self._set_fault(exc, samples=self._last_samples)
            raise

    def request_motion_stop(self) -> bool:
        """Cancel return, discovery, enable or fault reset without its command lock.

        This only cancels an existing operation. It never enables, clears errors,
        or starts motion; the caller still executes its normal disable command.
        """
        from .live_limit_probe import ProbeWorker
        if isinstance(self._manual, ProbeWorker):
            self._manual.request_stop()
            return True
        playback = self._playback
        if playback is not None and playback.running:
            playback._stop_event.set()
            return True
        if not (self._default_return_active.is_set() or self._motor_recovery_active.is_set()):
            return False
        self._default_return_stop.set()
        return True

    def _check_default_return_feedback(self, samples: list[MotorSample]) -> None:
        self._check_motor_feedback(samples, "return to default")

    def _check_motor_feedback(self, samples: list[MotorSample], phase: str) -> None:
        for sample in samples:
            issue = sample.feedback_issue(self._diagnosis.thresholds.stale_seconds)
            if issue:
                raise FactoryControllerError(f"{phase} feedback stale: id={sample.motor_id} bus={sample.bus} {issue}")
            if sample.error_id != 0:
                raise FactoryControllerError(
                    f"{phase} feedback error: id={sample.motor_id}:error_id={sample.error_id} "
                    f"bus={sample.bus} protocol_profile={sample.lro_protocol_profile}"
                )
            if not np.isfinite(sample.pos_rad):
                raise FactoryControllerError(f"{phase} has non-finite feedback: id={sample.motor_id}")

    def enter_protective_damping(self, reason: str, kd: float = 1.0, expected_generation=None,
                                *, trigger_fault: FaultStatus | None = None):
        # Register before waiting on the transition lock. Ordinary shutdown
        # yields to any protection intent that precedes its final commit.
        with self._shutdown_intent_guard:
            self._protective_requests += 1
        try:
            return self._enter_protective_damping(reason, kd, expected_generation,
                                                   trigger_fault=trigger_fault)
        finally:
            with self._shutdown_intent_guard:
                self._protective_requests -= 1

    def limit_fault_damping(self, worker, reason):
        """Hand off on the exiting probe thread. Never wait behind a caller joining it."""
        if not self._damping_guard.acquire(blocking=False):
            return None
        try:
            if (self._manual is not worker or worker.stop_event.is_set()
                    or worker.thread is not threading.current_thread()
                    or worker._handoff_lock is not None):
                return None
            with self._shutdown_intent_guard:
                if self._shutdown_committed:
                    return None
                self._protective_requests += 1
            try:
                return self._enter_protective_damping(reason, 2.0, worker._handoff_generation,
                                                       probe_owner=worker)
            finally:
                with self._shutdown_intent_guard:
                    self._protective_requests -= 1
        finally:
            self._damping_guard.release()

    def _enter_protective_damping(self, reason: str, kd: float = 1.0, expected_generation=None,
                                 *, probe_owner=None, trigger_fault: FaultStatus | None = None):
        from .protective_damping import ProtectiveDamping
        with self._damping_guard:
            origin_generation=self.backend.control_generation if expected_generation is None else expected_generation
            if origin_generation != self.backend.control_generation:return None
            if self._protective_damping is not None and self._protective_damping.snapshot()['active']:
                return self._protective_damping.snapshot()
            if not self.backend.connected or not self.backend.motors_enabled:
                return None
            self._damping_transition = True
            try:
                playback = self._playback
                if playback is not None and playback.running:
                    if self.state in {StationState.RUNNING, StationState.PAUSED}:
                        playback.stop(reason=reason)
                    else:
                        playback._stop_event.set()
                        if not playback.wait(2):raise TimeoutError('playback did not stop for protective damping')
                if probe_owner is None:
                    self._stop_manual_session()
                    self._stop_position_hold()
                elif probe_owner.stop_event.is_set():
                    return None
                if not self.backend.motors_enabled:
                    return None
                def observe(samples):
                    with self._lock:self._last_samples = samples
                    self.telemetry_hub.publish(samples)
                session = ProtectiveDamping(self.backend,rate_hz=min(200.,self.config.control_rate_hz),
                    kd=kd,on_samples=observe,overtemperature_c=self._diagnosis.thresholds.overtemperature_c,
                    expected_generation=origin_generation,
                    limit_probe=probe_owner)
                self._protective_damping = session
                original = trigger_fault or FaultStatus(message=reason, timestamp_s=time.monotonic())
                self._fault = replace(
                    original, message=f'{reason}；保护阻尼 Kd={kd:g}，承重未确认',
                    kind='OperatorControlLost' if reason=='operator lease expired' else 'SoftwareFaultProtectiveStop',
                )
                self._fault_response = {'playback_stop':'stopped','disable_request':'not_requested',
                    'disable_feedback':'unknown','safe_confirmed':False,'protective_damping':'requested'}
                if self.state is not StationState.FAULT:
                    self.state_machine.transition(StationState.FAULT,expected=self.state)
                session.start()
                return session.snapshot()
            finally:
                self._damping_transition = False

    def _stop_protective_damping(self, *, request_only=False):
        session = self._protective_damping
        if session is not None:
            session.stop_event.set()
            self.backend.cancel_protective_damping()
            if not request_only:session.stop()

    def _require_no_shutdown_protection(self) -> None:
        # Caller holds _damping_guard; intent lock never spans I/O or joins.
        session = self._protective_damping
        with self._shutdown_intent_guard:
            if (self._damping_transition or self._protective_requests
                    or getattr(self, "_protective_fault_pending", False)
                    or session is not None and session.snapshot().get("active") is True):
                raise FactoryControllerError("保护阻尼正在建立或运行；先可靠支撑机构并显式失能，再关闭服务")

    def disconnect_for_shutdown(self, *, site_isolated: bool = False) -> None:
        """Order ordinary exit against active and pending protection, atomically."""
        with self._damping_guard:
            self._require_no_shutdown_protection()
            try:
                self._disconnect(shutdown=True, site_isolated=site_isolated)
            finally:
                with self._shutdown_intent_guard:
                    self._shutdown_committed = False

    def disconnect(self) -> None:
        # Existing explicit operator disconnect retains its semantics.
        self._disconnect()

    def _disconnect(self, *, shutdown: bool = False, site_isolated: bool = False) -> None:
        self._stop_protective_damping(request_only=True)
        self.request_motion_stop()
        self._stop_manual_session()
        with self._lock:
            state = self.state_machine.state
            playback = self._playback
            zeroing = self._zeroing
        if state in {StationState.RUNNING, StationState.PAUSED} and playback is not None:
            try:
                playback.stop(wait=True)
            except InvalidStateTransition:
                if not playback.wait(timeout=2.0):
                    raise FactoryControllerError("playback did not stop before disconnect")
        if zeroing is not None and zeroing.state.value in {
            "idle",
            "prepared",
            "reading",
        }:
            zeroing.abort("station disconnect")

        self._stop_position_hold()
        if shutdown:
            # Fault callbacks register without waiting for _damping_guard, so
            # a fault during stop/join cannot deadlock and wins before commit.
            with self._shutdown_intent_guard:
                self._require_no_shutdown_protection()
                self._shutdown_committed = True
            # Later transitions wait for _damping_guard, then recheck backend
            # generation/connected/enabled after this committed disconnect.
        disconnect_error: Exception | None = None
        try:
            if self.backend.connected:
                # The backend owns stop confirmation and handle release as
                # one transaction. A separate disable here would destroy a
                # never-enabled read-only close's provenance on missing replies
                # before that transaction can choose its release policy.
                if site_isolated:
                    self.backend.disconnect_site_isolated()
                else:
                    self.backend.disconnect()
        except Exception as exc:
            disconnect_error = exc

        self._stop_protective_damping()
        with self._lock:
            state = self.state_machine.state
            if disconnect_error is not None:
                self._set_fault(disconnect_error, samples=self._last_samples)
            elif state is not StationState.DISCONNECTED:
                self.state_machine.transition(
                    StationState.DISCONNECTED, expected=state
                )
            self._last_samples = []
            self._motors_discovered = False
            self._playback = None
            self._zeroing = None
            if disconnect_error is not None:
                self._fault = FaultStatus(
                    message=str(disconnect_error),
                    kind=disconnect_error.__class__.__name__,
                    timestamp_s=time.monotonic(),
                )
        if disconnect_error is not None:
            raise disconnect_error

    def disable_motors(self, *, reason: str = "software disable") -> None:
        """Immediately remove motor torque without closing the transport."""

        from .live_limit_probe import ProbeWorker
        if isinstance(self._manual, ProbeWorker):
            self._manual.request_stop(f"收到显式失能请求（{reason}）")
        self._stop_protective_damping(request_only=True)
        self.request_motion_stop()
        self._stop_manual_session()
        self._stop_position_hold()
        with self._lock:
            if self.backend.connected:
                self.backend.disable_motors()
            state = self.state_machine.state
            if state in {StationState.ARMED, StationState.COMPLETED}:
                self.state_machine.transition(
                    StationState.CONNECTED,
                    expected=state,
                )
            elif state in {
                StationState.RUNNING,
                StationState.PAUSED,
                StationState.STOPPING,
            }:
                self._set_fault(
                    RuntimeError(reason),
                    samples=self._last_samples,
                )

        self._stop_protective_damping()

    def zero_motors(self, indices: list[int] | tuple[int, ...]) -> dict[str, Any]:
        """Disable the station and set selected motor positions as zero."""

        normalized: list[int] = []
        for raw_index in indices:
            index = int(raw_index)
            if index < 0 or index >= len(self.config.entries):
                raise IndexError(f"motor index {index} is out of range")
            if index not in normalized:
                normalized.append(index)
        if not normalized:
            raise ValueError("at least one motor is required for zeroing")
        if self.config.limb == "motor_chain":
            if self.config.raw["chain_scan_only"] or self.backend.motors_enabled or self.position_hold_active:
                raise FactoryControllerError("请先接入电机并失能后再标零")
            if self.backend.motor_protocols_pending():
                raise FactoryControllerError("请等待读取固件和协议完成")
            biased = [self.config.entries[i].motor_id for i in normalized if self.config.entries[i].zero_offset != 0]
            if biased:
                raise FactoryControllerError(f"ID {biased} 零偏非零，无法核对机械零位。请将零偏设为 0 后重新接入，整批未执行")
        if any(self.config.entries[i].motor_type == "RP" for i in normalized):
            raise FactoryControllerError("RP 缺少可验证的标零回执，整批未执行")

        with self._lock:
            self.state_machine.require(StationState.CONNECTED)
            if not self.backend.connected:
                raise FactoryControllerError(
                    "motor transport must be connected before zeroing"
                )
            if self._manual is not None and self._manual.active:
                raise FactoryControllerError(
                    "stop manual control before motor zeroing"
                )
            zeroing = self._zeroing

        self._stop_position_hold()
        if zeroing is not None and zeroing.state.value in {
            "idle",
            "prepared",
            "reading",
        }:
            zeroing.abort("direct zeroing requested")
        with self._lock:
            self._zeroing = None

        if self.config.limb == "motor_chain":
            from .chain_session import check_samples

            ids = [int(self.config.entries[i].motor_id) for i in normalized]
            completed: list[int] = []
            uncertain: list[int] = []
            confirmed: list[dict[str, Any]] = []
            pending: list[dict[str, Any]] = []
            error = ""

            def fresh_disabled_samples() -> list[MotorSample]:
                # Even a recent reply may predate the disable or the previous
                # write. Only accept an observation from this read-only query.
                self._check_motor_operation_cancelled()
                before = self.backend.read_samples()
                requested = time.monotonic()
                self.backend.refresh_feedback()
                current = check_samples(self)
                for old, new in zip(before, current, strict=True):
                    if (new.timestamp_s <= requested or new.timestamp_s <= old.timestamp_s
                            or (old.feedback_sequence is not None and (
                                new.feedback_sequence is None or new.feedback_sequence <= old.feedback_sequence))):
                        raise FactoryControllerError(f"ID {new.motor_id} 未取得新的反馈")
                    # Legacy LRO has no drive bit. V1.03 requires explicit off.
                    if new.drive_enabled or (new.lro_protocol_profile == "v1.03" and new.drive_enabled is not False):
                        raise FactoryControllerError(f"ID {new.motor_id} 未确认失能")
                self._last_samples = current
                self.state_machine.require(StationState.CONNECTED)
                if (not self.backend.connected or self.backend.motors_enabled
                        or self.backend.control_generation != generation
                        or self.backend.motor_protocols_pending()):
                    raise FactoryControllerError("连接、使能状态或电机协议已改变")
                self._check_motor_operation_cancelled()
                return current

            with self._lock:
                self._default_return_stop.clear()
                self._motor_recovery_active.set()
                try:
                    self.backend.disable_motors()
                    generation = self.backend.control_generation
                    fresh_disabled_samples()
                    for index, motor_id in zip(normalized, ids, strict=True):
                        fresh_disabled_samples()
                        # A failed call may already have written to flash.
                        # Never retry or automatically advance past it.
                        uncertain.append(motor_id)
                        result = self.backend.submit_motor_zero(index, force_on_error=False)
                        if result is MotorZeroResult.CONFIRMED:
                            # Match MotorDriver::judgment_accuracy_threshold.
                            if abs(fresh_disabled_samples()[index].pos_rad) > 0.01:
                                raise FactoryControllerError(f"ID {motor_id} 回读位置未归零")
                            destination = confirmed
                        elif result is MotorZeroResult.SUBMITTED_PENDING_REBOOT:
                            destination = pending
                        else:
                            raise FactoryControllerError(f"ID {motor_id} 标零回执未确认")
                        destination.append({
                            "index": index, "motor_id": motor_id,
                            "joint_name": self.config.entries[index].joint_name,
                            "acknowledged": result is MotorZeroResult.CONFIRMED,
                            "status": result.value,
                        })
                        completed.append(uncertain.pop())
                except Exception as exc:
                    if not completed and not uncertain:
                        raise FactoryControllerError(f"标零中止，未执行 ID {ids}。{exc}") from exc
                    skipped = ids[len(completed) + len(uncertain):]
                    error = (f"标零中止，已提交 ID {completed}，结果待核实 ID {uncertain}，"
                             f"未执行 ID {skipped}。{exc}。请现场核实，勿重复下发。")
                finally:
                    self._motor_recovery_active.clear()
            return {
                "zeroed": confirmed, "pending_reboot": pending,
                "warnings": [error] if error else [], "motors_enabled": self.backend.motors_enabled,
                "completed_ids": completed, "uncertain_ids": uncertain,
                "skipped_ids": ids[len(completed) + len(uncertain):], "error": error,
            }

        # The hardware protocol requires set-zero while drives are unlocked.
        # Disable every motor because the position-hold path sends batched
        # commands and cannot safely exclude only one motor from that batch.
        self.backend.disable_motors()
        samples = self.backend.read_samples()
        sample_by_index = {int(sample.index): sample for sample in samples}
        faulted = [
            sample_by_index[index]
            for index in normalized
            if index in sample_by_index
            and int(sample_by_index[index].error_id) != 0
        ]
        if faulted:
            details = ", ".join(
                f"id={sample.motor_id}:error_id={sample.error_id}"
                for sample in faulted
            )
            raise FactoryControllerError(
                f"refusing to zero motors with active errors: {details}"
            )

        zeroed: list[dict[str, Any]] = []
        pending_reboot: list[dict[str, Any]] = []
        warnings: list[str] = []
        for index in normalized:
            entry = self.config.entries[index]
            result = self.backend.submit_motor_zero(
                index,
                force_on_error=False,
            )
            item = {
                "index": index,
                "motor_id": int(entry.motor_id),
                "joint_name": entry.joint_name,
                "acknowledged": result is MotorZeroResult.CONFIRMED,
                "status": result.value,
            }
            if result is MotorZeroResult.SUBMITTED_PENDING_REBOOT:
                pending_reboot.append(item)
                continue
            zeroed.append(item)
            if result is MotorZeroResult.UNCONFIRMED:
                warnings.append(
                    f"{entry.joint_name} (ID {entry.motor_id}) received the "
                    "set-zero command but did not report a near-zero position"
                )

        try:
            self.backend.refresh_feedback()
            refreshed = self.backend.read_samples()
        except Exception:
            refreshed = samples
        with self._lock:
            self._last_samples = refreshed
        return {
            "zeroed": zeroed,
            "pending_reboot": pending_reboot,
            "warnings": warnings,
            "motors_enabled": False,
        }

    def create_zeroing_session(self) -> MotorZeroingSession:
        with self._lock:
            self.state_machine.require(StationState.CONNECTED)
            if self._manual is not None and self._manual.active:
                raise FactoryControllerError(
                    "stop manual control before motor zeroing"
                )
        self._stop_position_hold()
        self.backend.disable_motors()
        with self._lock:
            self._zeroing = MotorZeroingSession(
                self.backend, station_state=self.state_machine
            )
            return self._zeroing

    # More compact spelling for direct Python users.
    zeroing_session = create_zeroing_session

    def wait(self, timeout: float | None = None) -> bool:
        playback = self.playback
        if playback is None:
            return True
        started = time.monotonic()
        if not playback.wait(timeout):
            return False
        remaining = None if timeout is None else max(0.0, timeout - (time.monotonic() - started))
        return playback.wait_recording(remaining)

    def _refresh_snapshot_feedback_locked(self) -> None:
        if self.config.raw.get("chain_scan_only"):
            return
        read_error = None
        read_attempted = False
        if self.backend.connected and self.state_machine.state not in {
            StationState.RUNNING,
            StationState.PAUSED,
            StationState.STOPPING,
        }:
            read_attempted = True
            try:
                if not self.backend.motors_enabled:
                    self.backend.refresh_feedback()
                self._last_samples = self.backend.read_samples()
            except Exception as exc:
                read_error = f"{type(exc).__name__}: {exc}"
        if read_error != self._snapshot_read_error:
            if read_error and not self._snapshot_read_error:
                logger.warning("Motor snapshot read failed; cached measurements are not current: %s", read_error)
            elif not read_error and self._snapshot_read_error and read_attempted:
                logger.info("Motor snapshot reading recovered")
            self._snapshot_read_error = read_error

    def sample_display_feedback(self) -> None:
        """Try one owned display observation without queuing behind a command."""
        if not self._lock.acquire(blocking=False):
            return
        try:
            self._refresh_snapshot_feedback_locked()
        finally:
            self._lock.release()

    def snapshot(self, *, refresh_feedback: bool = True) -> dict[str, Any]:
        with self._lock:
            playback = self._playback
            if playback is not None:
                playback_samples = playback.last_samples()
                if playback_samples and (
                    refresh_feedback or not self._last_samples or self.state_machine.state in {
                        StationState.RUNNING, StationState.PAUSED, StationState.STOPPING,
                    }
                ):
                    self._last_samples = playback_samples
                playback_snapshot = playback.snapshot()
                progress = playback_snapshot["progress"]
            else:
                playback_snapshot = None
                progress = None
            manual_snapshot = self._manual.snapshot() if self._manual else None
            if refresh_feedback:
                self._refresh_snapshot_feedback_locked()
            read_error = self._snapshot_read_error
            now = time.monotonic()
            view_samples = [sample.with_feedback_age(now) for sample in self._last_samples]
            joint_positions: list[float | None] = []
            if len(view_samples) == len(self.config.entries) and not read_error and all(
                sample.feedback_age_s < self._diagnosis.thresholds.stale_seconds
                for sample in view_samples
            ):
                try:
                    converted = motor_positions_to_joint(
                        self.config,
                        [sample.pos_rad for sample in view_samples],
                    )
                    joint_positions = [
                        json_number(float(value)) for value in converted
                    ]
                except Exception:
                    joint_positions = []
            zeroing = self._zeroing.snapshot() if self._zeroing else None
            return {
                "station": {
                    "state": self.state_machine.state.value,
                    "motion_readiness": motion_readiness(self.config),
                    "limb": self.config.limb,
                    "control_rate_hz": float(self.config.control_rate_hz),
                    "backend_connected": bool(self.backend.connected),
                    "motors_discovered": bool(self._motors_discovered and self.backend.connected),
                    "motors_enabled": bool(self.backend.motors_enabled),
                    "motor_protocols_pending": self.backend.connected and self.backend.motor_protocols_pending(),
                    "position_hold_active": self.position_hold_active,
                    "protective_damping": self._protective_damping.snapshot() if self._protective_damping else None,
                    "manual_control_active": bool(
                        manual_snapshot and manual_snapshot.get("active")
                    ),
                    "commands_inhibited": self.backend.commands_inhibited,
                    "control_stop_error": self.backend.control_stop_error,
                },
                "motors": [sample.to_dict() for sample in view_samples],
                "feedback_read_error": read_error,
                "joint_positions_rad": joint_positions,
                "trajectory": (
                    self._trajectory.to_dict() if self._trajectory else None
                ),
                "progress": progress,
                "fault_response": ({**(self._fault_response or {}),**self._protective_damping.snapshot()} if self._protective_damping is not None else
                    (playback_snapshot or {}).get("fault_response") or
                    ({**self._fault_response, "playback_stop": "requested" if playback and playback.running else "stopped"}
                     if self._fault_response else None)),
                "playback": playback_snapshot,
                "manual": manual_snapshot,
                "zeroing": zeroing,
                "fault": self._fault.to_dict() if self._fault else None,
                "timestamp_s": json_number(now),
            }

    def _require_playback(self) -> PlaybackController:
        with self._lock:
            if self._playback is None:
                raise FactoryControllerError("playback has not been started")
            return self._playback

    def _start_position_hold(
        self, target: np.ndarray | list[float],
        confirmed: list[MotorSample] | None = None, first_deadline: float | None = None,
    ) -> None:
        target_array = np.asarray(target, dtype=np.float64).reshape(-1)
        if target_array.shape != (len(self.config.entries),):
            raise ValueError(
                "position hold target count does not match configured motors"
            )
        if not np.all(np.isfinite(target_array)):
            raise ValueError("position hold target contains NaN or inf")
        if not self.backend.connected or not self.backend.motors_enabled:
            raise FactoryControllerError(
                "position hold requires connected and enabled motors"
            )

        self._stop_position_hold()
        stop_event = threading.Event()
        thread = threading.Thread(
            target=self._position_hold_loop,
            args=(target_array.copy(), stop_event, confirmed, first_deadline, self.backend.control_generation),
            name=f"factory-position-hold-{self.config.limb}",
            daemon=True,
        )
        with self._lock:
            self._position_hold_stop = stop_event
            self._position_hold_target = target_array.copy()
            self._position_hold_thread = thread
        try:
            thread.start()
        except Exception:
            with self._lock:
                if self._position_hold_thread is thread:
                    self._position_hold_thread = None
                    self._position_hold_target = None
            raise

    def _stop_position_hold(self, timeout: float = 2.0) -> None:
        with self._lock:
            stop_event = self._position_hold_stop
            thread = self._position_hold_thread
        stop_event.set()
        if thread is not None and thread is not threading.current_thread():
            thread.join(float(timeout))
            if thread.is_alive():
                raise TimeoutError("position hold thread did not stop in time")
        with self._lock:
            if self._position_hold_thread is thread:
                self._position_hold_thread = None
                self._position_hold_target = None

    def _position_hold_loop(
        self,
        target: np.ndarray,
        stop_event: threading.Event,
        confirmed: list[MotorSample] | None = None,
        first_deadline: float | None = None,
        generation: int | None = None,
    ) -> None:
        period = 1.0 / float(self.config.control_rate_hz)
        next_tick = time.monotonic()
        last_sample_at = float("-inf")
        samples: list[MotorSample] = []
        try:
            while not stop_event.is_set():
                now = time.monotonic()
                if confirmed is not None:
                    # The measured target is from this enable operation. Avoid
                    # waiting for another CAN reply or the enabling RPC's lock.
                    samples = [row.with_feedback_age(now) for row in confirmed]
                    confirmed = None
                    self._check_motor_feedback(samples, "initial position hold")
                    feedback_deadline = min(row.timestamp_s for row in samples) + self._diagnosis.thresholds.stale_seconds
                    first_deadline = min(first_deadline, feedback_deadline) if first_deadline is not None else feedback_deadline
                elif now - last_sample_at >= 0.05:
                    samples = self.backend.read_samples()
                    self._check_motor_feedback(samples, "position hold")
                    # Slow snapshot readers may skip a display update. The
                    # control loop still checks actual drive feedback above.
                    if self._lock.acquire(blocking=False):
                        try:
                            if self._position_hold_stop is stop_event:
                                self._last_samples = samples
                                self.telemetry_hub.publish(samples)
                        finally:
                            self._lock.release()
                    last_sample_at = now
                with self._position_dispatch_lock:
                    if stop_event.is_set():
                        break
                    if first_deadline is None:
                        self.backend.command_mit(target)
                    else:
                        self.backend.command_mit(target, expected_generation=generation,
                                                 dispatch_before=first_deadline, cancelled=stop_event)
                        first_deadline = None
                next_tick += period
                delay = next_tick - time.monotonic()
                if delay > 0.0:
                    stop_event.wait(delay)
                elif -delay > period * 4.0:
                    next_tick = time.monotonic()
        except Exception as exc:
            if not stop_event.is_set():
                with self._lock:
                    if self._position_hold_stop is stop_event:
                        self._set_fault(
                            FactoryControllerError(
                                f"continuous position hold failed: {exc}"
                            ),
                            samples=samples,
                        )
        finally:
            with self._lock:
                if (
                    self._position_hold_stop is stop_event
                    and self._position_hold_thread is threading.current_thread()
                ):
                    self._position_hold_thread = None
                    self._position_hold_target = None

    def _resume_position_hold_from_feedback(self) -> None:
        if (
            not self.backend.connected
            or not self.backend.motors_enabled
            or self.state_machine.state
            not in {
                StationState.CONNECTED,
                StationState.ARMED,
                StationState.COMPLETED,
            }
        ):
            return
        samples = self.backend.read_samples()
        target = np.asarray(
            [sample.pos_rad for sample in samples],
            dtype=np.float64,
        )
        with self._lock:
            self._last_samples = samples
            self.telemetry_hub.publish(samples)
        self._start_position_hold(target)

    def _stop_manual_session(self) -> ManualControlSession | None:
        with self._lock:
            manual = self._manual
        if manual is not None:
            manual.stop()
            with self._lock:
                if self._manual is manual:
                    self._manual = None
        return manual

    def _on_manual_fault(
        self,
        exc: Exception,
        samples: list[MotorSample],
    ) -> None:
        with self._lock:
            self._manual = None
            self._set_fault(
                FactoryControllerError(f"manual control failed: {exc}"),
                samples=samples,
            )

    def _on_playback_complete(self) -> None:
        # Successful normal completion has already verified and disabled;
        # interrupted protection paths retain their existing hold behavior.
        if self._damping_transition:
            return
        playback = self._playback
        if self.state_machine.state is StationState.FAULT or (playback is not None and playback.fault is not None):
            return
        if playback is not None and playback.snapshot()["completion"]["safe_disabled"]:
            return
        self._resume_position_hold_from_feedback()

    def _request_protective_fault(self, fault, samples):
        if (self._motor_recovery_active.is_set() or not self.backend._connected or not self.backend._enabled
                or not samples or any(s.error_id or (np.isfinite(s.temp_c) and s.temp_c >= self._diagnosis.thresholds.overtemperature_c) for s in samples)):
            return False
        if self._damping_transition:return True
        if self._protective_damping is not None and self._protective_damping.snapshot()['active']:return True
        if self.backend.commands_inhibited:return False
        with self._shutdown_intent_guard:
            if getattr(self, '_protective_fault_pending', False):return True
            self._protective_fault_pending = True
        origin_generation=self.backend.control_generation
        def transition():
            try:
                self.enter_protective_damping(fault.message, kd=1.0,
                                              expected_generation=origin_generation, trigger_fault=fault)
            except Exception as exc:
                if self.backend.control_generation != origin_generation:
                    logger.warning('discarded stale protective fault transition')
                    return
                logger.exception('software fault could not enter protective damping')
                self._fault_response = new_fault_response()
                request_fault_disable(self.backend,self._fault_response)
                self._fault = replace(fault, message=f'{fault.message}；保护阻尼不可用：{exc}',
                                      kind='ProtectiveDampingFailed')
            finally:
                with self._shutdown_intent_guard:
                    self._protective_fault_pending = False
        try:
            threading.Thread(target=transition,name='factory-protective-fault-transition',daemon=True).start()
        except Exception:
            with self._shutdown_intent_guard:
                self._protective_fault_pending = False
            logger.exception('could not start protective fault transition')
            return False
        return True

    def _on_playback_fault(self, fault: FaultStatus) -> None:
        self._position_hold_stop.set()
        with self._lock:
            # The asynchronous handoff may already have published the same
            # incident with its protection outcome attached.
            current = self._fault
            if (current is not None and current.timestamp_s == fault.timestamp_s
                    and current.kind in {"SoftwareFaultProtectiveStop", "ProtectiveDampingFailed"}):
                return
            self._fault = fault

    def _set_fault(
        self,
        exc: Exception,
        *,
        samples: list[MotorSample] | None = None,
    ) -> None:
        self._position_hold_stop.set()
        manual = self._manual
        self._manual = None
        if manual is not None:
            try:
                manual.stop()
            except Exception:
                pass
        actual_samples = samples or []
        diagnoses = self._diagnosis.diagnose(actual_samples)
        self._fault = FaultStatus(
            message=str(exc),
            kind=exc.__class__.__name__,
            timestamp_s=time.monotonic(),
            diagnoses=diagnoses,
        )
        playback = self._playback
        if playback is not None and playback.running:
            playback.signal_fault(self._fault)
        state = self.state_machine.state
        if state is not StationState.FAULT:
            self.state_machine.transition(StationState.FAULT, expected=state)
        if self._request_protective_fault(self._fault,actual_samples):
            self._fault_response = {"playback_stop":"requested" if playback and playback.running else "stopped",
                "disable_request":"not_requested","disable_feedback":"unknown", "safe_confirmed":False,
                "protective_damping":"transition_requested"}
        else:
            self._fault_response = new_fault_response()
            request_fault_disable(self.backend,self._fault_response)
            self._fault_response["playback_stop"] = "requested" if playback and playback.running else "stopped"
        if "error_id=" in str(exc):
            # Bind the protective action to this exception before another command or retry can replace it.
            exc.motor_fault_response = dict(self._fault_response)


__all__ = ["FactoryController", "FactoryControllerError"]
