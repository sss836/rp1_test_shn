"""No CAN socket. Exercise the public backend with instrumented native handles."""
from dataclasses import replace

import pytest

from factory_hmi.core.backend import MotorSafetyError, MotorsPyBackend
from factory_hmi.core.chain_config import build_chain_config
from scripts.rp1_limb_common import command_mit


class Drive:
    def __init__(self, events, address):
        self.events = events
        self.address = address
        self.mode = 1
        self.bus = "can3"
        self.receipt = None
        self.stop = None

    def get_motor_id(self):
        return self.address

    def get_can_name(self):
        return self.bus

    def get_motor_control_mode(self):
        return self.mode

    def motor_mit_cmd(self, *args):
        self.events.append((self.address, *args))
        if self.stop:
            self.stop()
        if isinstance(self.receipt, Exception):
            raise self.receipt
        return self.receipt

    def motors_mit_cmd(self, *_args):
        pytest.fail("chain LRO must never broadcast, including on failure")


BUS = {"index": 0, "mode": "canfd", "interface": "can3", "bitrate": 1000000, "dbitrate": 5000000}


def make_backend(with_config=False):
    cfg = build_chain_config(BUS, "LRO", [
        {"motor_id": i, "motor_model": 1, "sign": 1, "kp": i, "kd": 0.5, "zero_offset": 0.25}
        for i in (1, 3, 7)
    ])
    backend = MotorsPyBackend(cfg.entries, station_config=cfg if with_config else None)
    events = []
    backend._motors = [Drive(events, e.motor_id) for e in cfg.entries]
    backend._connected = backend._enabled = True  # No real initialization, only in-memory drivers.
    return backend, events


@pytest.mark.parametrize("with_config", [False, True])
def test_motion_and_damping_only_write_selected_addresses(with_config):
    backend, events = make_backend(with_config)
    backend.command_mit([0.2, 0.3, -0.1], torque=[1, -2, 3], kp_scale=2, kd_scale=3)
    assert events == [(1, 0.2, 0, 2, 1.5, 1), (3, 0.3, 0, 6, 1.5, -2), (7, -0.1, 0, 14, 1.5, 3)]
    events.clear()
    owner = backend.begin_protective_damping()
    backend.command_protective_damping(owner, kd=0.7)
    assert events == [(i, 0, 0, 0, 0.7, 0) for i in (1, 3, 7)]


@pytest.mark.parametrize("key,value", [("address", 6), ("mode", 0), ("bus", "can1"), ("motor_mit_cmd", None)])
def test_all_handles_checked_before_enable_or_first_write(key, value):
    backend, events = make_backend()
    setattr(backend.motors[-1], key, value)
    with pytest.raises(RuntimeError, match="定址 MIT"):
        backend._prepare_enable()
    with pytest.raises(RuntimeError, match="定址 MIT"):
        backend.command_mit([0, 0, 0])
    with pytest.raises(RuntimeError, match="定址 MIT"):
        backend.command_protective_damping(backend.begin_protective_damping())
    assert events == []


@pytest.mark.parametrize("damping", [False, True])
@pytest.mark.parametrize("failure", ["receipt", "error", "stop"])
def test_failure_or_stop_does_not_write_later_axes_or_retry_batch(damping, failure):
    backend, events = make_backend()
    mid = backend.motors[1]
    if failure == "stop":
        mid.stop = backend.cancel_protective_damping if damping else backend._command_inhibit.set
    elif failure == "error":
        mid.receipt = OSError("no write")
    else:
        mid.receipt = False
    with pytest.raises((RuntimeError, OSError)):
        if damping:
            backend.command_protective_damping(backend.begin_protective_damping())
        else:
            backend.command_mit([0, 0, 0])
    assert [e[0] for e in events] == [1, 3]
    assert backend.last_mit_success_s is None


@pytest.mark.parametrize("kind", ["RP", "LRO"])
def test_scan_entries_cannot_be_used_to_dispatch_mit_even_directly(kind):
    cfg = build_chain_config(BUS, kind, [], scan_only=True)
    events = []
    with pytest.raises(ValueError, match="只读"):
        command_mit([Drive(events, i) for i in range(1, 8)], list(cfg.entries), [0.] * 7)
    with pytest.raises(MotorSafetyError):
        MotorsPyBackend([replace(cfg.entries[0], scan_only=False), cfg.entries[1]])
    assert not events
