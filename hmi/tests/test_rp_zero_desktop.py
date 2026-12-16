import os

from test_chain_gateway import gateway  # noqa: F401
from test_chain_page import bench  # noqa: F401
from test_motor_feedback_display import window  # noqa: F401
from test_rp_zero import station  # noqa: F401


def test_chain_dialog(bench, monkeypatch):  # noqa: F811
    page = bench
    page.host.robot_id.setText("SIM-006")
    page.kind.setCurrentIndex(1)
    page._connect()
    page._tick()
    page._check_online()
    page._select()
    page._check_online()
    page.checks[2].setChecked(False)
    page.zero.click()
    d = page.host._rp_zero_dialog
    assert d.selected() == [1]
    assert d.chain and not d.serial() and "SN" not in d.identity.text()
    assert d.table.item(1, 4).text() == "0.000°"
    assert not d.submit.isEnabled()
    d.safe.click()
    monkeypatch.setattr(d, "confirm", lambda *_: False)
    d.submit.click()
    assert not d.safe.isChecked() and not d.log.toPlainText()
    d.safe.click()
    monkeypatch.setattr(d, "confirm", lambda *_: True)
    d.submit.click()
    assert "待上电复核" in d.table.item(1, 8).text()
    assert not d.verify.isEnabled()
    assert len(d.log.toPlainText().splitlines()) == 1
    assert "can0#6" in d.log.toPlainText() and "can0#2" not in d.log.toPlainText()
    if root := os.environ.get("RP1_CHAIN_OFFSCREEN_OUTPUT"):
        d.grab().save(f"{root}/rp-zero-chain.png")
    d.repowered.click()
    d.verify.click()
    assert "上电复核通过" in d.table.item(1, 8).text()
    d.close()
    page._disconnect()


def test_module_dialog(station, window, monkeypatch):  # noqa: F811
    def run(label, operation, on_success, **options):
        on_success(operation())
        options["on_finished"]()

    monkeypatch.setattr(window, "_run_rest", run)
    monkeypatch.setattr(
        window.client, "rp_zero", lambda **d: {"result": station.rp_zero(d)}
    )
    window.robot_id.setText("SIM-ARM-01")
    station.controller.backend.positions[:] = [0.15, -0.2, 0.3, 0.2, 0.05]
    window._render_snapshot(station.snapshot())
    assert "RP" in window.zero_all_button.text()
    window._start_zero_for_motor(3, "joint")
    d = window._rp_zero_dialog
    assert d.selected() == [3]
    d.safe.click()
    d.checks[0].click()
    assert not d.submit.isEnabled()
    d.close()
    window._show_zero_dialog()
    d = window._rp_zero_dialog
    assert len(d.selected()) == 5
    assert "SIM-ARM-01" in d.identity.text() and not window.zero_dialog.isVisible()
    monkeypatch.setattr(d, "confirm", lambda *_: True)
    d.safe.click()
    d.submit.click()
    assert station.controller.backend.zeroed_indices == list(range(5))
    assert not d.submit.isEnabled()
    if root := os.environ.get("RP1_CHAIN_OFFSCREEN_OUTPUT"):
        d.grab().save(f"{root}/rp-zero.png")
    window.robot_id.setText("other")
    assert not d.log.toPlainText() and d.table.item(0, 8).text() == "—"
    d.close()


def test_preview_follows_family_and_limb(window):  # noqa: F811
    pick = lambda combo, key: combo.setCurrentIndex(combo.findData(key))
    pick(window.limb, "left_arm")
    pick(window.motor_family, "RP")
    window._show_zero_dialog()
    preview = window.zero_preview
    assert preview.isVisible() and preview.table.rowCount() == 5
    assert (
        not preview.all_button.isEnabled()
        and not preview.table.cellWidget(0, 6).isEnabled()
    )
    assert "左臂" in preview.title.text() and "RP" in preview.title.text()
    if root := os.environ.get("RP1_CHAIN_OFFSCREEN_OUTPUT"):
        preview.grab().save(f"{root}/zero-preview.png")
    pick(window.limb, "right_leg")
    assert preview.table.rowCount() == 6 and "右腿" in preview.title.text()
    pick(window.motor_family, "LRO")
    assert "LRO" in preview.title.text()
    assert not window.robot_id.text()
    preview.close()


def test_read_then_use_home_serial(station, window, monkeypatch):  # noqa: F811
    def run(label, op, ok, **options):
        ok(op())
        options["on_finished"]()

    monkeypatch.setattr(window, "_run_rest", run)
    monkeypatch.setattr(
        window.client, "rp_zero", lambda **d: {"result": station.rp_zero(d)}
    )
    window._render_snapshot(station.snapshot())
    window._show_zero_dialog()
    d = window._rp_zero_dialog
    assert d.read.isEnabled() and not d.safe.isEnabled()
    assert not d.chain and "未填写" in d.identity.text()
    window.robot_id.setText("LEFT-0002")
    assert d.safe.isEnabled() and "LEFT-0002" in d.identity.text()
    d.safe.click()
    monkeypatch.setattr(d, "confirm", lambda *_: True)
    d.submit.click()
    assert all("待上电复核" in d.table.item(row, 8).text() for row in range(5))
    assert station.controller.backend.zeroed_indices == list(range(5))
    d.close()


def test_chain_without_any_sn(bench, monkeypatch):  # noqa: F811
    bench.kind.setCurrentIndex(1)
    assert bench.host.robot_id.text() == ""
    bench._connect()
    bench._tick()
    bench._check_online()
    bench._select()
    bench._check_online()
    calls = []
    original = bench.host.client.rp_zero

    def capture(**data):
        calls.append(data)
        return original(**data)

    monkeypatch.setattr(bench.host.client, "rp_zero", capture)
    bench.zero.click()
    d = bench.host._rp_zero_dialog
    assert d.chain and "SN" not in d.identity.text() and "SN" not in d.repowered.text()
    d.safe.click()
    monkeypatch.setattr(d, "confirm", lambda *_: True)
    d.submit.click()
    assert len(d.pending_versions) == 2
    d.close()
    bench._action("rescan", "返回扫描")
    bench._tick()
    bench._check_online()
    bench._select()
    bench._check_online()
    bench.zero.click()
    d = bench.host._rp_zero_dialog
    assert len(d.pending_versions) == 2
    d.repowered.click()
    d.verify.click()
    assert not d.pending_versions
    assert all("robot_id" not in data for data in calls)
    assert all("复核通过" in d.table.item(i, 8).text() for i in range(2))
    d.close()
    bench._disconnect()


def test_lro_left_arm_uses_home_sn(tmp_path, window, monkeypatch):  # noqa: F811
    import sqlite3
    from contextlib import closing
    from pathlib import Path

    from PySide6.QtWidgets import QMessageBox
    from test_chain_gateway import BUS

    from factory_hmi.core.service import FactoryService

    svc = FactoryService(data_root=tmp_path)
    try:
        path = (
            Path(__file__).resolve().parents[1] / "scripts/config/left_arm_motors.yaml"
        )
        svc.configure(
            config_path=str(path), limb="left_arm", backend="fake", bus_bindings=[BUS]
        )
        svc.can_connect()
        svc.discover_motors()
        window._render_snapshot(svc.snapshot())
        window._show_zero_dialog()
        assert (
            window.zero_dialog.isVisible() and "LRO" in window.zero_dialog.windowTitle()
        )
        assert not getattr(window, "_rp_zero_dialog", None)
        window.robot_id.setText("LEFT-0004")

        def job(label, op, ok, **options):
            op()
            options["on_finished"]()

        monkeypatch.setattr(window, "_run_rest", job)
        monkeypatch.setattr(
            QMessageBox, "warning", lambda *_: QMessageBox.StandardButton.Yes
        )
        monkeypatch.setattr(window.client, "zero_motor", svc.zero_motor)
        window._start_zero_for_motor(0, "left")
        assert svc.controller.backend.zeroed_indices == [0]
        with closing(sqlite3.connect(tmp_path / "assembly-zero.sqlite3")) as db:
            assert db.execute(
                "select sn,limb,phase from events order by version"
            ).fetchall() == [
                ("LEFT-0004", "left_arm", "intent"),
                ("LEFT-0004", "left_arm", "result"),
            ]
        window.zero_dialog.close()
    finally:
        svc.close()


def exercise_arm(station, window, monkeypatch):  # noqa: F811
    def run(label, operation, on_success, **options):
        on_success(operation())
        options["on_finished"]()

    monkeypatch.setattr(window, "_run_rest", run)
    monkeypatch.setattr(
        window.client, "rp_zero", lambda **d: {"result": station.rp_zero(d)}
    )
    window.robot_id.setText("SIM-ARM-01")
    station.controller.backend.positions[:] = [0.1, 0.2, 0.3, -0.25, 0.05]
    window._render_snapshot(station.snapshot())
    window._show_zero_dialog()
    d = window._rp_zero_dialog
    assert not d.all_button.isEnabled()
    assert not any(btn.isEnabled() for btn in d.row_buttons.values())
    d.safe.click()
    assert d.all_button.isEnabled()
    assert d.table.item(0, 9).text() == "0"
    assert d.table.item(3, 4).text() == "-14.324°"
    return d


def test_direct_single_row_only(station, window, monkeypatch):  # noqa: F811
    d = exercise_arm(station, window, monkeypatch)
    requests = []
    monkeypatch.setattr(
        d, "confirm", lambda sn, targets: requests.append((sn, targets)) or True
    )
    if root := os.environ.get("RP1_CHAIN_OFFSCREEN_OUTPUT"):
        d.grab().save(f"{root}/rp-zero-ready.png")
    assert len(d.selected()) == 5
    d.row_buttons[3].click()
    assert station.controller.backend.zeroed_indices == [3]
    assert requests == [("SIM-ARM-01", [3])] and d.selected() == [3]
    assert (
        d.table.item(3, 5).text() == "-14.324°"
        and d.table.item(3, 6).text() == "0.000°"
    )
    assert not d.safe.isChecked()
    d.close()


def test_whole_arm_ignores_partial_selection(station, window, monkeypatch):  # noqa: F811
    d = exercise_arm(station, window, monkeypatch)
    for i in (0, 2, 3, 4):
        d.checks[i].setChecked(False)
    assert d.selected() == [1] and not d.safe.isChecked()
    d.safe.click()
    requests = []
    monkeypatch.setattr(
        d, "confirm", lambda sn, targets: requests.append(targets) or True
    )
    d.all_button.click()
    assert station.controller.backend.zeroed_indices == list(range(5))
    assert requests == [list(range(5))]
    assert all(d.table.item(i, 6).text() == "0.000°" for i in range(5))
    d.close()


def test_fault_disables_row_and_whole_arm(station, window, monkeypatch):  # noqa: F811
    d = exercise_arm(station, window, monkeypatch)
    station.controller.backend.error_ids[2] = 64
    window._render_snapshot(station.snapshot())
    assert d.table.item(2, 9).text() == "64"
    assert d.row_buttons[0].isEnabled() and not d.row_buttons[2].isEnabled()
    assert not d.all_button.isEnabled()
    d.update_live(station.snapshot(), 1.0)
    assert not any(b.isEnabled() for b in d.row_buttons.values())
    assert d.table.item(1, 4).text() == "—"
    assert not station.controller.backend.zeroed_indices
    d.close()


def test_expired_snapshot_does_not_rearm_after_reopening(station, window, monkeypatch):  # noqa: F811
    d = exercise_arm(station, window, monkeypatch)
    d.close()
    window._telemetry_received_at -= 2
    window._show_zero_dialog()
    d = window._rp_zero_dialog
    assert not d.live_ids and not d.safe.isEnabled()
    window._render_snapshot(station.snapshot())
    assert d.safe.isEnabled() and not d.safe.isChecked()
    d.close()


def test_whole_leg_uses_six_configured_axes(tmp_path, window, monkeypatch):  # noqa: F811
    from pathlib import Path

    from test_chain_gateway import BUS

    from factory_hmi.core.service import FactoryService

    leg = FactoryService(data_root=tmp_path)
    try:
        path = (
            Path(__file__).resolve().parents[1]
            / "scripts/config/right_leg_motors_rp.yaml"
        )
        leg.configure(
            config_path=str(path), limb="right_leg", backend="fake", bus_bindings=[BUS]
        )
        leg.can_connect()
        leg.discover_motors()

        def run(label, operation, success, **options):
            success(operation())
            options["on_finished"]()

        monkeypatch.setattr(window, "_run_rest", run)
        monkeypatch.setattr(
            window.client, "rp_zero", lambda **d: {"result": leg.rp_zero(d)}
        )
        window.robot_id.setText("SIM-LEG-01")
        window._render_snapshot(leg.snapshot())
        window._show_zero_dialog()
        d = window._rp_zero_dialog
        assert "右腿" in d.identity.text() and len(d.row_buttons) == 6
        monkeypatch.setattr(d, "confirm", lambda *_: True)
        d.safe.click()
        if root := os.environ.get("RP1_CHAIN_OFFSCREEN_OUTPUT"):
            d.grab().save(f"{root}/rp-zero-leg.png")
        d.all_button.click()
        assert leg.controller.backend.zeroed_indices == list(range(6))
        d.repowered.click()
        d.verify.click()
        assert all(d.table.item(i, 8).text() == "上电复核通过" for i in range(6))
        d.close()
    finally:
        leg.close()
