"""RP station tests. No real transport is constructed, even in the optional native test."""
from dataclasses import replace
import math
import os
import struct
import sys
import time
from types import SimpleNamespace

import pytest

from factory_hmi.core.backend import (
    BackendInUseError, FakeMotorBackend, MotorBackendError, MotorDisableError, MotorSafetyError, MotorsPyBackend,
)
from scripts.log_motor_telemetry import read_motor_samples
from scripts.rp1_limb_common import MotorEntry, command_mit, limb_motor_entries, rp_model_index


def rp(index=0, address=1, bus="offline-a", model=0, **kwargs):
    return replace(MotorEntry(index, address, "canfd", bus, "RP", model, 0, .25,
                              10. + index, .8, 1., f"joint_{index}"), **kwargs)


def station():
    # Imaginary channel assignment testing parser order, not a robot configuration.
    return dict(motor_interface=["mock-a", "mock-b", "mock-a", "mock-b"],
                motor_interface_type="canfd", motor_num=[1] * 4, motor_type="rp",
                motor_id=[7, 7, 1, 4], motor_model=["RP_10062", "rp_6562", "1", 2],
                motor_zero_offset=[.25, .5, -.05, .02], motor_sign=[1, -1, 1, 1],
                kp=[10, 20, 30, 40], kd=[1, 2, 3, 4])


class SimDrive:
    def __init__(self, **params):
        self.params = params
        self.frames = []
        self.sequence = self.refreshes = self.inits = self.disables = self.fallbacks = 0
        self.reply = None
        self.refresh_hook = lambda drive: drive.emit()
        self.init_hook = lambda drive: 0
        self.send_failure = False
        self.fallback_failure = False

    def emit(self, error=0, *, age=0., current=-2.75):
        self.sequence += 1
        self.reply = (self.sequence, time.monotonic() - age, .1, -.2, current, 30., 31., error)

    def get_feedback_count(self):
        return self.sequence

    def refresh_motor_status(self):
        self.refreshes += 1
        self.refresh_hook(self)

    def get_rp_feedback_observation(self):
        return self.reply

    def init_motor(self):
        self.inits += 1
        return self.init_hook(self)

    def set_motor_control_mode(self, mode):
        assert mode == "MIT"

    def motors_mit_cmd(self, *arrays):
        self.frames.append(arrays)

    def deinit_motor(self):
        self.disables += 1
        if self.send_failure:
            raise RuntimeError("simulated deinit write failure")

    def unlock_motor(self):
        self.fallbacks += 1
        if self.fallback_failure:
            raise RuntimeError("simulated unlock write failure")

    def set_motor_zero(self):
        pytest.fail("RP zero must not be sent")


@pytest.fixture
def open_station(monkeypatch):
    class Factory(SimDrive):
        create_motor = staticmethod(SimDrive)

    sdk = SimpleNamespace(RP_BATCH_SLOTS=7, MotorDriver=Factory, MotorControlMode=SimpleNamespace(MIT="MIT"))
    monkeypatch.setitem(sys.modules, "motors_py", sdk)
    backends = []

    def start(entries=None):
        backend = MotorsPyBackend(entries or [rp()])
        backend.open_transport()
        backends.append(backend)
        return backend

    yield start

    for backend in backends:
        for drive in backend.motors:
            drive.fallback_failure = drive.send_failure = False
        backend.close_transport()


def test_sparse_reordered_groups_use_hardware_slot_once_per_bus(open_station):
    entries = limb_motor_entries(station(), "waist_hip")
    assert [entry.motor_model for entry in entries] == [2, 0, 1, 2]
    backend = open_station(entries)
    a7, b7, a1, b4 = backend.motors
    assert [m.params["motor_zero_offset"] for m in backend.motors] == [.25, .5, -.05, .02]
    assert all(m.params["backend"] == "socketcan" for m in backend.motors)
    backend.enable_motors()
    backend.command_mit([.1, .2, .3, .4], torque=[70, -34, -42, 140])
    assert len(a7.frames) == len(b7.frames) == 1 and not a1.frames and not b4.frames
    assert a7.frames[0][0] == [.3, 0, 0, 0, 0, 0, .1]
    assert b7.frames[0][0] == [0, 0, 0, .4, 0, 0, .2]
    assert a7.frames[0][4] == [-42, 0, 0, 0, 0, 0, 70]
    assert b7.frames[0][4] == [0, 0, 0, 140, 0, 0, -34]
    for drive in [a7, b7]:
        assert len(drive.frames[0]) == 5 and all(len(array) == 7 for array in drive.frames[0])
    for index, sample in enumerate(backend.read_samples()):
        assert sample.motor_id == entries[index].motor_id and sample.feedback_sequence == 2
        assert sample.cmd_pos_rad == pytest.approx(.1 * (index + 1))
        assert sample.motor_current_a == -2.75 and sample.mos_temperature_c == 31.
        assert math.isnan(sample.torque_nm) and math.isnan(sample.bus_voltage_v)
        assert sample.drive_enabled is None


@pytest.mark.parametrize("changes", [
    {"motor_id": 0}, {"motor_id": 8}, {"motor_id": True}, {"motor_id": 1.5},
    {"motor_model": -1}, {"motor_model": 3}, {"motor_model": True},
    {"master_id_offset": 1}, {"master_id_offset": False}, {"zero_offset": math.inf},
    {"zero_offset": 1e50}, {"kp": 501}, {"kd": 101}, {"sign": 0},
    {"interface_type": "can"}, {"backend": "zlg"}, {"interface": ""}, {"interface": "mock\0abc"},
])
def test_bad_motor_identity_rejected_before_transport(changes):
    with pytest.raises(ValueError):
        rp(**changes)


@pytest.mark.parametrize("model", ["LRO_6562", "", -1, 3, True, 1.5])
def test_model_index_is_never_silently_coerced(model):
    with pytest.raises(ValueError):
        rp_model_index(model)


@pytest.mark.parametrize("changes", [
    {"motor_id": [7, 7, 7, 4]}, {"motor_id": [7., 7, 1, 4]}, {"master_id_offset": 1},
    {"motor_model": ["RP_6562", 3, 0, 0]}, {"motor_type": ["RP", "RP", "LRO", "RP"]},
    {"motor_num": [2, 0, 1, 1]}, {"motor_num": [1, 1, True, 1]},
])
def test_invalid_station_and_mixed_bus_rejected(changes):
    with pytest.raises(ValueError):
        limb_motor_entries({**station(), **changes}, "waist_hip")


def test_same_interface_cannot_use_a_second_bus_alias(open_station):
    open_station()
    with pytest.raises(BackendInUseError):
        open_station([rp(interface_type="ethercanfd")])
    with pytest.raises(ValueError):
        FakeMotorBackend([rp(), rp(1, 2, interface_type="ethercanfd")])


@pytest.mark.parametrize("kwargs", [dict(torque=[1., 34.01]), dict(velocity=[1., 21.]), dict(kp_scale=60),
                                     dict(kd_scale=130), dict(torque=[1., math.nan])])
def test_last_axis_out_of_range_prevents_first_write(kwargs):
    motors = [SimDrive(), SimDrive()]
    with pytest.raises(ValueError):
        command_mit(motors, [rp(), rp(1, 1, "offline-b")], [0., 1.], **kwargs)
    assert not any(m.frames for m in motors)


def test_offset_checked_before_send_without_double_subtraction():
    drive = SimDrive()
    entry = rp(zero_offset=-.5)
    with pytest.raises(ValueError):
        command_mit([drive], [entry], [6.])
    assert not drive.frames
    command_mit([drive], [entry], [-6.5])
    assert drive.frames[0][0][0] == -6.5
    drive.motors_mit_cmd = lambda *args: False
    with pytest.raises(RuntimeError, match="写入失败"):
        command_mit([drive], [entry], [0.])


def test_cached_or_stale_feedback_cannot_enable(open_station):
    backend = open_station()
    motor = backend.motors[0]
    assert backend.read_samples()[0].to_dict()["error_id"] is None
    motor.emit()
    motor.refresh_hook = lambda _: None
    with pytest.raises(MotorSafetyError, match="使能前"):
        backend.enable_motors()
    motor.refresh_hook = lambda d: d.emit(age=.5)
    with pytest.raises(MotorSafetyError, match="使能前"):
        backend.enable_motors()
    motor.refresh_hook = lambda d: d.emit(0x100)
    with pytest.raises(MotorSafetyError, match="256"):
        backend.enable_motors()
    assert motor.inits == 0 and not backend.motors_enabled


@pytest.mark.parametrize("mode", ["post_timeout", "post_error", "init_error", "stop", "invalid_current"])
def test_failed_enable_rolls_back_all_axes(open_station, mode):
    backend = open_station([rp(), rp(1, 4)])
    first, last = backend.motors

    def refresh(motor):
        if motor.refreshes == 1:
            motor.emit()
        elif mode == "post_error":
            motor.emit(0x100)
        elif mode == "stop":
            motor.emit()
            backend._revoke_damping()
        elif mode == "invalid_current":
            motor.emit(current=math.inf)

    def fault(motor):
        motor.emit(0x100)
        return 255

    last.refresh_hook = refresh
    if mode == "init_error":
        last.init_hook = fault
    with pytest.raises(MotorSafetyError):
        backend.enable_motors()
    assert not backend.motors_enabled and backend.commands_inhibited
    assert first.disables and last.disables
    if mode == "init_error":
        assert backend.init_error_ids == [0, 256]
    with pytest.raises(MotorSafetyError):
        backend.command_mit([0., 0.])


def test_new_fault_on_earlier_responder_aborts_enable(open_station):
    backend = open_station([rp(), rp(1, 2)])
    first, second = backend.motors
    second.refresh_hook = lambda _: None

    def delayed_reply():
        if not second.reply:
            first.emit(0x100)
            second.emit()
            return None
        return second.reply

    second.get_rp_feedback_observation = delayed_reply
    with pytest.raises(MotorSafetyError, match="使能前.*256"):
        backend.enable_motors()
    assert first.inits == second.inits == 0


def test_stop_unknown_receipt_is_not_reused_and_failed_fallback_stays_inhibited(open_station):
    backend = open_station()
    backend.enable_motors()
    motor = backend.motors[0]
    motor.send_failure = True
    backend.disable_motors()
    assert motor.fallbacks == 1 and backend.disable_feedback() == "unknown"
    backend.disable_motors()
    assert motor.fallbacks == 2 and not backend.disable_status()["reused_confirmation"]
    backend.enable_motors()
    motor.fallback_failure = True
    with pytest.raises(MotorDisableError) as err:
        backend.disable_motors()
    assert err.value.send_failed and backend.commands_inhibited and backend.motors_enabled
    assert backend.disable_feedback() == "unconfirmed"
    with pytest.raises(MotorSafetyError):
        backend.command_mit([0.])
    motor.send_failure = motor.fallback_failure = False
    backend.disable_motors()
    assert not backend.motors_enabled and backend.disable_feedback() == "unknown"


def test_zero_rejected_even_when_forced_and_fake_values_match_rp_contract(open_station):
    real_adapter = open_station()
    fake = FakeMotorBackend([rp()])
    fake.connect()
    try:
        for backend in (fake, real_adapter):
            with pytest.raises(MotorSafetyError, match="标零"):
                backend.submit_motor_zero(0, force_on_error=True)
        assert not fake.zeroed_indices
        fake.motor_currents[0] = -1.5
        fake.mos_temperatures[0] = 32.
        fake.command_mit([1.], torque=[10.])
        s = fake.read_samples()[0]
        assert all(s.to_dict()[key] is None for key in ("torque_nm", "estimated_torque_nm", "iq_current_a",
                                                        "bus_current_a", "bus_voltage_v", "drive_enabled"))
        assert s.motor_current_a == -1.5 and s.mos_temperature_c == 32.
        same = read_motor_samples(fake.motors, entries=fake.entries)[0]
        assert same.motor_current_a == -1.5 and math.isnan(same.torque_nm)
        fake.set_stale(0)
        fake.command_mit([.9])
        assert fake.read_samples()[0].feedback_sequence == s.feedback_sequence
        with pytest.raises(ValueError):
            fake.command_mit([.9], torque=[35.])
    finally:
        fake.close_transport()


def test_incompatible_sdk_rejected_before_any_factory_call(monkeypatch):
    monkeypatch.setitem(sys.modules, "motors_py", SimpleNamespace(
        MotorDriver=SimpleNamespace(create_motor=lambda **kwargs: pytest.fail("unverified SDK called"))))
    with pytest.raises(MotorBackendError, match="SDK"):
        MotorsPyBackend([rp()]).open_transport()


def test_native_rp_batch_with_offline_transport(monkeypatch):
    path = os.environ.get("RP1_OFFLINE_MOTOR_SDK")
    if not path:
        pytest.skip("requires separately compiled motors_py_testing")
    monkeypatch.syspath_prepend(path)
    import motors_py_testing as sdk

    # Only use the native test constructor. A real MotorDriver.create_motor
    # or SocketCAN interface is never used in this test.
    buses = {name: sdk._RpTestBus() for name in ("mock-a", "mock-b")}
    entries = limb_motor_entries(station(), "waist_hip")
    motors = [buses[e.interface].motor(e.motor_id, e.motor_model, offset=e.zero_offset,
                                      interface=e.interface) for e in entries]
    for motor in motors:
        motor.set_motor_control_mode(sdk.MIT)
    for bus in buses.values():
        bus.take_frames()
    command_mit(motors, entries, [.25, .5, -.05, .02], torque=[70., -34., 42., -140.])
    for name, bus in buses.items():
        [(address, flags, payload)] = bus.take_frames()
        assert (address, flags, len(payload)) == (0x400, 1, 64)
        slots = struct.unpack(">8Q", payload)
        active = {0, 6} if name == "mock-a" else {3, 6}
        for i, slot in enumerate(slots[:7]):
            if i in active:
                assert slot >> 48 == 0x8000
                assert slot & 0xffffff
            else:
                assert slot == 0x8000800800000000
