"""Test the actual RP C++ encoding and receive callback on an in-memory test bus."""

import os
import struct

import pytest


def test_rp_zero_round_trip_offline(monkeypatch):
    sdk_path = os.environ.get("RP1_OFFLINE_MOTOR_SDK")
    if not sdk_path:
        pytest.skip("requires separate motors_py_testing build")
    monkeypatch.syspath_prepend(sdk_path)
    import motors_py_testing as sdk

    bus = sdk._RpTestBus()
    axis = bus.motor(6, 1, offset=0.25)
    other = bus.motor(2, 0)
    bus.feed(0x416, struct.pack(">B2xHii3hx", 6, 0, 1500, 0, 0, 3000, 3000))
    before = axis.get_rp_feedback_observation()
    assert before[2] == pytest.approx(0.4)
    assert axis.set_motor_zero() is True
    assert bus.take_frames() == [(0x386, 1, bytes([1, 0, 0, 0, 0]))]
    assert axis.get_rp_feedback_observation() == before
    assert other.get_rp_feedback_observation() is None
    axis.refresh_motor_status()
    assert bus.take_frames() == [(0x506, 1, bytes([1]))]
    bus.feed(0x416, struct.pack(">B2xHii3hx", 6, 0, 0, 0, 0, 3000, 3000))
    after = axis.get_rp_feedback_observation()
    assert after[0] > before[0] and after[1] > before[1]
    assert after[2] == pytest.approx(0.25)
    bus.accept_writes = False
    with pytest.raises(RuntimeError, match="checked write failed"):
        axis.set_motor_zero()
    assert bus.take_frames() == []
