"""Independent motor bench checks. No sockets, PLC, physical drives or firmware."""

import itertools
import math

import numpy as np
import pytest

from factory_hmi.core.backend import FakeMotorBackend, MotorSafetyError
from factory_hmi.core.chain_config import build_chain_config
from factory_hmi.core.config import build_station_config, load_station_config
from factory_hmi.core.manual_control import (
    ManualControlError,
    ManualControlSession,
    joint_positions_to_motor,
    motor_positions_to_joint,
)
from factory_hmi.core.motor_maintenance import effective_targets
from factory_hmi.core.zeroing import MotorZeroingSession
from scripts.rp1_limb_common import (
    command_mit,
    limb_joint_to_motor,
    limb_motor_entries,
    limb_motor_to_joint,
    motor_default_positions,
)

BUS = {
    "index": 0,
    "interface": "can4",
    "mode": "canfd",
    "bitrate": 1_000_000,
    "dbitrate": 5_000_000,
}


def row(motor_id=1, **changes):
    return {
        "motor_id": motor_id,
        "motor_model": 2,
        "kp": 16.0,
        "kd": 0.5,
        "zero_offset": -0.25,
        "sign": 1,
        **changes,
    }


@pytest.mark.parametrize("kind", ["RP", "LRO"])
def test_all_127_nonempty_subsets_keep_physical_ids(kind):
    for n in range(1, 8):
        for ids in itertools.combinations(range(1, 8), n):
            config = build_chain_config(BUS, kind, [row(i) for i in ids])
            assert config.limb == "motor_chain"
            assert config.raw["chain_scan_only"] is False
            assert config.raw["motor_num"] == [n]
            assert [e.motor_id for e in config.entries] == list(ids)
            assert [e.index for e in config.entries] == list(range(n))
            assert [e.joint_name for e in config.entries] == [f"motor_{i}" for i in ids]
            assert tuple(limb_motor_entries(config.raw, config.limb)) == config.entries
            assert (
                motor_default_positions(config.raw, config.limb).tolist() == [0.0] * n
            )


@pytest.mark.parametrize("kind", ["RP", "LRO"])
def test_sparse_command_uses_correct_bus_slots(kind):
    config = build_chain_config(BUS, kind, [row(2, sign=-1), row(7)])
    command = joint_positions_to_motor(config, [0.36, -0.12])
    np.testing.assert_allclose(command, [-0.36, -0.12])
    np.testing.assert_allclose(motor_positions_to_joint(config, command), [0.36, -0.12])
    np.testing.assert_allclose(
        limb_joint_to_motor([0.36, -0.12], config.raw, config.limb), [command]
    )
    np.testing.assert_allclose(
        limb_motor_to_joint(command, config.raw, config.limb), [[0.36, -0.12]]
    )
    with pytest.raises(ManualControlError):
        motor_positions_to_joint(config, [0.7])

    packets = []

    class Receiver:
        def __init__(self, address):
            self.address = address

        def get_motor_id(self):
            return self.address

        def get_can_name(self):
            return BUS["interface"]

        def get_motor_control_mode(self):
            return 1

        def motor_mit_cmd(self, *fields):
            assert kind == "LRO"
            packets.append((self.address, *fields))

        def motors_mit_cmd(self, *fields):
            assert kind == "RP"
            packets.append(fields)
            return True

    command_mit([Receiver(2), Receiver(7)], list(config.entries), command)
    if kind == "LRO":
        assert packets == [(2, -0.36, 0, 16, 0.5, 0), (7, -0.12, 0, 16, 0.5, 0)]
        return
    assert len(packets) == 1
    positions, _, kp, kd, _ = packets[0]
    assert len(positions) == 7
    assert positions[1] == -0.36 and positions[6] == -0.12
    assert kp[1] == kp[6] == 16.0
    assert kd[1] == kd[6] == 0.5
    assert sum(kp) == 32.0 and sum(kd) == 1.0


@pytest.mark.parametrize("kind", ["RP", "LRO"])
def test_read_only_scan_has_no_control_gains(kind):
    config = build_chain_config(BUS, kind, [], scan_only=True, simulated_ids=[7, 1])
    assert config.raw["chain_scan_only"] is True
    assert config.raw["chain_simulated_ids"] == [1, 7]
    assert [entry.motor_id for entry in config.entries] == list(range(1, 8))
    assert all(e.kp == e.kd == 0 for e in config.entries)
    fake = FakeMotorBackend(config.entries)
    with pytest.raises(ManualControlError, match="只读"):
        ManualControlSession(fake, config, [0] * 7)
    assert not fake.command_history


@pytest.mark.parametrize("kind", ["RP", "LRO"])
def test_direct_manual_session_and_bounds(kind):
    config = build_chain_config(BUS, kind, [row(2, sign=-1), row(5)])
    fake = FakeMotorBackend(config.entries, initial_positions=[0.02, -0.05])
    fake.connect()
    try:
        with pytest.raises(ManualControlError):
            ManualControlSession(fake, config, [4.0, 0.05])
        session = ManualControlSession(fake, config, [0.02, -0.05])
        assert session.snapshot()["positions_rad"] == [-0.02, -0.05]
        for targets, speed in (([0, 0], 31), ([0, 0], 0.09), ([0, 4], 3), ([1], 5)):
            with pytest.raises(ManualControlError):
                session.move(targets, math.radians(speed))
        assert not fake.command_history
        session.move([-0.01, 0], math.radians(30))
        session.start()
        try:
            assert fake.wait_for_commands(4)
        finally:
            session.stop()
        assert not session.snapshot()["fault"]
        np.testing.assert_array_less(fake.command_history[2]["target"][0], 0.02)
    finally:
        fake.disconnect()


@pytest.mark.parametrize("kind", ["RP", "LRO"])
def test_sparse_zero_and_maintenance_target_indices(kind):
    config = build_chain_config(BUS, kind, [row(3), row(6)])
    fake = FakeMotorBackend(config.entries)
    fake.open_transport()
    try:
        zero = MotorZeroingSession(fake)
        assert zero.prepare(1)["motor_id"] == 6
        assert zero.read().motor_id == 6
        if kind == "RP":
            with pytest.raises(MotorSafetyError, match="RP"):
                zero.confirm()
            with pytest.raises(ValueError, match="LRO"):
                effective_targets(config)
            assert fake.zeroed_indices == []
        else:
            zero.confirm()
            assert fake.zeroed_indices == [1]
            assert [e["motor_id"] for e in effective_targets(config)] == [3, 6]
    finally:
        fake.disconnect()


@pytest.mark.parametrize(
    "changes",
    [
        {"mode": "can"},
        {"bitrate": 200},
        {"dbitrate": None},
        {"interface": "can0 "},
        {"interface": "can0;rejected"},
        {"index": 1},
        {"index": False},
    ],
)
def test_invalid_bus_binding(changes):
    with pytest.raises(ValueError):
        build_chain_config({**BUS, **changes}, "RP", [row()])


@pytest.mark.parametrize(
    "rows",
    [
        [],
        [row(1), row(1)],
        [row(7), row(4)],
        [row(0)],
        [row(8)],
        [row(True)],
        [row(kp=0)],
        [row(kd=0)],
        [row(kd=0.01)],
        [row(kp=101)],
        [row(kp=float("nan"))],
        [row(zero_offset=math.inf)],
        [row(zero_offset=3.15)],
        [row(motor_type="LRO")],
        [row(sign=0)],
        [row(sign=True)],
        [row(motor_model=3)],
        [row(motor_model=1.0)],
        [row(motor_model=False)],
        [{"motor_id": 1}],
    ],
)
def test_bad_chain_rejected(rows):
    with pytest.raises(ValueError):
        build_chain_config(BUS, "RP", rows)


def test_config_never_weakens_fixed_limb_requirements():
    with pytest.raises(ValueError):
        build_chain_config(BUS, "DM", [row()])
    with pytest.raises(ValueError):
        build_chain_config(BUS, "LRO", [row(motor_model=4)])
    with pytest.raises(ValueError):
        build_chain_config(BUS, "RP", [], scan_only=True, simulated_ids=[2, 2])
    config = build_chain_config(BUS, "LRO", [row(3, motor_model=3)])
    with pytest.raises(ValueError, match="7 motors"):
        build_station_config(config.raw, "left_arm")
    assert len(load_station_config("left_arm").entries) == 7


@pytest.mark.parametrize("bad", ["missing", "swapped", "stale", "error"])
def test_no_first_command_if_sparse_feedback_invalid(monkeypatch, bad):
    from dataclasses import replace
    from threading import Event

    config = build_chain_config(BUS, "RP", [row(1), row(7)])
    fake = FakeMotorBackend(config.entries)
    fake.connect()
    event = Event()
    try:
        batch = fake.read_samples()
        if bad == "missing":
            batch.pop()
        elif bad == "swapped":
            batch.reverse()
        elif bad == "stale":
            batch[0] = replace(batch[0], timestamp_s=batch[0].timestamp_s - 3)
        elif bad == "error":
            batch[1] = replace(batch[1], error_id=1)
        monkeypatch.setattr(fake, "read_samples", lambda: batch)
        session = ManualControlSession(
            fake, config, [0, 0], on_fault=lambda *_: event.set()
        )
        session.move([0.001, 0.002], math.radians(1))
        session.start()
        try:
            assert event.wait(1)
            assert not fake.command_history
            assert session.snapshot()["fault"]
        finally:
            session.stop()
    finally:
        fake.disconnect()
