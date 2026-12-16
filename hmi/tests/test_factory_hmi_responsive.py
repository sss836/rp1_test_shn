from __future__ import annotations

import os
import gc
import time
import unittest
import weakref
from unittest import mock


os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent, QTimer
from PySide6.QtWebSockets import QWebSocket
from PySide6.QtWidgets import QApplication, QComboBox, QDialog, QLineEdit, QTextEdit
from shiboken6 import isValid

from factory_hmi.desktop.app import FactoryMainWindow, RestWorker


def _setup_network_without_io(window: FactoryMainWindow) -> None:
    window.reconnect_timer = QTimer(window)
    window.snapshot_timer = QTimer(window)
    window.lease_timer = QTimer(window)
    window.websocket = QWebSocket()


class FactoryHmiResponsiveTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self) -> None:
        patcher = mock.patch.object(
            FactoryMainWindow,
            "_setup_network",
            _setup_network_without_io,
        )
        self.addCleanup(patcher.stop)
        patcher.start()
        with mock.patch.object(FactoryMainWindow, "_run_rest"):
            self.window = FactoryMainWindow("http://127.0.0.1:65534")
        # These cases exercise legacy/local context selection. Model-pose
        # confirmation is covered separately by test_mujoco_completion_desktop.
        self.window.mujoco_completion.setChecked(False)
        self.window._platform_stations = [{"code": "MP-02", "id": "11111111-1111-4111-8111-111111111111"}]

    def _online_upper_sample(self) -> None:
        self.window._platform_operator = "qa-operator"
        self.window.limb.setCurrentIndex(self.window.limb.findData("upper_body"))
        self.window._platform_samples_received({"online": True, "samples": [{"code": "RP1.3-UPPER-001", "target_part_code": "UPPER", "running": False}]})
        self.window.robot_id.setText("RP1.3-UPPER-001")

    def tearDown(self) -> None:
        self.window.deleteLater()

    def test_completed_requests_release_workers_and_still_finish_callbacks(self) -> None:
        self.window.plc_page.stop()
        with mock.patch.object(self.window, "_run_rest"):
            self.app.processEvents()
        references = []
        replies = []
        finished = []

        def make_worker(operation):
            worker = RestWorker(operation)
            references.append(weakref.ref(worker))
            return worker

        with mock.patch("factory_hmi.desktop.app.RestWorker", side_effect=make_worker):
            for index in range(50):
                self.window._run_rest(
                    "模拟请求", lambda value=index: value, replies.append,
                    quiet=True, on_finished=lambda: finished.append(True),
                )
        self.window.pool.waitForDone(2000)
        deadline = time.monotonic() + 2
        while len(finished) < 50 and time.monotonic() < deadline:
            self.app.processEvents()
        self.app.processEvents()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        gc.collect()
        self.assertEqual(sorted(replies), list(range(50)))
        self.assertEqual(len(finished), 50)
        self.assertFalse(self.window._workers)
        # QThreadPool may retain Python runnable wrappers; their QObject signal
        # resources and callback connections must nevertheless be destroyed.
        self.assertFalse(any(
            reference() is not None and isValid(reference().signals)
            for reference in references
        ))

    def test_default_return_failure_replaces_the_moving_notice(self) -> None:
        from factory_hmi.client import GatewayHTTPError

        self.window.preflight_result.setText("正在低速回默认位")
        with mock.patch.object(self.window, "_run_rest"), mock.patch(
            "factory_hmi.desktop.app.QMessageBox.critical"
        ):
            self.window._rest_failed(
                "回默认位",
                GatewayHTTPError("failed", status_code=409, detail="return to default feedback error: id=3:error_id=7"),
                False,
            )
        self.assertIn("未完成", self.window.preflight_result.text())
        self.assertNotIn("正在", self.window.preflight_result.text())

    def test_logged_in_operator_can_start_local_test_without_upload_profile(self) -> None:
        self._online_upper_sample()
        self.window._platform_operator = "qa-operator"
        self.window.robot_id.setText("RP1.3-UPPER-01")
        self.window.platform_station_id.setText("A10")
        self.window.platform_case_code.setCurrentIndex(self.window.platform_case_code.findData("OTHER"))
        self.window.platform_test_profile.setCurrentIndex(0)
        with mock.patch("factory_hmi.desktop.app.QInputDialog.getText", return_value=("临时探索", True)), mock.patch.object(self.window, "_save_local_bench"), mock.patch.object(self.window, "_run_rest") as run, mock.patch.object(self.window.client, "playback_start") as start:
            self.window._start_playback()
            run.assert_called_once()
            run.call_args.args[1]()
            self.assertIsNone(start.call_args.kwargs["campaign_id"])
            self.assertEqual(start.call_args.kwargs["operator_id"], "qa-operator")
            self.assertEqual(start.call_args.kwargs["recording_scope"], "local")
            self.assertEqual(start.call_args.kwargs["bench_id"], "A10")
            self.assertEqual(start.call_args.kwargs["test_name"], "临时探索")

    def test_review_has_no_default_success_and_keeps_measured_data_readonly(self) -> None:
        self.window._platform_operator = "submit-account"
        self.window._platform_stations = [{"id": "11111111-1111-4111-8111-111111111111", "code": "A10", "active": True}]
        summary = {"timing": {"active_seconds": 1}, "quality": {}, "joint_metrics": [], "verdict": {"status": "blocked", "criteria_version": "UNCONFIGURED"}}
        def inspect(dialog):
            combos = dialog.findChildren(QComboBox)
            self.assertEqual(combos[0].itemData(1), "11111111-1111-4111-8111-111111111111")
            self.assertEqual(combos[1].currentText(), "请选择人工结论")
            self.assertEqual(dialog.findChildren(QLineEdit)[0].text(), "")
            editors = dialog.findChildren(QTextEdit)
            self.assertTrue(editors[0].isReadOnly())
            self.assertTrue(editors[1].isReadOnly())
            self.assertFalse(editors[2].isReadOnly())
            return QDialog.DialogCode.Rejected
        with mock.patch.object(QDialog, "exec", new=inspect), mock.patch.object(self.window, "_run_rest") as run:
            self.window._open_submission_review("synthetic", summary)
            run.assert_not_called()

    def test_summary_failure_cannot_open_empty_review(self) -> None:
        self.window.test_id.setProperty("record_id", "synthetic")
        self.window._execution_history_received({"items": [
            {"test_id": "synthetic", "sync_state": "local_completed"},
        ]})
        with mock.patch.object(self.window, "_run_rest") as run, mock.patch(
            "factory_hmi.desktop.app.QMessageBox.warning"
        ) as warning:
            self.window._submit_execution()
            warning.assert_called_once()
            run.assert_not_called()
            self.window.execution_history_table.selectRow(0)
            self.window._submit_execution()
            run.assert_called_once()
            self.assertNotIn("on_failure", run.call_args.kwargs)

    def test_motor_fault_reset_failure_never_shows_success_or_waiting(self) -> None:
        from factory_hmi.client import GatewayHTTPError
        self.window.preflight_result.setText("正在复位电机故障并等待新反馈确认…")
        with mock.patch.object(self.window, "_run_rest"), mock.patch(
            "factory_hmi.desktop.app.QMessageBox.critical"
        ):
            self.window._rest_failed(
                "复位电机故障",
                GatewayHTTPError("failed", status_code=409, detail="after fault reset: fresh feedback timeout"),
                False,
            )
        self.assertIn("未确认", self.window.preflight_result.text())
        self.assertNotIn("正在", self.window.preflight_result.text())
        self.assertFalse(self.window._preflight_ok)

    def test_fault_reset_and_return_default_have_separate_state_gates(self) -> None:
        self.window._configured = True
        self.window._sync_state({
            "state": "fault", "connected": True,
            "station": {"motors_enabled": False}, "can": {"all_up": True},
        })
        self.assertTrue(self.window.motor_fault_reset_button.isEnabled())
        self.assertFalse(self.window.reset_button.isEnabled())
        self.window._sync_state({
            "state": "connected", "connected": True,
            "station": {"motors_enabled": True}, "can": {"all_up": True},
        })
        self.assertFalse(self.window.motor_fault_reset_button.isEnabled())
        self.assertTrue(self.window.reset_button.isEnabled())

    def test_can_connect_polls_original_receipt_when_post_response_is_lost(self) -> None:
        window = self.window
        snapshot = {"configured": True, "config_revision": "revision-01",
                    "can": {"all_up": False, "stale": True},
                    "lease": {"generation": 1, "owner": window.client.client_id}}
        window._last_snapshot = snapshot
        window._sync_state(snapshot)
        with mock.patch.object(window, "_run_rest") as run, \
                mock.patch.object(window, "_bus_bindings_from_table", return_value=[]), \
                mock.patch.object(window, "_poll_snapshot"), \
                mock.patch.object(window.client, "can_connect") as submit, \
                mock.patch.object(window.client, "can_connect_receipt") as query:
            window._connect_can()
            post = run.call_args
            post.args[1]()
            command_id = submit.call_args.kwargs["command_id"]
            post.kwargs["on_failure"](TimeoutError("injected lost response"))
            post.kwargs["on_finished"]()
            self.assertIn("等待工位确认", window.can_status_label.text())
            self.assertFalse(window.discover_button.isEnabled())
            window._connect_can()
            self.assertEqual(run.call_count, 1)
            window._poll_can_command()
            get = run.call_args
            get.args[1]()
            query.assert_called_once_with(command_id)
            sampled = time.monotonic()
            get.args[2]({"result": {"command_id": command_id, "status": "connected",
                                    "result": {"config_revision": "revision-01", "can": {
                                        "all_up": True, "sampled_monotonic_s": sampled,
                                        "interfaces": [{"interface": "can0", "bus_state": "error-active"}],
                                    }}}})
            get.kwargs["on_finished"]()
            submit.assert_called_once()
            self.assertIsNone(window._can_command_id)
            self.assertFalse(window._can_command_timer.isActive())
            self.assertIn("已连接", window.can_status_label.text())
            self.assertTrue(window.discover_button.isEnabled())
            with mock.patch("factory_hmi.desktop.app.time.monotonic", return_value=sampled + 3):
                window._refresh_feedback_freshness()
            self.assertIn("等待刷新", window.can_status_label.text())
            self.assertFalse(window.discover_button.isEnabled())
            window._sync_state({**snapshot, "can": {"all_up": False, "sampled_monotonic_s": time.monotonic()}})
            self.assertIn("未连接", window.can_status_label.text())
            self.assertFalse(window.discover_button.isEnabled())

    def test_selected_platform_profile_passes_its_bench_code_to_start(self) -> None:
        self._online_upper_sample()
        self.window.robot_id.setText("RP1.3-UPPER-01")
        self.window.platform_station_id.setText("MP-02")
        self.window.platform_case_code.addItem("REL-UPPER-001", "REL-UPPER-001")
        self.window.platform_case_code.setCurrentIndex(self.window.platform_case_code.count() - 1)
        self.window.platform_test_profile.addItem("Ready", {"ready": True, "bench_id": "MP-02", "test_case_id": "REL-UPPER-001", "sample_id": "RP1.3-UPPER-001"})
        self.window.platform_test_profile.setCurrentIndex(1)
        with mock.patch.object(self.window, "_save_local_bench"), mock.patch.object(self.window, "_run_rest") as run, mock.patch.object(self.window.client, "playback_start") as start:
            self.window._start_playback()
            run.call_args.args[1]()
            self.assertEqual(start.call_args.kwargs["recording_scope"], "platform")
            self.assertEqual(start.call_args.kwargs["bench_id"], "MP-02")
            self.assertEqual(start.call_args.kwargs["station_id"], "11111111-1111-4111-8111-111111111111")
            self.assertEqual(start.call_args.kwargs["test_case_id"], "REL-UPPER-001")
            self.assertEqual(start.call_args.kwargs["robot_id"], "RP1.3-UPPER-001")

    def test_selected_case_uses_actual_bench_and_uuid_instead_of_planned_station(self) -> None:
        self._online_upper_sample()
        self.window.platform_station_id.setText("mp-02")
        self.window.platform_case_code.addItem("REL-UPPER-001", "REL-UPPER-001")
        self.window.platform_case_code.setCurrentIndex(self.window.platform_case_code.count() - 1)
        planned = {"ready": True, "bench_id": "RD-01", "station_id": "planned-station",
            "test_case_id": "REL-UPPER-001", "sample_id": "RP1.3-UPPER-001"}
        self.window.platform_test_profile.addItem("Ready", planned)
        self.window.platform_test_profile.setCurrentIndex(1)
        with mock.patch.object(self.window, "_save_local_bench"), mock.patch.object(self.window, "_run_rest") as run, mock.patch.object(self.window.client, "playback_start") as start:
            self.window._start_playback()
            run.call_args.args[1]()
        self.assertEqual(start.call_args.kwargs["bench_id"], "MP-02")
        self.assertEqual(start.call_args.kwargs["station_id"], self.window._platform_stations[0]["id"])
        self.assertEqual(start.call_args.kwargs["test_case_id"], "REL-UPPER-001")
        self.assertEqual(self.window.platform_test_profile.currentData(), planned)

    def test_unknown_actual_bench_never_starts_using_planned_station(self) -> None:
        self._online_upper_sample()
        self.window.platform_station_id.setText("UNKNOWN")
        self.window.platform_case_code.addItem("REL-UPPER-001", "REL-UPPER-001")
        self.window.platform_case_code.setCurrentIndex(self.window.platform_case_code.count() - 1)
        self.window.platform_test_profile.addItem("Ready", {"ready": True, "bench_id": "RD-01", "sample_id": "RP1.3-UPPER-001"})
        self.window.platform_test_profile.setCurrentIndex(1)
        with mock.patch.object(self.window, "_run_rest") as run, mock.patch("factory_hmi.desktop.app.QMessageBox.warning") as warning:
            self.window._start_playback()
        run.assert_not_called()
        self.assertIn("有效工位", warning.call_args.args[2])

    def test_finished_csv_can_be_submitted_after_motor_disable_and_save(self) -> None:
        self.window.test_id.setProperty("record_id", "finished-record")
        snapshot = {"station": {"state": "connected", "motors_enabled": False}, "playback": {
            "test_id": "finished-record", "recording": {"finished": True, "filename": "finished.csv"}}}
        self.window._last_snapshot = snapshot
        self.window._render_aging_status(snapshot)
        self.assertFalse(self.window.submit_review_button.isEnabled())
        self.assertFalse(self.window.export_bundle_button.isEnabled())
        self.window._execution_history_received({"items": [
            {"test_id": "finished-record", "sync_state": "local_completed"},
        ]})
        self.window.execution_history_table.selectRow(0)
        self.assertTrue(self.window.submit_review_button.isEnabled())
        self.assertTrue(self.window.export_bundle_button.isEnabled())
        with mock.patch("factory_hmi.desktop.app.QFileDialog.getSaveFileName", return_value=("/tmp/mock-record.csv", "CSV")), mock.patch.object(self.window.client, "download_current_record", return_value="/tmp/mock-record.csv"), mock.patch.object(self.window, "_run_rest") as run:
            self.window._save_current_csv()
            run.call_args.args[2](run.call_args.args[1]())
            run.call_args.kwargs["on_finished"]()
        self.window._render_aging_status(snapshot)
        self.assertTrue(self.window.submit_review_button.isEnabled())

    def test_selected_history_can_be_submitted_without_current_playback_or_during_next_run(self) -> None:
        self.window._execution_history_received({"items": [{"test_id": "old-record", "sync_state": "local_completed"}]})
        self.window.execution_history_table.selectRow(0)
        for snapshot in ({"station": {"state": "disconnected"}},
                {"station": {"state": "running"}, "playback": {"test_id": "new-record", "recording": {"active": True, "finished": False}}}):
            with self.subTest(snapshot=snapshot):
                self.window._last_snapshot = snapshot
                self.window._render_aging_status(snapshot)
                self.assertTrue(self.window.submit_review_button.isEnabled())
        with mock.patch.object(self.window, "_run_rest") as run, mock.patch.object(self.window.client, "execution_summary") as summary:
            self.window._submit_execution()
            run.call_args.args[1]()
            summary.assert_called_once_with("old-record")
            self.window._update_execution_actions()
            self.assertFalse(self.window.submit_review_button.isEnabled())
            run.call_args.kwargs["on_finished"]()
            self.assertTrue(self.window.submit_review_button.isEnabled())

    def test_history_refresh_preserves_identity_and_does_not_resubmit_pending_record(self) -> None:
        rejected = {"test_id": "rejected-record", "sync_state": "rejected"}
        pending = {"test_id": "pending-record", "sync_state": "pending_review"}
        self.window._execution_history_received({"items": [rejected, pending]})
        self.window.execution_history_table.selectRow(0)
        self.assertTrue(self.window.submit_review_button.isEnabled())
        self.window._execution_history_received({"items": [pending, rejected]})
        self.assertEqual(self.window._selected_test_id(), "rejected-record")
        self.assertTrue(self.window.submit_review_button.isEnabled())
        self.window.execution_history_table.selectRow(0)
        self.assertFalse(self.window.submit_review_button.isEnabled())
        self.window._submission_review_finished()
        self.assertFalse(self.window.submit_review_button.isEnabled())

    def test_unfinished_current_record_has_no_submission_or_bundle_action(self) -> None:
        self.window.test_id.setProperty("record_id", "new-record")
        self.window._render_aging_status({"station": {"state": "running"}, "playback": {
            "test_id": "new-record", "recording": {"active": True, "finished": False}}})
        self.assertFalse(self.window.submit_review_button.isEnabled())
        self.assertFalse(self.window.export_bundle_button.isEnabled())

    def test_remote_code_is_displayed_but_actions_keep_local_record_id(self) -> None:
        local = "REL-SARM-001_2610101800_RP1.3-SARM-001_MP-01_" + "1" * 32
        official = "REL-SARM-001_2610101800_RP1.3-SARM-001_MP-01_E42"
        self.window.test_id.setProperty("record_id", local)
        self.window._execution_history_received({"items": [{
            "test_id": local, "execution_code": official,
            "execution_code_confirmed": True, "recording_scope": "platform",
            "sync_state": "uploaded",
        }]})
        self.assertEqual(self.window.execution_history_table.item(0, 0).text(), official)
        self.assertEqual(self.window.execution_history_table.item(0, 3).text(), "平台已接收")
        self.assertEqual(self.window.test_id.text(), official)
        self.window._platform_operator = "qa-operator"
        self.window.execution_history_table.selectRow(0)
        self.assertEqual(self.window._selected_test_id(), local)
        self.assertFalse(self.window.retry_upload_button.isEnabled())
        self.window.execution_history_table.clearSelection()
        self.window.execution_history_table.setCurrentCell(-1, -1)
        self.assertEqual(self.window._selected_test_id(), "")
        self.assertFalse(self.window.export_bundle_button.isEnabled())

    def test_retry_recoverable_failure_uses_selected_local_id(self) -> None:
        self.window._platform_operator = "qa-operator"
        self.window._execution_history_received({"items": [{
            "test_id": "local-id", "execution_code": "display-code",
            "sync_state": "sync_failed", "failure_kind": "network",
        }]})
        self.window.execution_history_table.selectRow(0)
        self.assertTrue(self.window.retry_upload_button.isEnabled())
        with mock.patch.object(self.window, "_run_rest") as run, mock.patch.object(
            self.window.client, "retry_execution"
        ) as retry:
            self.window.retry_upload_button.click()
            run.call_args.args[1]()
            retry.assert_called_once_with("local-id")

    def test_offline_ignores_stale_platform_profile_and_starts_locally(self) -> None:
        self.window._platform_operator = ""
        self.window.robot_id.setText("local-arm")
        self.window.platform_test_profile.addItem("Incomplete", {"ready": False, "missing": ["campaign_id"]})
        self.window.platform_test_profile.setCurrentIndex(1)
        with mock.patch.object(self.window, "_save_local_bench"), mock.patch.object(self.window, "_run_rest") as run, mock.patch("factory_hmi.desktop.app.QMessageBox.warning") as warning:
            self.window._start_playback()
            run.assert_called_once()
            warning.assert_not_called()

    def test_incomplete_selected_upload_profile_still_blocks_start(self) -> None:
        self._online_upper_sample()
        self.window._platform_operator = "qa-operator"
        self.window.robot_id.setText("RP1.3-UPPER-01")
        self.window.platform_test_profile.addItem("Incomplete", {"ready": False, "missing": ["campaign_id"]})
        self.window.platform_test_profile.setCurrentIndex(1)
        with mock.patch.object(self.window, "_run_rest") as run, mock.patch("factory_hmi.desktop.app.QMessageBox.warning") as warning:
            self.window._start_playback()
            run.assert_not_called()
            warning.assert_called_once()

    def test_platform_login_is_in_the_fixed_header(self) -> None:
        header = self.window.platform_login_button.parent()
        self.assertEqual(header.objectName(), "appHeader")
        self.assertIs(self.window.platform_username.parent(), header)
        self.assertIs(self.window.platform_password.parent(), header)
        self.assertIs(self.window.platform_station_id.parent(), header)
        self.window.show()
        self.assertFalse(self.window.platform_password.isVisible())
        self.assertTrue(self.window.platform_station_id.isVisible())
        self.window.account_button.click()
        self.app.processEvents()
        self.assertTrue(self.window.platform_login_button.isVisible())
        self.assertTrue(self.window.platform_password.isVisible())
        self.assertLessEqual(header.geometry().bottom(), self.window.emergency_warning.parent().y())
        self.window.platform_password.setText("discard on close")
        self.window.account_button.click()
        self.assertFalse(self.window.platform_password.isVisible())
        self.assertFalse(self.window.platform_password.text())

    def test_presence_label_and_logout_follow_actual_gateway_state(self) -> None:
        self.window._render_platform_presence({"operator": "qa-operator", "presence": {"online": True}})
        self.assertIn("监控在线", self.window.platform_identity_label.text())
        self.assertTrue(self.window.platform_logout_button.isEnabled())
        self.window._render_platform_presence({"operator": "qa-operator", "presence": {"online": False}})
        self.assertIn("重新登录", self.window.platform_identity_label.text())
        with mock.patch.object(self.window, "_run_rest") as run:
            self.window._platform_logout()
            self.assertEqual(run.call_args.args[1], self.window.client.platform_logout)
            run.call_args.args[2]({"result": {"operator": ""}})
        self.assertEqual(self.window._platform_operator, "")
        self.assertFalse(self.window.platform_logout_button.isEnabled())

    def test_primary_fault_and_critical_bus_diagnosis_are_visible(self) -> None:
        self.window._render_fault({"fault": {
            "message": "feedback stale 2.0s",
            "diagnoses": [
                {"severity": "warning", "suspected_component": "motor:2", "evidence": ["tracking error"]},
                {"severity": "critical", "suspected_component": "communication_bus:can0", "evidence": ["7 motors stale"]},
            ],
        }})
        text = self.window.global_fault.text()
        self.assertIn("feedback stale 2.0s", text)
        self.assertIn("communication_bus:can0", text)
        self.assertIn("7 motors stale", text)
        self.assertNotIn("疑似部件：motor:2", text)

    def test_fault_message_survives_missing_or_invalid_diagnoses(self) -> None:
        for diagnoses in (None, [], [None, "invalid"]):
            with self.subTest(diagnoses=diagnoses):
                self.window._render_fault({"fault": {"message": "driver failed", "diagnoses": diagnoses}})
                self.assertIn("driver failed", self.window.global_fault.text())
                self.assertNotIn("疑似部件：未知", self.window.global_fault.text())
                self.assertNotIn("证据：无", self.window.global_fault.text())
                self.assertNotIn("置信度：未知", self.window.global_fault.text())
                self.assertEqual(self.window.global_fault.objectName(), "faultBarError")

    def test_fault_banner_clears_after_fault_is_removed(self) -> None:
        self.window._render_fault({"fault": "fault"})
        self.window._render_fault({"fault": None})
        self.assertIn("全局故障：无", self.window.global_fault.text())
        self.assertEqual(self.window.global_fault.objectName(), "faultBarOk")

    def test_supported_resolutions_exceed_required_shell_minimums(self) -> None:
        minimum = self.window.minimumSize()
        for width, height in ((1600, 900), (1600, 1000), (1920, 1080)):
            with self.subTest(size=(width, height)):
                self.assertLessEqual(minimum.width(), width)
                self.assertLessEqual(minimum.height(), height)
        self.assertTrue(175 <= self.window.navigation.width() <= 200)
        self.assertEqual(self.window.centralWidget().layout().contentsMargins().top(), 0)
        self.assertEqual(self.window.tabs.minimumWidth(), 0)
        self.assertEqual(self.window.tabs.minimumHeight(), 0)

    def test_small_screen_keeps_account_safety_and_navigation_accessible(self):
        with mock.patch.object(self.window, "_run_rest"):
            self.window.show()
            self.window.account_button.click()
            self.window._set_status_stream_badge("● 实时连接断开（轮询降级）", "statusWarning")
            self.window.header_robot_label.setText("当前样机：" + "RP1.4-SAMPLE-" * 5)
            self.window._render_fault({"fault": "模拟故障"})
            for size in [(1280, 720), (1366, 768), (1600, 900)]:
                self.window.resize(*size)
                self.app.processEvents()
                for widget in (
                    self.window.emergency_warning, self.window.global_fault,
                    self.window.platform_login_button, self.window.platform_station_id,
                    self.window.account_button, self.window.software_update_button,
                    self.window.motor_firmware_button, self.window.connection_badge,
                    self.window.new_window_button, *self.window._nav_group.buttons(),
                ):
                    with self.subTest(size=size, widget=widget.objectName()):
                        self.assertTrue(widget.isVisible())
                        self.assertTrue(widget.visibleRegion().contains(widget.rect().center()))
                        self.assertTrue(self.window.rect().contains(widget.mapTo(self.window, widget.rect().bottomRight())))
            self.window.navigation.toggle.click()
            self.app.processEvents()
            self.assertLess(self.window.navigation.width(), 80)
            self.window._nav_buttons[1].click()
            self.assertEqual(self.window.tabs.currentIndex(), 1)
            self.assertEqual(self.window._nav_buttons[1].accessibleName(), "老化测试")
            self.window.navigation.toggle.click()
            self.assertEqual(self.window._nav_buttons[1].text(), "老化测试")
            self.assertTrue(self.window._nav_buttons[1].isChecked())

    def test_all_critical_controls_remain_in_their_page_hierarchy(self) -> None:
        controls = (
            (self.window.disconnect_button, 0),
            (self.window.disable_button, 1),
            (self.window.save_csv_button, 1),
            (self.window.next_run_button, 1),
            (self.window.manual_stop_button, 2),
            (self.window.manual_disable_button, 2),
        )
        for control, page_index in controls:
            with self.subTest(control=control.text()):
                ancestor = control.parentWidget()
                stack_page = self.window.tabs.widget(page_index)
                while ancestor is not None and ancestor is not stack_page:
                    ancestor = ancestor.parentWidget()
                self.assertIs(ancestor, stack_page)


if __name__ == "__main__":
    unittest.main()
