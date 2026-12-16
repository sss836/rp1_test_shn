"""Only the in-memory backend participates in these chain zeroing tests."""

from dataclasses import replace

import pytest

from factory_hmi.core.backend import FakeMotorBackend
from factory_hmi.core.chain_config import build_chain_config
from factory_hmi.core.controller import FactoryController, FactoryControllerError
from factory_hmi.models import MotorZeroResult


@pytest.fixture
def station():
    bus = {"index": 0, "interface": "can4", "mode": "canfd", "bitrate": 1000000, "dbitrate": 5000000}
    rows = [
        {"motor_id": i, "motor_model": 1, "kp": 16, "kd": 1, "zero_offset": 0, "sign": 1} for i in (2, 5, 7)
    ]
    config = build_chain_config(bus, "LRO", rows)
    backend = FakeMotorBackend(config.entries, initial_positions=[0.2, 0.3, 0.4])
    controller = FactoryController(config, backend)
    controller.discover_motors()
    try:
        yield controller, backend
    finally:
        controller.disconnect()


def test_sparse_ids_success_no_retry_or_enable(station):
    controller, backend = station
    result = controller.zero_motors([0, 2, 2])
    assert result["completed_ids"] == [2, 7]
    assert [row["motor_id"] for row in result["zeroed"]] == [2, 7]
    assert result["uncertain_ids"] == result["skipped_ids"] == []
    assert not result["error"] and not backend.motors_enabled
    assert backend.zeroed_indices == [0, 2]
    assert not backend.command_history


@pytest.mark.parametrize(
    "changes",
    [
        {"motor_id": 4},
        {"index": 2},
        {"bus": "can1"},
        {"error_id": 1},
        {"feedback_age_s": 1.0},
        {"fault_code_available": False},
        {"drive_enabled": True},
        {"lro_protocol_profile": "v1.03", "drive_enabled": None},
        {"feedback_sequence": 22},
        {"pos_rad": float("nan")},
    ],
)
def test_bad_feedback_blocks_whole_batch(station, monkeypatch, changes):
    controller, backend = station
    read = backend.read_samples

    def inject():
        samples = read()
        samples[1] = replace(samples[1], **changes)
        return samples

    monkeypatch.setattr(backend, "read_samples", inject)
    with pytest.raises(FactoryControllerError, match=r"未执行 ID \[2, 5, 7\]"):
        controller.zero_motors([0, 1, 2])
    assert not backend.zeroed_indices


@pytest.mark.parametrize("fail_on", [1, 2])
def test_cached_sample_after_disable_or_before_first_write_is_not_accepted(station, monkeypatch, fail_on):
    controller, backend = station
    refresh = backend.refresh_feedback
    count = 0

    def lose_reply():
        nonlocal count
        count += 1
        backend.stale[2] = count == fail_on
        refresh()

    monkeypatch.setattr(backend, "refresh_feedback", lose_reply)
    with pytest.raises(FactoryControllerError, match="ID 7"):
        controller.zero_motors([0, 2])
    assert not backend.zeroed_indices


@pytest.mark.parametrize("failure", ["exception", "unconfirmed", "wrong_position", "lost_readback"])
def test_uncertain_write_is_never_retried_and_remaining_ids_skipped(station, monkeypatch, failure):
    controller, backend = station
    submit = backend.submit_motor_zero

    def lose_ack(index, **kw):
        result = submit(index, **kw)
        if index == 1:
            if failure == "exception":
                raise TimeoutError("lost acknowledgement")
            if failure == "unconfirmed":
                return MotorZeroResult.UNCONFIRMED
            if failure == "wrong_position":
                backend.positions[index] = 0.3
            if failure == "lost_readback":
                backend.stale[index] = True
        return result

    monkeypatch.setattr(backend, "submit_motor_zero", lose_ack)
    result = controller.zero_motors([0, 1, 2])
    assert backend.zeroed_indices == [0, 1]
    assert result["completed_ids"] == [2]
    assert result["uncertain_ids"] == [5]
    assert result["skipped_ids"] == [7]
    assert "勿重复下发" in result["error"]


@pytest.mark.parametrize("fail", ["stale", "fault", "stop"])
def test_pending_reboot_is_preserved_when_next_id_cannot_start(station, monkeypatch, fail):
    controller, backend = station
    calls = []

    def pending(index, **kw):
        calls.append(index)
        if fail == "stale":
            backend.stale[1] = True
        elif fail == "fault":
            backend.error_ids[1] = 2
        else:
            assert controller.request_motion_stop()
        return MotorZeroResult.SUBMITTED_PENDING_REBOOT

    monkeypatch.setattr(backend, "submit_motor_zero", pending)
    result = controller.zero_motors([0, 1, 2])
    assert calls == [0]
    assert not result["zeroed"]
    assert [item["motor_id"] for item in result["pending_reboot"]] == [2]
    assert result["completed_ids"] == [2]
    assert result["skipped_ids"] == [5, 7]
    assert result["error"] and not result["uncertain_ids"]


def test_offset_cannot_mask_an_incorrect_mechanical_zero(station, monkeypatch):
    controller, backend = station
    entries = list(controller.config.entries)
    entries[1] = replace(entries[1], zero_offset=0.25)
    monkeypatch.setattr(controller, "config", replace(controller.config, entries=tuple(entries)))
    with pytest.raises(FactoryControllerError, match="零偏"):
        controller.zero_motors([0, 1])
    assert not backend.zeroed_indices
