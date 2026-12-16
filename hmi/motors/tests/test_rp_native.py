"""Offline RP tests. Set RP1_OFFLINE_MOTOR_SDK to a RP1_BUILD_SDK_TESTS build."""
import gc
import math
import os
import struct
import time

import pytest


@pytest.fixture
def sdk(monkeypatch):
    path = os.environ.get("RP1_OFFLINE_MOTOR_SDK")
    if not path:
        pytest.skip("requires separate motors_py_testing build")
    monkeypatch.syspath_prepend(path)
    import motors_py_testing

    return motors_py_testing


def feedback(*, error=0, report=6):
    # Current report (big endian), 1 pad byte to DLC=11.
    return struct.pack(">B2xHii3hx", report, error, -12500, 34500, -327, 6025, 3740)


def test_accept_only_addressed_complete_type6_feedback(sdk):
    bus = sdk._RpTestBus()
    motor = bus.motor(7, 2, offset=0.25)
    assert motor.get_rp_feedback_observation() is None
    assert math.isnan(motor.get_motor_pos())
    assert math.isnan(motor.get_motor_current())
    assert math.isnan(motor.get_motor_mos_temperature())
    motor.refresh_motor_status()
    assert bus.take_frames() == [(0x507, 1, b"\x01")]
    assert motor.get_response_count() == 1
    assert motor.get_feedback_count() == 0
    for address in (0x416, 0x80000417, 0x40000417, 0x20000417):
        bus.feed(address, feedback())
    for size in (0, 1, 8, 16, 18, 19, 21):
        bus.feed(0x417, feedback().ljust(size, b"\0")[:size])
    bus.feed(0x417, feedback(report=1))
    assert motor.get_rp_feedback_observation() is None
    assert motor.get_response_count() == 1
    start = time.monotonic()
    bus.feed(0x417, feedback(error=0x100))
    seq, timestamp, *values = motor.get_rp_feedback_observation()
    assert seq == motor.get_feedback_count() == 1
    assert start <= timestamp <= time.monotonic()
    assert values == pytest.approx([-1.0, 3.45, -3.27, 60.25, 37.4, 0x100])
    assert motor.get_response_count() == 0
    assert motor.get_motor_current() == pytest.approx(-3.27)
    assert motor.get_motor_mos_temperature() == pytest.approx(37.4)
    assert motor.get_motor_drive_enabled() is None
    assert math.isnan(motor.get_motor_dc_bus_voltage())
    assert math.isnan(motor.get_motor_iq_current())
    assert motor.get_error_id() == 0x100
    assert motor.init_motor() != 0
    bus.feed(0x417, feedback(report=2))
    assert motor.get_rp_feedback_observation() == (seq, timestamp, *values)
    bus.feed(0x417, feedback())
    assert motor.get_feedback_count() == 2
    assert motor.get_error_id() == 0


def test_reject_bad_identity_and_preserve_first_registration(sdk):
    bus = sdk._RpTestBus()
    for address, model in [(0, 0), (8, 0), (1, -1), (1, 3)]:
        with pytest.raises(ValueError):
            bus.motor(address, model)
    with pytest.raises(ValueError):
        bus.motor(1, 0, offset=float("nan"))
    with pytest.raises(RuntimeError):
        bus.motor(1, 0, type="can")
    first = bus.motor(1, 0)
    with pytest.raises(ValueError):
        bus.motor(1, 2)
    bus.feed(0x411, feedback())
    assert first.get_feedback_count() == 1
    assert bus.take_frames() == []
    del first
    gc.collect()
    second = bus.motor(1, 1)
    bus.feed(0x411, feedback())
    assert second.get_feedback_count() == 1


def test_batch_size_finite_fields_and_write_failures(sdk):
    assert sdk.RP_BATCH_SLOTS == 7
    bus = sdk._RpTestBus()
    motor = bus.motor(3, 0)
    args = [[0.0] * 7 for _ in range(5)]
    with pytest.raises(RuntimeError):
        motor.motor_mit_cmd(0., 0., 0., 0., 0.)
    with pytest.raises(RuntimeError):
        motor.motors_mit_cmd(*args)
    assert bus.take_frames() == []
    assert motor.init_motor() == 0
    assert bus.take_frames() == [
        (0x3C3, 1, b"\x00"), (0x3E3, 1, b"\x20"),
        (0x3C3, 1, b"\x01"), (0x503, 1, b"\x01"),
    ]
    motor.set_motor_control_mode(sdk.MIT)
    for i in range(5):
        for bad in ([0.] * 6, [0.] * 8, [float("nan")] * 7, [float("inf")] * 7):
            with pytest.raises(ValueError):
                motor.motors_mit_cmd(*args[:i], bad, *args[i+1:])
    assert bus.take_frames() == []
    bus.accept_writes = False
    with pytest.raises(RuntimeError, match="checked write failed"):
        motor.motors_mit_cmd(*args)
    with pytest.raises(RuntimeError, match="checked write failed"):
        motor.refresh_motor_status()
    with pytest.raises(RuntimeError, match="checked write failed"):
        motor.deinit_motor()
    assert bus.take_frames() == []
    assert motor.get_feedback_count() == 0


def test_single_batch_seven_slots_and_model_ranges(sdk):
    bus, other = sdk._RpTestBus(), sdk._RpTestBus()
    motors = [bus.motor(7, 2), bus.motor(1, 0, offset=0.25), bus.motor(4, 1)]
    isolated = other.motor(7, 0, interface="rp-second")
    for motor in motors:
        motor.set_motor_control_mode(sdk.MIT)
    bus.take_frames()
    p, v, kp, kd, torque = [[0.0] * 7 for _ in range(5)]
    p[0] = 0.25
    torque[0], torque[3], torque[6] = 34.0, -42.0, 70.0
    kp[6], kd[6] = 500.0, 100.0
    v[0], v[3], v[6] = -20.94395, 16.23156, 13.6135679
    motors[0].motors_mit_cmd(p, v, kp, kd, torque)
    [(address, flags, payload)] = bus.take_frames()
    assert (address, flags, len(payload)) == (0x400, 1, 64)
    slots = struct.unpack(">8Q", payload)
    assert slots[0] == 0x8000000FFF000000
    assert slots[3] == 0x8000FFF000000000
    assert slots[6] == 0x8000FFFBFFFFFFFF
    assert all(slots[i] == 0x8000800800000000 for i in (1, 2, 4, 5))
    assert slots[7] == 0
    assert other.take_frames() == []
    assert isolated.get_response_count() == 0
    motors[1].deinit_motor()
    assert bus.take_frames() == [(0x3C1, 1, b"\x00")]
    with pytest.raises(RuntimeError):
        motors[0].motors_mit_cmd(p, v, kp, kd, torque)
    assert bus.take_frames() == []
