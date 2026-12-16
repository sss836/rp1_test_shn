"""Test the motor-chain API through real ASGI and the optional station process.

All motors are in-memory fakes. The shared tests/conftest.py fixture supplies
the mock PLC. No physical CAN or platform connection is permitted here.
"""

import os
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from factory_hmi.gateway.app import create_app

OWNER = "chain-fake-window"
API = "/api/v1/"
BUS = {
    "index": 0,
    "interface": "can0",
    "mode": "canfd",
    "bitrate": 1_000_000,
    "dbitrate": 5_000_000,
}


def config(kind="LRO", ids=(2, 6)):
    return {
        "limb": "motor_chain",
        "config_path": "motor_chain",
        "backend": "fake",
        "bus_bindings": [BUS],
        "chain": {"motor_type": kind, "simulated_ids": list(ids)},
    }


def motor(address):
    return {
        "motor_id": address,
        "motor_model": 1,
        "kp": 20.0,
        "kd": 1.0,
        "zero_offset": 0.0,
        "sign": -1 if address == 2 else 1,
    }


def accepted(response):
    assert response.status_code == 200, response.text[:800]
    data = response.json()
    assert data["ok"] is True
    return data


def refused(response):
    assert response.status_code in (403, 409, 422), response.text[:800]


def action(client, revision, name, **fields):
    return client.post(
        API + "motor-chain", json={"action": name, "revision": revision, **fields}
    )


@pytest.fixture
def gateway(tmp_path, monkeypatch, request):
    token = uuid4().hex
    monkeypatch.setenv("RP1_FACTORY_CAN_DISABLED", "1")
    monkeypatch.setenv("RP1_FACTORY_PLATFORM_URL", "")
    monkeypatch.setenv(
        "RP1_FACTORY_ALLOWED_CONFIG_ROOT",
        str(Path(__file__).resolve().parents[1] / "scripts/config"),
    )
    monkeypatch.setenv("RP1_FACTORY_OPERATOR_TOKEN", token)
    monkeypatch.setenv("RP1_HMI_STATE_ROOT", str(tmp_path / "home"))
    monkeypatch.delenv("RP1_FACTORY_SHUTDOWN_TOKEN", raising=False)
    monkeypatch.delenv("RP1_HMI_UPDATE_MONITOR_ONLY", raising=False)
    isolated = getattr(request, "param", False)
    app = create_app(data_root=tmp_path / "state", isolate_stations=isolated)
    headers = {"X-RP1-Client-ID": OWNER, "X-RP1-Operator-Token": token}
    with TestClient(app, headers=headers, raise_server_exceptions=False) as client:
        yield client


def configure(client, kind="LRO", ids=(2, 6), *, connect=True):
    snapshot = accepted(client.post(API + "configure", json=config(kind, ids)))[
        "snapshot"
    ]
    assert snapshot["station"]["limb"] == "motor_chain"
    assert snapshot["chain"]["scan_only"] is True
    assert not snapshot["station"]["motors_enabled"]
    client.headers["X-RP1-Lease-Generation"] = str(snapshot["lease"]["generation"])
    hub = client.app.state.runtime
    if hub.isolate_stations:
        worker = hub.session(OWNER, create=False)._process
        assert worker.pid != os.getpid()
    if connect:
        accepted(client.post(API + "can/connect"))
    return snapshot["config_revision"]


def scan(client, revision):
    payload = accepted(action(client, revision, "scan"))
    assert "snapshot" not in payload
    rows = payload["result"]
    assert [row["motor_id"] for row in rows] == list(range(1, 8))
    assert all(row["pos_deg"] is None for row in rows if not row["online"])
    return [row["motor_id"] for row in rows if row["online"]]


def select(client, revision, *ids):
    snapshot = accepted(
        action(client, revision, "select", rows=[motor(i) for i in ids])
    )["snapshot"]
    assert snapshot["chain"]["scan_only"] is False
    assert snapshot["chain"]["ids"] == list(ids)
    assert [m["motor_id"] for m in snapshot["configured_motors"]] == list(ids)
    assert snapshot["station"]["motors_discovered"]
    assert not snapshot["station"]["motors_enabled"]
    assert revision != snapshot["config_revision"]
    return snapshot["config_revision"]


@pytest.mark.parametrize(
    "gateway", [False, True], indirect=True, ids=["in_process", "worker"]
)
@pytest.mark.parametrize("kind", ["LRO", "RP"])
def test_scan_select_move_stop_zero_and_rescan(gateway, kind):
    revision = configure(gateway, kind)
    assert scan(gateway, revision) == [2, 6]
    active = select(gateway, revision, 2, 6)
    refused(action(gateway, revision, "enable", confirmed=True))
    refused(action(gateway, active, "enable", confirmed=False))
    enabled = accepted(action(gateway, active, "enable", confirmed=True))
    assert enabled["snapshot"]["station"]["motors_enabled"]
    moved = accepted(
        action(
            gateway,
            active,
            "move",
            ids=[2, 6],
            targets_deg=[0.1, -0.2],
            speed_deg_s=5.0,
        )
    )
    assert moved["snapshot"]["station"]["manual_control_active"]
    refused(action(gateway, active, "rescan"))
    refused(action(gateway, active, "zero", ids=[6], confirmed=True))
    accepted(gateway.post(API + "manual/stop"))
    disabled = accepted(gateway.post(API + "motors/disable"))["snapshot"]
    assert not disabled["station"]["motors_enabled"]
    refused(action(gateway, active, "zero", ids=[6], confirmed=False))
    refused(action(gateway, active, "zero", ids=[4], confirmed=True))
    zero = action(gateway, active, "zero", ids=[6], confirmed=True)
    if kind == "LRO":
        records = accepted(zero)["result"]["zeroed"]
        assert [(m["index"], m["motor_id"]) for m in records] == [(1, 6)]
    else:
        refused(zero)
        assert "RP" in zero.text
    probe = accepted(action(gateway, active, "rescan"))["snapshot"]
    assert probe["chain"]["scan_only"] is True
    assert probe["config_revision"] not in (active, revision)
    assert scan(gateway, probe["config_revision"]) == [2, 6]
    single = select(gateway, probe["config_revision"], 6)
    accepted(gateway.post(API + "playback/disable"))
    seen = accepted(action(gateway, single, "discover"))["snapshot"]
    assert seen["chain"]["ids"] == [6]
    assert seen["station"]["motors_discovered"]
    assert not seen["station"]["motors_enabled"]


def test_requires_live_can_before_read(gateway):
    revision = configure(gateway, connect=False)
    changed = {"bus_bindings": [{**BUS, "interface": "can1"}]}
    refused(gateway.post(API + "can/connect", json=changed))
    refused(action(gateway, revision, "scan"))
    refused(action(gateway, revision, "select", rows=[motor(2)]))


def test_reject_empty_offline_duplicate_and_invalid_selections(gateway):
    revision = configure(gateway)
    assert scan(gateway, revision) == [2, 6]
    for rows in (
        [],
        [motor(1)],
        [motor(2), motor(3)],
        [motor(2)] * 2,
        [motor(6), motor(2)],
        [motor(True)],
        [{**motor(2), "motor_model": 9}],
        [{**motor(2), "motor_type": "RP"}],
    ):
        refused(action(gateway, revision, "select", rows=rows))
    assert scan(gateway, revision) == [2, 6]
    select(gateway, revision, 2)


def test_scan_only_never_accepts_control_including_regular_module_routes(gateway):
    revision = configure(gateway)
    assert scan(gateway, revision) == [2, 6]
    for name in ("enable", "move", "zero", "discover"):
        refused(action(gateway, revision, name, confirmed=True, ids=[2]))
    for path, body in (
        ("motors/discover", None),
        ("connect", None),
        ("motor-versions/refresh", None),
        ("motors/reset-fault", None),
        ("motors/enable", {"physical_estop_confirmed": True}),
        ("manual/move", {"targets_deg": [0.0] * 7, "speed_deg_s": 1.0}),
        ("zero/prepare", {"motor_index": 1}),
        ("zero/motor", {"motor_index": 1}),
        ("zero/all", None),
        ("arm", None),
        ("playback/reset", None),
    ):
        refused(gateway.post(API + path, json=body))
        assert scan(gateway, revision) == [2, 6], path


@pytest.mark.parametrize(
    "gateway", [False, True], indirect=True, ids=["in_process", "worker"]
)
def test_wrong_owner_token_or_stale_configuration_cannot_select(gateway):
    revision = configure(gateway)
    body = {"action": "select", "revision": revision, "rows": [motor(2)]}
    unauthorized = gateway.post(
        API + "motor-chain", json=body, headers={"X-RP1-Operator-Token": "wrong"}
    )
    assert unauthorized.status_code == 401
    other = {"X-RP1-Client-ID": "different-window"}
    refused(gateway.post(API + "motor-chain", json=body, headers=other))
    refused(gateway.post(API + "configure", json=config(), headers=other))
    refused(action(gateway, "stale", "select", rows=[motor(2)]))
    assert scan(gateway, revision) == [2, 6]


def test_unselected_or_reordered_ids_and_bad_targets_cannot_move(gateway):
    probe = configure(gateway)
    assert scan(gateway, probe) == [2, 6]
    active = select(gateway, probe, 2, 6)
    refused(action(gateway, active, "move", ids=[2, 6], targets_deg=[0.1, 0.0]))
    accepted(action(gateway, active, "enable", confirmed=True))
    for ids, targets, speed in (
        ([6, 2], [0, 0], 5),
        ([2, 5], [0, 0], 5),
        ([2], [0], 5),
        ([2, 6], [0], 5),
        ([2, 6], [181, 0], 5),
        ([2, 6], [0, 0], 31),
    ):
        refused(
            action(
                gateway, active, "move", ids=ids, targets_deg=targets, speed_deg_s=speed
            )
        )
    accepted(gateway.post(API + "motors/disable"))


def test_chain_schema_does_not_admit_another_config_path_or_second_bus(gateway):
    for changes in (
        {"bus_bindings": [BUS, BUS]},
        {"config_path": "left_arm_motors.yaml"},
        {"limb": "left_arm"},
        {"motor_overrides": []},
        {"chain": None},
        {"chain": {"motor_type": "DM"}},
        {"chain": {"motor_type": "RP", "simulated_ids": [True]}},
    ):
        response = gateway.post(API + "configure", json={**config(), **changes})
        assert response.status_code == 422, response.text[:500]


@pytest.mark.parametrize("gateway", [True], indirect=True, ids=["worker"])
@pytest.mark.parametrize("kind", ["LRO", "RP"])
def test_maintenance_exposes_only_the_selected_supported_motors(gateway, kind):
    paths = ("motor-maintenance", "motor-parameters")
    revision = configure(gateway, kind)
    assert scan(gateway, revision) == [2, 6]
    for path in paths:
        refused(gateway.get(API + path, params={"local": "true"}))
    active = select(gateway, revision, 6)
    for path in paths:
        response = gateway.get(API + path, params={"local": "true"})
        if kind == "RP":
            refused(response)
            assert "LRO" in response.text
        else:
            status = accepted(response)["result"]
            assert not status["write_authorized"]
            assert [(row["index"], row["motor_id"]) for row in status["targets"]] == [
                (0, 6)
            ]
    accepted(action(gateway, active, "rescan"))
    for path in paths:
        refused(gateway.get(API + path, params={"local": "true"}))


def test_no_simulated_responses_means_no_selection(gateway):
    revision = configure(gateway, ids=())
    assert scan(gateway, revision) == []
    refused(action(gateway, revision, "select", rows=[motor(2)]))


def test_regular_arm_cannot_become_chain_via_action(gateway):
    body = {**config(), "limb": "left_arm", "config_path": "left_arm_motors.yaml"}
    del body["chain"]
    snapshot = accepted(gateway.post(API + "configure", json=body))["snapshot"]
    assert "chain" not in snapshot
    accepted(gateway.post(API + "can/connect"))
    refused(action(gateway, snapshot["config_revision"], "scan"))
    refused(action(gateway, snapshot["config_revision"], "select", rows=[motor(2)]))
    regular = accepted(gateway.post(API + "motors/discover"))["snapshot"]
    assert regular["station"]["limb"] == "left_arm"
    assert regular["config_revision"] == snapshot["config_revision"]


@pytest.mark.parametrize(
    "path, body",
    [
        ("connect", None),
        ("motors/reset-fault", None),
        ("zero/all", None),
        ("zero/motor", {"motor_index": 0}),
        ("motors/enable", {"physical_estop_confirmed": True}),
        ("manual/move", {"targets_deg": [0.1], "speed_deg_s": 1.0}),
    ],
)
def test_selected_group_rejects_legacy_commands_without_chain_confirmation(
    gateway, path, body
):
    revision = configure(gateway)
    active = select(gateway, revision, 6)
    if path == "manual/move":
        accepted(action(gateway, active, "enable", confirmed=True))
    try:
        refused(gateway.post(API + path, json=body))
    finally:
        accepted(gateway.post(API + "motors/disable"))


def test_stop_disconnect_and_reconfigure_cannot_reuse_scan(gateway):
    probe = configure(gateway)
    assert scan(gateway, probe) == [2, 6]
    accepted(gateway.post(API + "motors/disable"))
    assert scan(gateway, probe) == [2, 6]
    accepted(gateway.post(API + "disconnect"))
    refused(action(gateway, probe, "select", rows=[motor(2)]))
    refused(gateway.post(API + "configure", json=config("RP", (3,))))
    accepted(gateway.post(API + "configuration/clear"))
    current = configure(gateway, "RP", ids=(3,))
    assert current != probe
    refused(action(gateway, probe, "scan"))
    assert scan(gateway, current) == [3]
    refused(action(gateway, current, "select", rows=[motor(6)]))
    select(gateway, current, 3)


def test_full_seven_slot_group_and_strict_confirmation(gateway):
    ids = list(range(1, 8))
    probe = configure(gateway, ids=ids)
    assert scan(gateway, probe) == ids
    active = select(gateway, probe, *ids)
    for confirmed in ("true", "false", 1):
        response = action(gateway, active, "enable", confirmed=confirmed)
        assert response.status_code == 422
    refused(action(gateway, probe, "zero", confirmed=True, ids=[1]))
    for selection in ([], [1, 1], [3, 2], [8], [True]):
        refused(action(gateway, active, "zero", confirmed=True, ids=selection))
    assert not accepted(action(gateway, active, "rescan"))["snapshot"]["station"][
        "motors_enabled"
    ]
