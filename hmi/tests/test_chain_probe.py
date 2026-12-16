"""In-memory query-only transports; never construct an actual CAN receiver."""
import math
import struct
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from factory_hmi.core.backend import BackendInUseError, FakeMotorBackend, MotorSafetyError, MotorsPyBackend
from factory_hmi.core.chain_config import build_chain_config
from factory_hmi.core.chain_probe import ChainProbe
from factory_hmi.core.controller import FactoryController


def config(kind):
    binding = dict(index=0, interface="can90", mode="canfd", bitrate=1000000, dbitrate=5000000)
    return build_chain_config(binding, kind, [], scan_only=True)


def online(rows):
    assert [row["motor_id"] for row in rows] == list(range(1, 8))
    for row in rows:
        if not row["online"]:
            assert all(row[key] is None for key in ("pos_deg", "speed_deg_s", "temperature_c",
                                                    "error_id", "drive_enabled"))
    return [row["motor_id"] for row in rows if row["online"]]


class ProbeDrive:
    def __init__(self, bus, motor_id, motor_type, **kwargs):
        self.bus = bus
        self.address = motor_id
        self.kind = motor_type
        self.sequence = 0
        self.frame = None
        self.payloads = {}
        self.passive = None

    def forbidden(self, *args):
        pytest.fail(f"unexpected control call on node {self.address}")

    lock_motor = unlock_motor = init_motor = deinit_motor = clear_motor_error = forbidden
    set_motor_control_mode = set_motor_zero = motor_mit_cmd = motors_mit_cmd = forbidden
    request_version = forbidden

    def get_feedback_count(self):
        return self.sequence

    def refresh_motor_status(self):
        if self.kind != "RP":
            pytest.fail("LRO refresh would transmit a zero MIT command")
        self.bus.calls.append((self.address, "RP"))
        if self.address in self.bus.broken:
            raise RuntimeError("offline")
        if self.address in self.bus.present:
            self.sequence += 1
            self.frame = (self.sequence, time.monotonic() - self.bus.age, math.pi / 2, -math.pi,
                          2., 28., 29., 0x110)

    def get_rp_feedback_observation(self):
        return self.frame

    def request_lro_probe(self, code):
        assert self.kind == "LRO" and code in (0x01, 0x02, 0x1E)
        self.bus.calls.append((self.address, code))
        self.payloads.pop(code, None)
        if self.address in self.bus.broken:
            raise RuntimeError("offline")
        if self.address in self.bus.present:
            self.payloads[code] = self.bus.answers.get(code, b"")
            if self.address in self.bus.passive:
                self.sequence += 1
                self.passive = (self.sequence, time.monotonic() - self.bus.age, 0x35)
        return True

    def get_lro_feedback_observation(self):
        return self.passive

    def get_motor_temperature(self):
        return 33.

    def version_payload(self, code):
        return self.payloads.get(code, b"")


@pytest.fixture
def devices(monkeypatch):
    instances = []
    bus = SimpleNamespace(calls=[], present={1, 4, 7}, broken=set(), age=0., passive=set(), absent=set(), answers={
        0x01: b"\xa0\x01" + struct.pack(">f", 83.5),
        0x02: b"\xb0\x02" + struct.pack(">f", -2.5) + b"\0\0",
        0x1E: bytes.fromhex("a01e00010900010000000111"),
    })

    class Factory(ProbeDrive):
        @staticmethod
        def create_motor(**kwargs):
            if kwargs["motor_id"] in bus.absent:
                raise RuntimeError("no receiver")
            return ProbeDrive(bus, **kwargs)

    monkeypatch.setitem(sys.modules, "motors_py", SimpleNamespace(MotorDriver=Factory, RP_BATCH_SLOTS=7))

    def create(kind):
        cfg = config(kind)
        backend = MotorsPyBackend(cfg.entries)
        controller = FactoryController(cfg, backend, enable_watchdog=False)
        instances.append(controller)
        return bus, controller, ChainProbe(backend, [])

    yield create
    for controller in instances:
        controller.disconnect()


@pytest.mark.parametrize("kind", ["RP", "LRO"])
def test_fake_explicit_ids_stale_and_recovery(kind):
    backend = FakeMotorBackend(config(kind).entries)
    probe = ChainProbe(backend, [1, 3, 6])
    assert online(probe.read()) == [1, 3, 6]
    backend.set_stale(2)
    assert online(probe.read()) == [1, 6]
    backend.set_stale(2, False)
    assert online(probe.read()) == [1, 3, 6]
    assert not backend.command_history and not backend.enabled.any()
    backend.disconnect()
    assert not online(probe.read()) and not backend.connected


@pytest.mark.parametrize("kind", ["RP", "LRO"])
def test_offline_missing_receiver_and_hot_recovery_never_send_setup(devices, kind):
    bus, controller, probe = devices(kind)
    backend = controller.backend
    bus.absent.add(4)
    bus.broken.add(1)
    assert online(probe.read()) == [7]
    bus.absent.clear()
    bus.broken.clear()
    assert online(probe.read()) == [1, 4, 7]
    bus.present.clear()
    started = time.monotonic()
    assert not online(probe.read())
    assert time.monotonic() - started < .19
    bus.present.add(3)
    assert online(probe.read()) == [3]
    assert not backend.motors_enabled and backend.commands_inhibited and backend._versions is None
    sent = list(bus.calls)
    for fn in [backend.refresh_feedback, backend.enable_motors, backend.clear_errors, backend.disable_motors,
               lambda: backend.submit_motor_zero(0, force_on_error=True), lambda: backend.command_mit([0.] * 7)]:
        with pytest.raises(MotorSafetyError, match="只读"):
            fn()
    with pytest.raises(BackendInUseError):
        ChainProbe(backend, []).read()
    controller.disconnect()
    assert not backend.connected and not backend.motors
    assert backend.disable_feedback() == "unknown"
    assert not online(probe.read()) and sent == bus.calls


def test_rp_only_uses_current_addressed_frame(devices):
    bus, controller, probe = devices("RP")
    rows = probe.read()
    assert online(rows) == [1, 4, 7]
    assert rows[6]["pos_deg"] == pytest.approx(90.)
    assert rows[6]["speed_deg_s"] == pytest.approx(-180.)
    assert rows[6]["error_id"] == 0x110 and rows[6]["temperature_c"] == 28.
    assert rows[6]["drive_enabled"] is None
    assert bus.calls == [(i, "RP") for i in range(1, 8)]
    bus.age = 1.
    assert not online(probe.read())
    controller.disconnect_for_shutdown(site_isolated=True)
    assert not controller.backend.connected


def test_lro_whitelist_only_units_and_trusted_passive_status(devices):
    bus, _, probe = devices("LRO")
    bus.passive = {1}
    rows = probe.read()
    assert online(rows) == [1, 4, 7]
    assert bus.calls == [(i, code) for code in (0x1E, 1, 2) for i in range(1, 8)]
    assert rows[0]["pos_deg"] == 83.5 and rows[0]["speed_deg_s"] == -15.
    assert rows[0]["drive_enabled"] is True and rows[0]["error_id"] == 5
    assert rows[0]["temperature_c"] == 33.
    assert rows[3]["drive_enabled"] is None and rows[3]["error_id"] is None
    assert rows[3]["temperature_c"] is None
    bus.passive.clear()
    bus.answers.pop(1)
    rows = probe.read()
    assert rows[0]["pos_deg"] is None and rows[0]["speed_deg_s"] == -15.
    assert rows[0]["temperature_c"] is None and rows[0]["error_id"] is None
    bus.answers.clear()
    assert not online(probe.read())


@pytest.mark.parametrize("invalid", [b"\xa0\x01\0", b"\xa0\x02" + bytes(4), b"\xa1\x01" + bytes(4),
                                     b"\xa0\x01" + struct.pack(">f", float("nan"))])
def test_invalid_values_and_version_only_are_not_zero(devices, invalid):
    bus, _, probe = devices("LRO")
    bus.answers[1] = invalid
    bus.answers.pop(2)
    row = probe.read()[0]
    assert row["online"] and row["pos_deg"] is None and row["speed_deg_s"] is None
    assert row["temperature_c"] is None and row["error_id"] is None
    bus.answers.pop(0x1E)
    assert not online(probe.read())


def test_active_station_is_not_queried():
    backend = FakeMotorBackend(config("LRO").entries)
    backend.connect()
    try:
        with pytest.raises(MotorSafetyError, match="使能"):
            ChainProbe(backend, [1]).read()
        assert backend.motors_enabled and not backend.command_history
    finally:
        backend.disconnect()


def test_disconnect_waits_for_current_scan_and_stale_owner_cannot_reopen(devices):
    bus, controller, probe = devices("LRO")
    bus.present.clear()
    results = []
    thread = threading.Thread(target=lambda: results.append(probe.read()))
    thread.start()
    start = time.monotonic()
    while not bus.calls and time.monotonic() - start < 1:
        time.sleep(.001)
    controller.disconnect()
    thread.join(timeout=1)
    assert not thread.is_alive() and results and not online(results[0])
    count = len(bus.calls)
    assert not online(probe.read()) and len(bus.calls) == count
    assert not controller.backend.connected
