"""Bounded read-only inspection of an isolated seven-slot CAN-FD motor chain."""
from __future__ import annotations

import math
import struct
import time

from .backend import BackendInUseError, FakeMotorBackend, MotorsPyBackend, MotorSafetyError
from .lro_fixed_profiles import fixed_profile
from .lro_query import valid_query_header
from .motor_versions import decode_version

_IDS = range(1, 8)
_BUDGET_S = .10
_LRO_QUERY_S = .025


def _row(address, detail="本轮未收到应答"):
    return {"motor_id": address, "online": False, "pos_deg": None, "speed_deg_s": None,
            "temperature_c": None, "error_id": None, "drive_enabled": None, "detail": detail}


def _lro_scalar(payload, code):
    # 6 payload bytes, sometimes padded to DLC 8. These are explicit physical
    # units and do not depend on an assumed motor model or an MIT range.
    if len(payload) not in (6, 8) or payload[1] != code or not valid_query_header(payload[0]):
        raise ValueError("电机查询响应无效")
    value = struct.unpack_from(">f", payload, 2)[0]
    if not math.isfinite(value) or 0 < abs(value) < 2.0 ** -126:
        raise ValueError("数值无效")
    return value


class ChainProbe:
    """First read acquires the backend. controller.disconnect() releases it.

    No private bus, background task or stored observations. Never use the
    general backend refresh here: LRO refresh transmits a zero MIT command.
    """

    def __init__(self, backend, simulated_ids=None):
        self.backend = backend
        entries = backend.entries
        if not isinstance(backend, (FakeMotorBackend, MotorsPyBackend)):
            raise TypeError("只读扫描要求受支持的设备或模拟后端")
        self._indexes = {e.motor_id: i for i, e in enumerate(entries)}
        if (len(self._indexes) != len(entries) or len({e.interface for e in entries}) != 1
                or len({e.motor_type for e in entries}) != 1
                or any(type(e.motor_id) is not int or e.motor_id not in _IDS
                       or e.motor_type not in ("RP", "LRO") or e.interface_type != "canfd"
                       or e.backend != "socketcan" for e in entries)):
            raise ValueError("只读扫描仅允许同一 CAN-FD 总线、同一 LRO 或 RP 协议、ID 1～7 且不重复")
        self.simulated_ids = set(self._indexes if simulated_ids is None else simulated_ids)
        self._token = object()
        self._started = False

    def read(self) -> list[dict]:
        backend = self.backend
        if not backend._lock.acquire(timeout=.025):
            raise BackendInUseError("只读扫描总线忙")
        try:
            if backend.motors_enabled:
                raise MotorSafetyError("使能状态禁止只读扫描")
            if not self._started:
                backend.open_chain_probe(self._token)
                self._started = True
            elif not backend.connected or backend._chain_probe_owner is not self._token:
                return [_row(address, "已断开") for address in _IDS]
            elif isinstance(backend, MotorsPyBackend):
                backend._ensure_probe_handles()
            rows = {address: _row(address) for address in _IDS}
            if isinstance(backend, FakeMotorBackend):
                self._simulated(rows)
            elif backend.entries[0].motor_type == "RP":
                self._rp(rows)
            else:
                self._lro(rows)
            return list(rows.values())
        finally:
            backend._lock.release()

    def _simulated(self, rows):
        backend = self.backend
        backend._refresh_feedback_impl()  # FakeMotorBackend only updates simulated timestamps.
        for sample in backend._read_samples_impl():
            if sample.motor_id not in self.simulated_ids or backend.stale[sample.index]:
                continue
            rows[sample.motor_id].update(online=True, pos_deg=math.degrees(sample.pos_rad),
                                         speed_deg_s=math.degrees(sample.spd_rad_s),
                                         temperature_c=sample.temp_c, error_id=sample.error_id,
                                         detail="模拟反馈")

    def _rp(self, rows):
        deadline = time.monotonic() + _BUDGET_S
        pending = {}
        for address, i in self._indexes.items():
            if time.monotonic() >= deadline:
                break
            try:
                motor = self.backend.motors[i]
                baseline = motor.get_feedback_count()
                sent = time.monotonic()
                motor.refresh_motor_status()  # RP 0x500 + ID, payload 01, read-only.
                pending[address] = (baseline, sent)
            except Exception:
                rows[address]["detail"] = "只读请求失败"
        while pending and time.monotonic() < deadline:
            for address, (baseline, sent) in tuple(pending.items()):
                try:
                    sample = self.backend._read_rp_sample(self._indexes[address])
                    if (sample.feedback_sequence is None or sample.feedback_sequence <= baseline
                            or sample.timestamp_s < sent or sample.feedback_issue(_BUDGET_S)):
                        continue
                    rows[address].update(online=True, pos_deg=math.degrees(sample.pos_rad),
                                         speed_deg_s=math.degrees(sample.spd_rad_s),
                                         temperature_c=sample.temp_c, error_id=sample.error_id,
                                         detail="RP 实时反馈，未提供使能位")
                except Exception:
                    rows[address]["detail"] = "反馈无效"
                del pending[address]
            if pending:
                time.sleep(.001)

    def _lro_query(self, code, deadline, rows):
        # The SDK has one query slot per node. Send one code to all nodes,
        # share a single timeout, then start the next code. The native method
        # clears this code's cached response before each read-only transmission.
        pending = {}
        until = min(deadline, time.monotonic() + _LRO_QUERY_S)
        for address, i in self._indexes.items():
            if time.monotonic() >= until:
                break
            try:
                motor = self.backend.motors[i]
                if motor.request_lro_probe(code):
                    pending[address] = motor
                else:
                    rows[address]["detail"] = "只读请求未入队"
            except Exception:
                rows[address]["detail"] = "只读请求失败"
        responses = {}
        while pending and time.monotonic() < until:
            for address, motor in tuple(pending.items()):
                try:
                    payload = bytes(motor.version_payload(code))
                    if not payload:
                        continue
                    if code == 0x1E:
                        if len(payload) < 2 or payload[1] != code:
                            raise ValueError("版本回复命令不符")
                        responses[address] = decode_version(payload)
                        responses[address].update(status="known", raw_responses={"0x1e": payload.hex()})
                    else:
                        responses[address] = _lro_scalar(payload, code)
                except Exception:
                    rows[address]["detail"] = "查询回复无效"
                del pending[address]
            if pending:
                time.sleep(.001)
        return responses

    def _lro(self, rows):
        started = time.monotonic()
        deadline = started + _BUDGET_S
        versions = self._lro_query(0x1E, deadline, rows)
        positions = self._lro_query(0x01, deadline, rows)
        speeds = self._lro_query(0x02, deadline, rows)
        for address, i in self._indexes.items():
            version = versions.get(address, {})
            profile = fixed_profile(version)
            row = rows[address]
            if address in positions:
                row["pos_deg"] = positions[address]
            if address in speeds:
                row["speed_deg_s"] = speeds[address] * 6.  # rpm → deg/s
            if version or address in positions or address in speeds:
                fields = ["位置" if address in positions else "", "速度" if address in speeds else "",
                          version.get("software", "")]
                row.update(online=True, detail="LRO " + " / ".join(filter(None, fields)))
            # No stand-alone temperature/fault query is specified. Only decode
            # an unsolicited type-1 header from this round for a known version.
            if not profile:
                continue
            try:
                motor = self.backend.motors[i]
                frame = motor.get_lro_feedback_observation()
                if not frame:
                    continue
                seq, stamp, header = frame
                if (not seq or not started <= stamp <= min(time.monotonic(), deadline)
                        or header & 0xE0 != 0x20):
                    continue
                temp = motor.get_motor_temperature()
                if motor.get_lro_feedback_observation() != frame:
                    continue
                row.update(temperature_c=temp if math.isfinite(temp) else None,
                           error_id=header & (7 if profile == "v1.03" else 31),
                           drive_enabled=bool(header & 16) if profile == "v1.03" else None)
            except Exception:
                continue
