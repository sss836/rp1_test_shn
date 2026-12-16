"""Offscreen desktop -> GatewayClient -> ASGI -> simulated CAN motors."""

import io
import os
import time
from urllib.parse import urlsplit

import pytest
from PySide6.QtWidgets import QApplication
from test_chain_gateway import gateway  # noqa: F401
from test_motor_feedback_display import window  # noqa: F401


@pytest.fixture
def bench(monkeypatch, request):
    host = request.getfixturevalue("window")
    api = request.getfixturevalue("gateway")
    page = host.chain_page
    client = page.client
    api.headers["X-RP1-Client-ID"] = client.client_id
    client.operator_token = api.headers["X-RP1-Operator-Token"]

    def fake_open(req, **kwargs):
        response = api.request(
            req.get_method(),
            urlsplit(req.full_url).path,
            headers=dict(req.header_items()),
            content=req.data,
        )
        assert response.status_code == 200, (req.full_url, response.text[:600])
        return io.BytesIO(response.content)

    def run(label, operation, success=None, **options):
        try:
            reply = operation()
            if success:
                success(reply)
        finally:
            if options.get("on_finished"):
                options["on_finished"]()

    monkeypatch.setattr(client, "_open", fake_open)
    monkeypatch.setattr(page, "_confirm", lambda *_: True)
    host.connection_badge.setText("离线模拟 · 未连接设备")
    host.resize(1600, 900)
    host.show()
    host.chain_nav_button.click()
    QApplication.processEvents()
    page.timer.stop()
    assert host.tabs.currentIndex() == 9 and page.isVisible()
    page.transport.setCurrentIndex(1)
    monkeypatch.setattr(host, "_run_rest", run)
    yield page
    page.shutdown()
    host.hide()


def shot(page, name):
    if root := os.environ.get("RP1_CHAIN_OFFSCREEN_OUTPUT"):
        QApplication.processEvents()
        page.host.grab().save(f"{root}/{name}.png")


@pytest.mark.parametrize("kind", ["LRO", "RP"])
def test_page_with_missing_motors(bench, kind):
    page = bench
    page.kind.setCurrentIndex(int(kind == "RP"))
    page._connect()
    assert page.info["scan_only"] and page.host._lease_enabled
    page._tick()
    assert set(page.online) == {2, 6}
    assert page.table.item(0, 2).text() == "未响应"
    assert not page.enable.isEnabled()
    page._check_online()
    assert page._selected() == [2, 6]
    shot(page, "scan-" + kind)
    page._select()
    assert page.info["ids"] == [2, 6]
    assert page.enable.isEnabled(), (page.snapshot["station"], page.snapshot["motors"])
    page._check_online()
    assert page.zero.isEnabled()
    page.checks[2].setChecked(False)
    assert page.params.isEnabled() == (kind == "LRO")
    if kind == "LRO":
        page._zero()
        assert "ID 6" in page.message.text()
    assert page.enable.isEnabled()
    page._enable()
    assert page.load.isEnabled()
    assert not page.move.isEnabled() and not page.zero.isEnabled()
    page._load()
    assert page.move.isEnabled()
    assert page.angles[6].isEnabled() and not page.angles[1].isEnabled()
    page.angles[6].setValue(0.2)
    shot(page, "group-" + kind)
    page._move()
    assert page.stop.isEnabled()
    page._stop()
    page._disable()
    assert page.enable.isEnabled()
    page._action("rescan", "返回扫描")
    page._tick()
    assert set(page.online) == {2, 6} and not page.targets_loaded
    page.measured_at = time.monotonic() - 10
    page.polling = True
    page._tick()
    assert not page.online and not page.join.isEnabled()
    page._disconnect()
    assert not page.info and page.open.isEnabled()


def test_zero_devices_do_not_allow_control(bench):
    bench.sim.clear()
    bench._connect()
    bench._tick()
    bench._check_online()
    assert bench._selected() == []
    assert not any(w.isEnabled() for w in [bench.zero, bench.params, bench.join, bench.move, bench.enable])
    bench._disconnect()


def test_reversed_motor_uses_signed_coordinates_and_rejects_missing_or_clamped_targets(bench):
    bench._connect()
    bench._tick()
    bench.checks[6].setChecked(True)
    bench.config[6]["sign"] = -1
    bench._select()
    bench._enable()
    snap = bench.snapshot
    row = dict(snap["motors"][0], position_rad=0.2, speed_rad_s=0.3)
    bench.update_snapshot(dict(snap, motors=[row], joint_positions_rad=[-0.2]))
    bench._load()
    assert bench.angles[6].value() == -11.46
    assert bench.table.item(5, 5).text() == "-17.19"
    for bad in ([], [None], [4.0], [float("nan")]):
        bench.update_snapshot(dict(snap, motors=[row], joint_positions_rad=bad))
        assert not bench.load.isEnabled() and not bench.move.isEnabled()
    bench._disable()
    bench._disconnect()


def test_zero_error_distinguishes_unknown_and_skipped(bench):
    bench._received(
        {"result": {"zeroed": [], "pending_reboot": [], "error": "待核实 ID [2]，未执行 ID [6]"}}
    )
    assert "待核实 ID [2]，未执行 ID [6]" in bench.message.text()


def test_no_duplicate_scan_and_ignore_reply_after_configuration_change(bench, monkeypatch):
    bench._connect()
    calls = []

    def schedule(*args, **kw):
        calls.append((args, kw))

    monkeypatch.setattr(bench.host, "_run_rest", schedule)
    bench._tick()
    bench._tick()
    assert len(calls) == 1
    args, kw = calls[0]
    bench.update_snapshot({"configured": False})
    args[2]({"result": [{"motor_id": 2, "online": True}]})
    kw["on_finished"]()
    assert not bench.online and not bench.polling
