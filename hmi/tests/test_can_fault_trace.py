"""CAN fault evidence with simulated drive samples and Linux virtual CAN."""
from dataclasses import replace
import json
import os
from pathlib import Path
import socket
import struct
import subprocess
import sys
import time

# Motion commands in these tests target the fake backend only.
import numpy as np
import pytest

from factory_hmi.core import can_fault_trace
from factory_hmi.core.controller import FactoryController
from factory_hmi.models import FaultStatus
from test_factory_hmi_core import fake_station, write_trajectory
from test_protective_damping import until


def test_playback_incident_keeps_original_diagnoses_and_trace(tmp_path, monkeypatch):
    config, backend = fake_station()
    config = replace(config, entries=tuple(replace(entry, interface="can-test0", interface_type="canfd", motor_id=node)
                                          for entry, node in zip(config.entries, (6, 7))))
    backend.entries = list(config.entries)

    def missing_interface(interface):
        raise OSError(f"{interface} unavailable for this simulated run")

    monkeypatch.setattr(can_fault_trace, "_open_socket", missing_interface)
    controller = FactoryController(config, backend, can_trace_root=tmp_path / "captures")
    controller.completion_output = tmp_path / "completion.json"
    controller.connect()
    try:
        controller.load_trajectory(write_trajectory(tmp_path, np.zeros((3, 2)), np.array([0., 1., 2.])))
        controller.arm()
        controller.start(test_id="test-6-and-7")
        playback = controller.playback
        until(lambda: playback.can_trace and playback.can_trace.status()["state"] == "listening")
        read_s = backend.read_samples

        def outdated():
            stamp = time.monotonic() - 2.004
            return [replace(s, timestamp_s=stamp, feedback_age_s=2.004, feedback_sequence=8) for s in read_s()]

        monkeypatch.setattr(backend, "read_samples", outdated)
        until(lambda: playback.fault is not None)
        monkeypatch.setattr(backend, "read_samples", read_s)
        until(lambda: controller.snapshot()["fault"]["kind"] == "SoftwareFaultProtectiveStop")
        result = controller.snapshot()
        fault = result["fault"]
        assert fault["timestamp_s"] == playback.fault.timestamp_s
        assert fault["diagnoses"][0]["bus"] == "can-test0"
        assert fault["diagnoses"][0]["affected_motor_ids"] == [6, 7]
        assert fault["can_trace_file"] == playback.fault.can_trace_file
        until(lambda: playback.can_trace.status()["state"] == "unavailable", timeout=4)
        header = json.loads(playback.can_trace.path.read_text().splitlines()[0])
        assert header["execution_id"] == "test-6-and-7"
        assert [s["feedback_sequence"] for s in header["trigger"]["samples"]] == [8, 8]
        assert header["interfaces"]["can-test0"]["error"]
    finally:
        controller.disconnect()


def test_idle_or_completed_run_leaves_no_trace(tmp_path, monkeypatch):
    def missing_interface(interface):
        raise OSError("unavailable")
    monkeypatch.setattr(can_fault_trace, "_open_socket", missing_interface)
    trace = can_fault_trace.CanFaultTrace(tmp_path, ("can-test0",), "normal")
    trace.start()
    trace.finish()
    trace._thread.join(1)
    assert trace.status()["state"] == "finished"
    assert trace.trigger(FaultStatus("late fault", timestamp_s=time.monotonic()), []) is None
    assert not list(tmp_path.glob("*.jsonl"))


def _exercise_virtual_can(root: Path):
    trace = can_fault_trace.CanFaultTrace(root, ("vcan0",), "vcan", pre_s=.12, post_s=.18,
                                         frames_per_interface=8)
    with socket.socket(socket.AF_CAN, socket.SOCK_RAW, socket.CAN_RAW) as tx:
        tx.setsockopt(socket.SOL_CAN_RAW, socket.CAN_RAW_FD_FRAMES, 1)
        tx.bind(("vcan0",))
        trace.start()
        try:
            time.sleep(.15)
            tx.send(struct.pack("=IB3x8s", 5, 1, b"\x99"))
            time.sleep(.18)  # outside the retained window
            for position in range(12):
                tx.send(struct.pack("=IB3x8s", 6, 1, bytes([position])))
            time.sleep(.016)
            trace.trigger(FaultStatus("simulated timeout", timestamp_s=time.monotonic()), [])
            fd = struct.pack("=IBB2x64s", 0x80008080, 12, 1, b"\x10" * 12)
            tx.send(fd)
        finally:
            trace.finish()
            trace._thread.join(3)
    assert trace.status()["state"] == "saved"
    assert trace.path.stat().st_mode & 0o777 == 0o600
    header, *rows = [json.loads(line) for line in trace.path.read_text().splitlines()]
    assert header["interfaces"]["vcan0"]["pre_window_truncated_by_capacity"]
    assert all(r["kernel_realtime_ns"] and r["direction"] == "local_echo" for r in rows)
    assert rows[0]["can_id_raw"] == "0x00000006"
    assert rows[-1]["can_id_raw"] == "0x80008080" and rows[-1]["data_hex"] == "10" * 12
    assert rows[-1]["format"] == "fd" and rows[-1]["fd_flags"] & 1
    assert rows[0]["read_monotonic_ns"] <= header["trigger"]["monotonic_ns"] <= rows[-1]["read_monotonic_ns"]


def test_virtual_can_records_kernel_timestamps_before_and_after_fault(tmp_path):
    create = "ip link add dev vcan0 type vcan && ip link set vcan0 up"
    # This command creates the only CAN interface in a fresh namespace.
    probe = subprocess.run(["unshare", "-Urn", "sh", "-c", create], capture_output=True)
    if probe.returncode:
        pytest.skip(probe.stderr.decode().strip())
    command = create + ' && exec "$1" "$2" "$3"'
    subprocess.run(["unshare", "-Urn", "sh", "-c", command, "sh", sys.executable,
                    __file__, str(tmp_path)], check=True, timeout=8,
                   env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)})


if __name__ == "__main__":
    _exercise_virtual_can(Path(sys.argv[1]))
