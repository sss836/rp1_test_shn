"""Qt dashboard contract; use the desktop fixture with all hardware I/O disabled."""

import pytest
from test_motor_feedback_display import window  # noqa: F401

from factory_hmi.desktop.telemetry_plot import TelemetryPlot


def snapshot(stamp=30.0, *, run="a", progress=2.0):
    return {
        "timestamp_s": stamp,
        "station": {"state": "running", "backend_connected": True},
        "motors": [
            {
                "joint_name": "J1",
                "bus": "demo",
                "motor_id": 1,
                "timestamp_s": stamp,
                "feedback_age_s": 0.0,
                "motor_current_a": 7.12,
                "mos_temperature_c": 37.8,
                "error_id": 0,
                "position_rad": 0.2,
            }
        ],
        "playback": {
            "test_id": run,
            "options": {"duration_s": 4, "speed": 1},
            "progress": {
                "active_seconds": progress,
                "completed_cycles": 1,
                "fraction": 0.94,
            },
            "statistics": {
                "joints": [
                    {
                        "joint_name": "J1",
                        "motor_id": 1,
                        "temperature_rise_c": 5,
                        "temperature_peak_c": 42,
                        "sample_count": 15,
                        "error_samples": 1,
                    }
                ]
            },
        },
    }


def test_rp_live_and_statistics_keep_distinct_units(window):  # noqa: F811
    dashboard = window.aging_dashboard
    drive = window.drive_monitor
    drive.metric.setCurrentIndex(drive.metric.findData(22))
    window._render_snapshot(snapshot())
    assert drive.rows[0][22:] == ("7.120", "37.800")
    assert drive.rows[0][11] == drive.rows[0][14] == drive.rows[0][18] == "—"
    assert drive.plot.points[-1] == (30.0, 7.12)
    assert "7.120 A" in dashboard.live_values.text()
    assert (
        dashboard.progress.value() == 500
    )  # Total progress, not single-cycle fraction.
    assert dashboard.numbers[4][0].text() == "42.0 °C"
    assert dashboard.numbers[5][0].text() == "1"
    assert dashboard.tabs.checkedId() == 1
    drive.metric.setCurrentIndex(drive.metric.findData(23))
    assert list(drive.plot.points) == [(30.0, 37.8)]
    drive.metric.setCurrentIndex(drive.metric.findData(11))
    assert not drive.plot.points


@pytest.mark.parametrize("mode", ["offline", "failed", "expired", "local_expiry"])
def test_rp_stale_values_are_not_live(window, mode):  # noqa: F811
    drive = window.drive_monitor
    drive.metric.setCurrentIndex(drive.metric.findData(23))
    window._render_snapshot(snapshot())
    changed = snapshot(31.0)
    if mode == "offline":
        changed["station"]["backend_connected"] = False
    elif mode == "failed":
        changed["feedback_read_error"] = "simulated failure"
    elif mode == "expired":
        changed["motors"][0]["feedback_age_s"] = 0.3
    window._render_snapshot(changed, refresh_state=mode != "local_expiry")
    assert not drive.plot.points
    assert drive.values[22].text() == drive.values[23].text() == "—"
    assert window.aging_dashboard.live_values.isHidden()


def test_rp_live_pair_requires_unique_motor_across_buses(window):  # noqa: F811
    data = snapshot()
    data["motors"].append(dict(data["motors"][0], bus="demo1", motor_current_a=5))
    window._render_snapshot(data)
    assert window.aging_dashboard.live_values.isHidden()
    assert window.drive_monitor.values[22].text() == "7.120"
    window.motor_table.selectRow(1)
    assert window.drive_monitor.values[22].text() == "5.000"


def test_temp_history_is_not_inherited_and_tab_choice_is_stable(window):  # noqa: F811
    panel = window.aging_dashboard
    window._render_snapshot(snapshot())
    panel.switch(2)
    window._render_snapshot(snapshot(31, progress=3.0))
    assert panel.tabs.checkedId() == 2
    assert not window.disable_button.isHidden()
    assert len(panel.plot.points) == 2
    window._render_snapshot(snapshot(32, run="b", progress=1.0))
    assert list(panel.plot.points) == [(1.0, 5.0)]
    assert panel.tabs.checkedId() == 2
    window._render_aging_status({})
    assert not panel.plot.points


def test_local_trace_bound_duplicate_and_rollback(window):  # noqa: F811
    graph = TelemetryPlot(seconds=60, step=0.1)
    for i in range(20000):
        graph.observe("key", i / 100, 9)
    assert len(graph.points) <= 601
    assert graph.points[-1][0] - graph.points[0][0] <= 60
    graph.observe("key", 1, 5)
    graph.observe("key", 1, 3)
    assert list(graph.points) == [(1.0, 5.0)]
    graph.observe("other", 5, 20)
    assert list(graph.points) == [(5.0, 20.0)]
    graph.observe("other", 6, None)
    assert not graph.points


def test_channel_switch_keeps_stops_visible_and_draft_intact(window):  # noqa: F811
    cab = window.plc_page
    assert not cab.start_button.isEnabled()
    assert not cab.reset_button.isEnabled()
    assert not cab.apply_setpoints_button.isEnabled()
    assert not any(button.isEnabled() for button in cab.channel_buttons)
    data = {
        "driver": "mock",
        "communication_enabled": True,
        "communication_state": "LIVE",
        "stale": False,
        "phase": "RUNNING",
        "status": {
            "ProtocolVersion": 0x0102,
            "AnalogValidMask": 1,
            "Voltage": [24.5] * 4,
            "Current": [1.25] * 4,
            "Power": [30.625] * 4,
            "ChannelPermit": [True, True, False, False],
        },
    }
    cab._receive(data)
    assert cab.channel_measurements[0].text() == "24.50"
    assert cab.channel_current[0].text() == "1.25"
    assert cab.channel_power[1].text() == "—"
    cab.voltage_setpoint.setValue(22.5)
    assert cab._setpoint_dirty
    for tab in (1, 0):
        cab.sections.button(tab).click()
        assert cab.control_section.isHidden() == (tab == 1)
        assert cab.trend_section.isHidden() == (tab == 0)
        assert cab.stop_button.isVisibleTo(cab)
        assert cab.all_stop_button.isVisibleTo(cab)
        assert cab.stop_button.isEnabled() and cab.all_stop_button.isEnabled()
        assert cab.channel_buttons[0].isVisibleTo(cab)
        assert cab.voltage_setpoint.value() == 22.5
        assert cab._setpoint_dirty
    cab._receive({**data, "stale": True})
    assert cab.channel_measurements[0].text() == "—"
    assert cab.channel_current[0].text() == "—"
    assert cab.channel_power[0].text() == "—"
    assert cab.channel_permits[0].text() == "—"


def test_manual_connection_views_follow_original_status(window):  # noqa: F811
    item = window.motor_enable_label
    item.setText("使能\n失能待确认")
    item.setProperty("tone", "warning")
    assert item.value.text() == "失能待确认"
    assert item.value.property("tone") == "warning"
    item.setText("使能\n已失能 · 已逐台确认")
    assert item.value.text() == "已失能 · 已逐台确认"
    assert window.manual_command_timer.interval() == 40
