"""Local-only request, selection and receipt invariants."""
from unittest.mock import Mock
import pytest
from factory_hmi.desktop.operator_review import measured_lines, review_package
from factory_hmi.gateway.app import _PlatformCoordinator
from factory_hmi.sync.delivery import segment_offsets, review_text, ReceiptError
from test_sample_selector import window, application, SAMPLES
from test_verified_csv_archive import local_record, ID


def test_session_and_record_bound_to_first_enqueue(local_record):
    service, report, review = local_record
    key = report.manifest["test_id"]
    coordinator = _PlatformCoordinator(service.outbox)
    coordinator._identity = "qa"
    coordinator._publish_session("A8")
    version = service.execution_summary(key)["review_context"]["record_version"]
    confirmation = dict(coordinator.confirmation(), record_version=version)
    coordinator._publish_session("A8")  # same user, new login
    with pytest.raises(ValueError, match="会话"):
        coordinator.submit(Mock(), key, confirmation=confirmation)
    assert service.outbox.get(ID) is None
    def submit():
        return service.submit_execution(key, review=review, submission_owner="qa", record_version=version)
    coordinator.submit(submit, key, confirmation=dict(coordinator.confirmation(), record_version=version))
    assert service.outbox.get(ID).submission_owner == "qa"
    with pytest.raises(ValueError, match="已变化"):
        submit()
    assert service.execution_summary(key)["review_context"]["review_revision"] == 1


def test_selection_clear_and_busy_free_text(window):
    window._execution_history_received({"items": [{"test_id": "A", "sync_state": "pending_review"}]})
    window.execution_history_table.selectRow(0)
    assert window._selected_test_id() == "A"
    assert not window.retry_upload_button.isEnabled()
    window.execution_history_table.clearSelection()
    assert not window._selected_test_id()
    window._platform_operator = "qa"
    window.data_domain.setCurrentIndex(1)
    window._platform_samples_received({"online": True, "samples": SAMPLES})
    window.robot_id.setText("RP1.3-ARM-002")
    assert not window.robot_id.selection_allowed()
    window.robot_id.setText("000A")
    assert window.robot_id.selection_allowed()


def test_factory_trial_failure_not_hidden(local_record):
    _, _, review = local_record
    summary = {"verdict": {"status": "passed"}, "timing": {},
               "factory_quality": {"status": "failed", "profile": {"basis_kind": "trial"}}}
    assert "试行不通过" in measured_lines(summary)
    with pytest.raises(ValueError, match="筛查不通过"):
        review_package(**dict(review, outcome="成功", discrepancy_reason=""), summary=summary)


@pytest.mark.parametrize("offset", [-1, 11, None, False, 2.4])
def test_segment_ack_invalid_offsets(offset):
    with pytest.raises(ReceiptError):
        segment_offsets([{"sequence": 0, "size_bytes": 10}], {"segments": [{"sequence": 0, "received_bytes": offset}]})


def test_rejection_reason_is_revision_scoped():
    detail = {"data_domain": "FACTORY", "factory_review_history": [
        {"revision": 1, "decision": "REJECT", "reason": "错误版本"},
        {"revision": 2, "decision": "REJECT", "reason": "归档未完成"}]}
    value = review_text(detail, 2, "REJECTED")
    assert "归档未完成" in value and "错误版本" not in value


def test_live_display_does_not_wait_for_account_or_call_old_presence(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from unittest.mock import patch
    from factory_hmi.gateway.app import create_app
    from test_factory_hmi_gateway import StubController
    app = create_app(controller=StubController(), data_root=tmp_path)
    runtime = app.state.runtime.session("ui")
    coordinator = runtime._platform
    coordinator._identity = "qa"
    uploader = Mock()
    uploader.status.return_value = {"running": True}
    uploader.presence = None
    coordinator._uploader = uploader
    coordinator._publish_session("A8")
    with ThreadPoolExecutor(1) as pool, patch.object(coordinator, "set_presence") as legacy:
        with coordinator._lock:
            snapshot = pool.submit(runtime.snapshot).result(timeout=1)
            assert snapshot["platform"]["operator"] == "qa"
            assert snapshot["platform"]["uploader_running"]
        legacy.assert_not_called()
    coordinator._uploader = None
    app.state.runtime.close()


def test_concurrent_catalog_fetch_shared_and_old_session_results_discarded(monkeypatch):
    from concurrent.futures import Future, ThreadPoolExecutor
    from threading import Event
    from unittest.mock import patch
    coordinator = _PlatformCoordinator(Mock())
    coordinator._identity = "qa"
    coordinator._uploader = Mock()
    coordinator._publish_session("A8")
    entered, joined, done = Event(), Event(), Event()
    old_session = coordinator._session_key
    class Watched(Future):
        def result(self, timeout=None):
            if not self.done():
                joined.set()
            return super().result(timeout)
    def load(uploader):
        if uploader is None:
            return {"profiles": []}
        entered.set()
        assert done.wait(3)
        return {"profiles": ["old"]}
    monkeypatch.setattr("factory_hmi.gateway.app.Future", Watched)
    with patch.object(coordinator, "_load_options", side_effect=load) as loader, ThreadPoolExecutor(2) as pool:
        first = pool.submit(coordinator.options)
        assert entered.wait(2)
        second = pool.submit(coordinator.options)
        assert joined.wait(2)
        coordinator._publish_session("A9")
        assert old_session != coordinator._session_key
        done.set()
        assert first.result()["profiles"] == second.result()["profiles"] == []
        assert sum(call.args[0] is not None for call in loader.call_args_list) == 1
        assert not coordinator._options_inflight


def test_closed_and_duplicate_campaigns_do_not_trigger_more_queries(tmp_path):
    from factory_hmi.sync.reliability_platform import ReliabilityUploaderWorker
    from factory_hmi.sync.outbox import Outbox
    client = Mock()
    client._call.side_effect = [
        [{"id": "done", "status": "CLOSED"}, {"id": "live", "status": "ACTIVE"},
         {"id": "live", "status": "ACTIVE"}],
        {"stations": [{"active": True, "id": "station"}]}, []]
    uploader = ReliabilityUploaderWorker(Outbox(tmp_path/"queue.db"), client)
    uploader._identity = "qa"
    assert uploader.context_profiles() == []
    assert uploader.station_options()[0]["id"] == "station"
    assert [c.args[1] for c in client._call.call_args_list] == [
        "/api/v1/setup/campaigns", "/api/v1/setup/options", "/api/v1/setup/campaigns/live/contexts"]
