"""Hardware-free tests for telemetry identity, derived history and publication."""

import json
from types import SimpleNamespace

import pytest
from factory_hmi.core.history_index import HistoryIndex
from factory_hmi.core.recording.evidence import EvidenceReducer
from factory_hmi.core.recording.observations import ObservationQuality
from factory_hmi.core.report_jobs import report_progress
from factory_hmi.execution_history import history_csv
from test_verified_csv_archive import local_record  # noqa: F401


def test_repeat_reset_and_unavailable_sources_are_distinct():
    obs = ObservationQuality([SimpleNamespace(joint_name="J01")])
    obs.missing()
    for t, seq in enumerate([3, 3, 1, None]):
        obs.observe([SimpleNamespace(feedback_sequence=seq, feedback_age_s=0.01)], t)
    state = obs.snapshot()
    channel = state["channels"][0]
    assert (
        state["incomplete_batches"],
        state["observations"],
        state["max_interval_s"],
    ) == (1, 4, 1)
    assert (
        channel["transitions"],
        channel["resets"],
        channel["repeated"],
        channel["unavailable"],
    ) == (2, 1, 1, 1)


def test_error_change_without_recovery(tmp_path):
    reducer = EvidenceReducer(tmp_path, ["sample", "time_s", "a_error_id"])
    for i, value in enumerate([0, 1, 2, 2, 0]):
        reducer.add({"sample": i, "time_s": i, "a_error_id": value})
    reducer.close()
    events = [
        json.loads(line)
        for line in (tmp_path / "events.jsonl").read_text().splitlines()
    ]
    changes = [e for e in events if e["type"].startswith("fault_")]
    assert [item["type"] for item in changes] == [
        "fault_started",
        "fault_changed",
        "fault_recovered",
    ]
    assert changes[1]["previous_code"] == 1 and changes[1]["code"] == 2


def test_history_cache_is_exact_and_rebuild_drops_only_missing_views(tmp_path):
    index = HistoryIndex(tmp_path / "local.sqlite")
    items = [
        {
            "test_id": f"T-{i:04}",
            "sample_id": "01234567890",
            "notes": "=一,二\\n三",
            "started_at": "2026-01-01T00:00:00Z",
        }
        for i in reversed(range(302))
    ]
    index.replace_all(items)
    assert b"".join(index.ledger_chunks()) == b"".join(history_csv(items))
    with pytest.raises(KeyError):
        index.replace_all([items[0], {}])
    assert index.page()["total"] == len(items)
    index.replace_all(items[:1])
    assert index.page()["total"] == 1
    index.put(items[1])
    assert b"".join(index.ledger_chunks()) == b"".join(history_csv(items[:2]))


def test_publication_recovery_validates_each_sealed_entry(local_record):  # noqa: F811
    service, report, _review = local_record
    manager = service.report_manager
    key = report.manifest["test_id"]
    target = report.bundle_path
    pending = manager.exports_root / f".{key}.pending.tar.gz"
    original = target.read_bytes()
    with manager.evidence_lock():
        target.rename(pending)
        pending.write_bytes(b"bad")
        with pytest.raises((ValueError, OSError)):
            manager.recover_publication(key)
        assert not target.exists()
        pending.write_bytes(original)
        manager.recover_publication(key)
        manager.recover_publication(key)
        assert target.read_bytes() == original and not pending.exists()
        manager.validate(key)


def test_refresh_reports_reserved_bytes_without_consuming_them(tmp_path):
    from factory_hmi.core.recording.policy import CapacityReservations

    capacity = CapacityReservations(tmp_path / "record-capacity.sqlite3")
    capacity.reserve("run", 1120, 2000)
    assert report_progress(tmp_path)["reserved"] == 1120
    assert report_progress(tmp_path)["reserved"] == 1120
    capacity.complete("run")
    assert report_progress(tmp_path)["reserved"] == 0
