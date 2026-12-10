"""Passively retain a bounded SocketCAN window around a playback fault."""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import json
import logging
import os
from pathlib import Path
import selectors
import socket
import struct
import threading
import time
from typing import TYPE_CHECKING
from uuid import uuid4

if TYPE_CHECKING:
    from factory_hmi.models import FaultStatus, MotorSample

logger = logging.getLogger(__name__)

_SECOND = 1_000_000_000
# Linux UAPI constants. Use the time64 cmsg even on systems with 32-bit time_t.
_TIMESTAMP_NS = getattr(socket, "SO_TIMESTAMPNS_NEW", 64)
_RXQ_OVFL = getattr(socket, "SO_RXQ_OVFL", 40)
_CAN_ERR_FLAG = 0x20000000
_CAN_HEADER = struct.Struct("=IBBBB")
_TIMESPEC = struct.Struct("=qq")
_UINT = struct.Struct("=I")
_ANCILLARY_SIZE = socket.CMSG_SPACE(_TIMESPEC.size) + socket.CMSG_SPACE(_UINT.size)


@dataclass(frozen=True, slots=True)
class CanFrame:
    read_monotonic_ns: int
    kernel_realtime_ns: int | None
    direction: str
    raw: bytes

    def row(self, interface: str) -> dict:
        can_id, size, flags, _, dlc = _CAN_HEADER.unpack_from(self.raw)
        fd = len(self.raw) == 72
        return {
            "interface": interface,
            "kernel_realtime_ns": self.kernel_realtime_ns,
            "read_monotonic_ns": self.read_monotonic_ns,
            "direction": self.direction,
            "can_id_raw": f"0x{can_id:08X}",
            "format": "fd" if fd else "classic",
            "length": size,
            "fd_flags": flags if fd else None,
            "classic_len8_dlc": dlc if not fd and size == 8 and 9 <= dlc <= 15 else None,
            "data_hex": self.raw[8:8 + size].hex(),
        }


def _open_socket(interface: str) -> socket.socket:
    sock = socket.socket(socket.AF_CAN, socket.SOCK_RAW, socket.CAN_RAW)
    try:
        sock.setsockopt(socket.SOL_CAN_RAW, socket.CAN_RAW_FD_FRAMES, 1)
        sock.setsockopt(socket.SOL_CAN_RAW, getattr(socket, "CAN_RAW_ERR_FILTER", 2),
                        _UINT.pack(0x1FFFFFFF))
        sock.setsockopt(socket.SOL_SOCKET, _TIMESTAMP_NS, 1)
        sock.setsockopt(socket.SOL_SOCKET, _RXQ_OVFL, 1)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1024 * 1024)
        sock.bind((interface,))
        sock.setblocking(False)
        return sock
    except Exception:
        sock.close()
        raise


class CanFaultTrace:
    """One passive reader per run. The control thread only marks the incident."""

    def __init__(self, root: Path, interfaces: tuple[str, ...], execution_id: str | None, *,
                 pre_s: float = 5.0, post_s: float = 2.0, frames_per_interface: int = 16384):
        self.path = root / f"{uuid4().hex}.jsonl"
        self.interfaces = interfaces
        self.execution_id = execution_id
        self.pre_ns = int(pre_s * _SECOND)
        self.post_ns = int(post_s * _SECOND)
        self.capacity = frames_per_interface
        self._stop = threading.Event()
        self._guard = threading.Lock()
        self._trigger: dict | None = None
        self._thread: threading.Thread | None = None
        self._status = "waiting"

    def start(self) -> None:
        # Non-daemon so a normal process exit can finish an already-triggered
        # window. Every receive is nonblocking, and closing requests a stop.
        self._thread = threading.Thread(target=self._run, name="can-fault-trace", daemon=False)
        try:
            self._thread.start()
        except RuntimeError:
            self._status = "failed"
            logger.exception("could not start passive CAN capture")

    def trigger(self, fault: FaultStatus, samples: list[MotorSample]) -> str | None:
        with self._guard:
            if self._trigger is None and (self._stop.is_set() or self._status == "failed"):
                return None
            if self._trigger is None:
                self._trigger = {
                    "fault": fault.to_dict(),
                    "monotonic_ns": int(fault.timestamp_s * _SECOND),
                    "realtime_ns": time.time_ns(),
                    "marked_monotonic_ns": time.monotonic_ns(),
                    "samples": [sample.to_dict() for sample in samples],
                }
        return self.path.name

    def finish(self) -> None:
        with self._guard:
            if self._trigger is None:
                self._stop.set()

    def status(self) -> dict:
        return {"file": self.path.name if self._trigger is not None else None,
                "state": self._status, "interfaces": self.interfaces}

    def _run(self) -> None:
        buffers = {name: deque(maxlen=self.capacity) for name in self.interfaces}
        coverage = {name: {"opened_monotonic_ns": None, "ended_monotonic_ns": None,
                           "socket_drops_reported": 0, "last_capacity_eviction_monotonic_ns": None,
                           "unusable_records": 0, "error": None} for name in self.interfaces}
        self._status = "listening"
        selector = selectors.DefaultSelector()
        try:
            for name in self.interfaces:
                sock = None
                try:
                    sock = _open_socket(name)
                    selector.register(sock, selectors.EVENT_READ, name)
                    coverage[name]["opened_monotonic_ns"] = time.monotonic_ns()
                except OSError as exc:
                    if sock is not None:
                        sock.close()
                    coverage[name]["error"] = str(exc)
            while not self._stop.is_set():
                trigger = self._trigger
                if trigger is not None:
                    remaining = trigger["monotonic_ns"] + self.post_ns - time.monotonic_ns()
                    if remaining <= 0:
                        break
                else:
                    remaining = self.post_ns
                for key, _ in selector.select(min(.05, remaining / _SECOND)):
                    info = coverage[key.data]
                    try:
                        self._receive(key.fileobj, buffers[key.data], info)
                    except OSError as exc:
                        info["error"] = str(exc)
                        info["ended_monotonic_ns"] = time.monotonic_ns()
                        selector.unregister(key.fileobj)
                        key.fileobj.close()
        except Exception:
            self._status = "failed"
            logger.exception("passive CAN capture failed")
        finally:
            end = time.monotonic_ns()
            for key in tuple(selector.get_map().values()):
                coverage[key.data]["ended_monotonic_ns"] = end
                key.fileobj.close()
            selector.close()
        if self._trigger is not None:
            try:
                self._status = "saving"
                self._write(buffers, coverage, self._trigger, end)
                self._status = ("saved" if any(info["opened_monotonic_ns"] is not None
                                              for info in coverage.values()) else "unavailable")
            except Exception:
                self._status = "failed"
                logger.exception("could not save CAN fault trace %s", self.path)
        elif self._status != "failed":
            self._status = "finished"

    @staticmethod
    def _receive(sock: socket.socket, frames: deque, info: dict) -> None:
        # Bound one batch so another interface and the fault deadline are serviced.
        for _ in range(128):
            try:
                raw, ancillary, flags, _ = sock.recvmsg(72, _ANCILLARY_SIZE)
            except BlockingIOError:
                return
            read_at = time.monotonic_ns()
            kernel_stamp = None
            for level, kind, content in ancillary:
                if level != socket.SOL_SOCKET:
                    continue
                if kind == _TIMESTAMP_NS and len(content) >= _TIMESPEC.size:
                    sec, ns = _TIMESPEC.unpack_from(content)
                    kernel_stamp = sec * _SECOND + ns
                elif kind == _RXQ_OVFL and len(content) >= _UINT.size:
                    info["socket_drops_reported"] = _UINT.unpack_from(content)[0]
            if flags & (socket.MSG_TRUNC | socket.MSG_CTRUNC) or len(raw) not in (16, 72):
                info["unusable_records"] += 1
                continue
            if raw[4] > len(raw) - 8:
                info["unusable_records"] += 1
                continue
            if _UINT.unpack_from(raw)[0] & _CAN_ERR_FLAG:
                direction = "error"
            elif flags & socket.MSG_DONTROUTE:
                direction = "local_echo"
            else:
                direction = "rx"
            if len(frames) == frames.maxlen:
                info["last_capacity_eviction_monotonic_ns"] = frames[0].read_monotonic_ns
            frames.append(CanFrame(read_at, kernel_stamp, direction, raw))

    def _write(self, buffers: dict, coverage: dict, trigger: dict, end: int) -> None:
        start = trigger["monotonic_ns"] - self.pre_ns
        stop = trigger["monotonic_ns"] + self.post_ns
        for name, info in coverage.items():
            evicted = info["last_capacity_eviction_monotonic_ns"]
            info["pre_window_truncated_by_capacity"] = evicted is not None and evicted >= start
            info["recorded_frames"] = sum(start <= frame.read_monotonic_ns <= stop for frame in buffers[name])
        header = {
            "schema": "rp1-can-fault-trace-v1",
            "execution_id": self.execution_id,
            "trigger": trigger,
            "window_start_monotonic_ns": start,
            "window_end_monotonic_ns": stop,
            "reader_ended_monotonic_ns": end,
            "interfaces": coverage,
        }
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        partial = self.path.with_suffix(".part")
        try:
            with open(partial, "x", encoding="utf-8", opener=_private_open) as stream:
                stream.write(json.dumps(header, ensure_ascii=False, allow_nan=False) + "\n")
                for name, frames in buffers.items():
                    for frame in frames:
                        if start <= frame.read_monotonic_ns <= stop:
                            stream.write(json.dumps(frame.row(name), separators=(",", ":")) + "\n")
            partial.replace(self.path)
        except BaseException:
            partial.unlink(missing_ok=True)
            raise


def _private_open(path, flags):
    return os.open(path, flags, 0o600)
