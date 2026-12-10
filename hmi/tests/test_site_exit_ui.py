"""Exercise close recovery with no device traffic and a mocked launcher."""
import json
import os
from unittest.mock import Mock, patch

from PySide6.QtNetwork import QNetworkReply, QNetworkRequest
from PySide6.QtWidgets import QMessageBox

from factory_hmi.desktop.site_exit import site_exit_command
from test_protective_damping_ui import application, window


def managed(window, monkeypatch):
    window._new_window_fd = 3
    monkeypatch.setenv("RP1_HMI_LAUNCHER_PATH", "/opt/rp1-test-hmi/launch.py")
    window._last_snapshot = {"state": "closing", "lease": {"quarantined": True}}
    window._render_fault(window._last_snapshot)


def test_failed_window_close_exposes_local_recovery(window, monkeypatch):
    window._new_window_fd = 3
    monkeypatch.setenv("RP1_HMI_LAUNCHER_PATH", "/opt/rp1-test-hmi/launch.py")
    reply = Mock()
    reply.attribute.return_value = 409
    reply.error.return_value = QNetworkReply.NetworkError.ContentConflictError
    reply.readAll.return_value = json.dumps({"detail": "工位关闭失败：电机失能反馈未确认"}).encode()
    window._close_reply = reply
    with patch.object(window, "_finish_window_close") as finish:
        window._station_close_finished(reply)
    reply.attribute.assert_called_once_with(QNetworkRequest.Attribute.HttpStatusCodeAttribute)
    assert window._station_release_blocked and not window._close_verified
    assert not window.site_exit_button.isHidden() and window.site_exit_button.isEnabled()
    assert "释放未确认" in window._close_status.text()
    finish.assert_not_called()


def test_quarantine_explains_recovery_instead_of_repeating_disable(window, monkeypatch):
    managed(window, monkeypatch)
    with patch("factory_hmi.desktop.app.QMessageBox.warning") as warning, patch.object(window, "_run_rest") as run:
        window._software_disable()
        window._disconnect()
    run.assert_not_called()
    assert "现场隔离后退出上位机" in warning.call_args.args[2]


def test_isolated_exit_needs_explicit_confirmation_and_deduplicates(window, monkeypatch):
    managed(window, monkeypatch)
    command = ["stub-launcher", "stop", "--site-isolated"]
    with patch("factory_hmi.desktop.app.site_exit_command", return_value=command), \
            patch("factory_hmi.desktop.app.request_site_exit") as stop, \
            patch("factory_hmi.desktop.app.QMessageBox.warning", return_value=QMessageBox.StandardButton.Cancel) as confirm, \
            patch.object(window, "_run_rest") as run:
        window._confirm_site_exit()
        run.assert_not_called()
        stop.assert_not_called()
        assert "柜内、外部及独立供电" in confirm.call_args.args[2]
        confirm.return_value = QMessageBox.StandardButton.Yes
        window._confirm_site_exit()
        window._confirm_site_exit()
        run.assert_called_once()
        run.call_args.args[1]()
        stop.assert_called_once_with(command)
        assert window._site_exit_pending and not window.site_exit_button.isEnabled()
        run.call_args.kwargs["on_finished"]()
        assert window.site_exit_button.isEnabled()


def test_regular_close_remains_available_and_unmanaged_has_no_local_exit(window):
    window._last_snapshot = {"state": "closing", "lease": {"quarantined": True}}
    window._render_fault(window._last_snapshot)
    assert window.site_exit_button.isHidden()
    with patch.object(window, "_request_station_close") as close:
        window.closeEvent(Mock())
    close.assert_called_once()


def test_site_exit_command_is_bound_to_this_parent_gateway_and_window(tmp_path, monkeypatch):
    launch = tmp_path / "launch.py"
    launch.touch()
    state = tmp_path / "run/launcher.json"
    state.parent.mkdir()
    monkeypatch.setenv("RP1_HMI_STATE_ROOT", str(tmp_path))
    monkeypatch.setenv("RP1_HMI_LAUNCHER_PATH", str(launch))
    gateway = "http://127.0.0.1:8766"
    data = {"pid": os.getppid(), "desktop_pids": [os.getpid()], "start": "1234",
            "gateway": gateway, "site_isolated_stop": True}
    state.write_text(json.dumps(data))
    args = site_exit_command(gateway, True)
    assert args[-2:] == ["--expected-launcher", f"{os.getppid()}:1234"]
    assert site_exit_command(gateway, False) is None
    assert site_exit_command("http://127.0.0.1:8888", True) is None
    for override in ({"pid": os.getppid()+1}, {"desktop_pids": []}, {"site_isolated_stop": False}):
        state.write_text(json.dumps({**data, **override}))
        assert site_exit_command(gateway, True) is None
