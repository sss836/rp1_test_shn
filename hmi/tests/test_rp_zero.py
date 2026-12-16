"""Never talk to CAN. Use an isolated station, simulated drives and a temporary ledger."""

from pathlib import Path
from uuid import uuid4

import pytest
from test_chain_gateway import (
    API,
    BUS,
    accepted,
    configure,
    gateway,  # noqa: F401
    refused,
    scan,
    select,
)
from test_rp_motor_backend import open_station  # noqa: F401

from factory_hmi.core.service import FactoryService


def command(rev, action="submit", indices=(0,), **extra):
    return {
        "revision": rev,
        "action": action,
        "request_id": uuid4().hex,
        "robot_id": "SIM-06",
        "indices": list(indices),
        "confirmed": action == "submit",
        "power_cycle_confirmed": action == "recheck",
    } | extra


@pytest.fixture
def station(tmp_path):
    svc = FactoryService(data_root=tmp_path)
    path = (
        Path(__file__).resolve().parents[1]
        / "scripts/config/left_short_arm_motors_rp.yaml"
    )
    try:
        svc.configure(
            config_path=str(path),
            limb="left_short_arm",
            backend="fake",
            bus_bindings=[BUS],
        )
        svc.can_connect()
        svc.discover_motors()
        yield svc
    finally:
        svc.close()


@pytest.mark.parametrize("gateway", [False, True], indirect=True)
def test_sparse_chain(gateway):  # noqa: F811
    client = gateway
    post = lambda d: client.post(API + "zero/rp", json=d)
    rev = configure(client, "RP")
    refused(post(command(rev)))
    assert scan(client, rev) == [2, 6]
    active = select(client, rev, 2, 6)
    refused(post(command(rev)))
    refused(post(command(active, indices=[1], confirmed=False)))
    refused(post(command(active, indices=[1, 1])))
    refused(post(command(active, indices=[1], force=True)))
    request = command(active, indices=[1])
    del request["robot_id"]
    result = accepted(post(request))["result"]
    assert [(r["motor_id"], r["phase"]) for r in result["rows"]] == [
        (6, "near_zero")
    ], result
    refused(post(request))
    refused(post(command(active, "recheck", [1], power_cycle_confirmed=False)))
    refused(post(command(active, "recheck", [1], robot_id="another")))
    assert result["robot_id"] == "" and all(not row["sn"] for row in result["history"])
    versions = result["pending_versions"]
    assert list(versions) == ["1"]
    refused(
        post(command(active, "recheck", [1], pending_versions={"1": versions["1"] - 1}))
    )
    result = accepted(post(command(active, "recheck", [1], pending_versions=versions)))[
        "result"
    ]
    assert result["rows"][0]["phase"] == "verified"
    assert result["history"][0]["payload"]["submit_id"] == request["request_id"]
    refused(post(request))


def test_batch(station):
    b = station.controller.backend
    rev = station._config_revision
    b.positions[:] = [0.25, 0.7, 0.4, 0.3, 0.65]
    result = station.rp_zero(command(rev, indices=[3, 0]))
    assert b.zeroed_indices == [0, 3]
    assert [r["before"] for r in result["rows"]] == [0.25, 0.3]
    assert all(r["phase"] == "near_zero" and r["after"] == 0 for r in result["rows"])
    with pytest.raises(RuntimeError, match="复核"):
        b.check_rp_zero_pending()
    with pytest.raises(RuntimeError, match="复核"):
        station.enable_motors(physical_estop_confirmed=True)
    assert b.connected and not b.motors_enabled
    station.disconnect()
    station.discover_motors()
    history = station.rp_zero(command(rev, "history"))["history"]
    assert len(history) == 6
    assert not station.rp_zero(command(rev, "history", robot_id="other"))["history"]
    station.rp_zero(command(rev, "recheck", [0, 3]))
    b.check_rp_zero_pending()
    assert b.zeroed_indices == [0, 3]


@pytest.mark.parametrize(
    "bad", ["stale", "fault", "speed", "moving", "enabled", "stop"]
)
def test_no_partial_preflight(station, bad, monkeypatch):
    c = station.controller
    b = c.backend
    if bad == "stale":
        b.set_stale(1)
    if bad == "fault":
        b.error_ids[1] = 127
    if bad == "speed":
        b.speeds[1] = 0.1
    if bad == "enabled":
        b._enabled = True
    if bad in ("moving", "stop"):
        query = b._query_rp_zero

        def hook(i):
            if i == 1:
                if bad == "moving":
                    b.positions[1] += 0.02
                else:
                    c._default_return_stop.set()
            query(i)

        monkeypatch.setattr(b, "_query_rp_zero", hook)
    with pytest.raises(RuntimeError):
        station.rp_zero(command(station._config_revision, indices=[0, 1]))
    b._enabled = False
    assert not b.zeroed_indices


@pytest.mark.parametrize(
    "failure", ["timeout", "negative", "exception", "late", "cancel"]
)
def test_no_retry(station, monkeypatch, failure):
    b = station.controller.backend
    b.positions[:] = 0.1

    def write(i):
        b.zeroed_indices.append(i)
        if failure == "exception":
            raise OSError("bus")
        if failure == "timeout":
            b.set_stale(i)
        if failure == "cancel":
            station.controller._default_return_stop.set()
        return failure != "negative"

    monkeypatch.setattr(b, "_submit_rp_zero", write)
    rev = station._config_revision
    result = station.rp_zero(command(rev, indices=[0, 1]))
    if failure == "late":
        assert [r["phase"] for r in result["rows"]] == ["repower"] * 2
    else:
        assert b.zeroed_indices == [0]
        assert [r["phase"] for r in result["rows"]] == ["uncertain", "skipped"]
    with pytest.raises(RuntimeError, match="复核"):
        station.rp_zero(command(rev))
    b.set_stale(0, False)
    assert station.rp_zero(command(rev, "recheck"))["rows"][0]["phase"] == "mismatch"
    with pytest.raises(RuntimeError, match="复核"):
        b.check_rp_zero_pending()


def test_native_adapter_with_mocked_sdk(station, open_station, monkeypatch):  # noqa: F811
    from dataclasses import replace

    c = station.controller
    real = open_station(
        [replace(e, interface="offline-a", zero_offset=0.25) for e in c.config.entries]
    )
    real.rp_journal = c.backend.rp_journal
    for m in real.motors:

        def feedback(d):
            d.emit()
            d.reply = (*d.reply[:2], 0.25 if d.inits else 0.75, 0.0, *d.reply[4:])

        m.refresh_hook = feedback

        def send(d=m):
            d.inits += 1
            return True

        m.set_motor_zero = send
    with monkeypatch.context() as patch:
        patch.setattr(c, "backend", real)
        patch.setattr(c, "config", replace(c.config, entries=real.entries))
        result = station.rp_zero(command(station._config_revision))
        r = result["rows"][0]
        assert (r["before"], r["after"], r["offset"], r["phase"]) == (
            0.5,
            0.0,
            0.25,
            "near_zero",
        )
        assert real.motors[0].inits == 1 and not real.motors[0].frames
        assert not any(m.inits for m in real.motors[1:])


def test_crash_between_send_and_receipt_requires_recheck(station, monkeypatch):
    backend = station.controller.backend

    def interrupted(i):
        backend.zeroed_indices.append(i)
        raise Interrupted()

    class Interrupted(BaseException):
        pass

    monkeypatch.setattr(backend, "_submit_rp_zero", interrupted)
    rev = station._config_revision
    with pytest.raises(Interrupted):
        station.rp_zero(command(rev, indices=[0, 1]))
    assert station.rp_zero(command(rev, "history"))["history"][0]["phase"] == "intent"
    with pytest.raises(RuntimeError, match="复核"):
        station.rp_zero(command(rev))
    assert backend.zeroed_indices == [0]
    assert not station.controller._motor_recovery_active.is_set()


def test_new_revision_and_restart_same_ledger(station, tmp_path):
    station.rp_zero(command(station._config_revision))
    station.disconnect()
    other = FactoryService(data_root=tmp_path / "second", report_root=tmp_path)
    path = (
        Path(__file__).resolve().parents[1]
        / "scripts/config/left_short_arm_motors_rp.yaml"
    )
    try:
        other.configure(
            config_path=str(path),
            limb="left_short_arm",
            backend="fake",
            bus_bindings=[BUS],
        )
        other.can_connect()
        other.discover_motors()
        with pytest.raises(RuntimeError, match="配置已变化"):
            other.rp_zero(command(station._config_revision, "recheck"))
        with pytest.raises(RuntimeError, match="复核"):
            other.controller.backend.check_rp_zero_pending()
        result = other.rp_zero(command(other._config_revision, "recheck"))
        assert result["rows"][0]["phase"] == "verified"
        assert not other.controller.backend.zeroed_indices
        other.controller.backend.check_rp_zero_pending()
    finally:
        other.close()


def test_wrong_brand_and_header(gateway):  # noqa: F811
    rev = configure(gateway, "LRO")
    scan(gateway, rev)
    active = select(gateway, rev, 2, 6)
    response = gateway.post(API + "zero/rp", json=command(active))
    refused(response)
    assert "RP" in response.text
    response = gateway.post(
        API + "zero/rp",
        json=command(active),
        headers={"X-RP1-Operator-Token": "invalid"},
    )
    assert response.status_code in (401, 403)


def test_stop_during_driver_wait_prevents_next_axis(station, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    b = station.controller.backend
    entered = Event()
    release = Event()

    def delay(i):
        b.zeroed_indices.append(i)
        entered.set()
        assert release.wait(2)
        return True

    monkeypatch.setattr(b, "_submit_rp_zero", delay)
    with ThreadPoolExecutor(2) as pool:
        cmd = pool.submit(
            station.rp_zero, command(station._config_revision, indices=[0, 1])
        )
        try:
            assert entered.wait(2)
            assert pool.submit(station.request_motion_stop).result(timeout=0.5)
        finally:
            release.set()
        result = cmd.result(timeout=2)
    assert [r["phase"] for r in result["rows"]] == ["uncertain", "skipped"]
    assert b.zeroed_indices == [0]


def test_snapshots_between_axes(station, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    backend = station.controller.backend
    entered = Event()
    release = Event()
    write = backend.rp_journal.append

    def block_between(*args):
        write(*args)
        if args[-1] == "near_zero":
            entered.set()
            assert release.wait(2)

    monkeypatch.setattr(backend.rp_journal, "append", block_between)
    with ThreadPoolExecutor(2) as pool:
        cmd = pool.submit(
            station.rp_zero, command(station._config_revision, indices=[0, 1])
        )
        try:
            assert entered.wait(2)
            snap = pool.submit(station.collect_display_snapshot).result(timeout=0.5)
            assert snap["station"]["motors_enabled"] is False
        finally:
            release.set()
        assert not cmd.result(timeout=2)["error"]
    assert backend.zeroed_indices == [0, 1]


def test_fixed_module_requires_one_assembly_identity(station):
    import sqlite3
    from contextlib import closing

    rev = station._config_revision
    read = command(rev, action="read")
    read.pop("robot_id")
    assert station.rp_zero(read)["rows"][0]["phase"] == "read"
    for action in ["submit", "recheck"]:
        with pytest.raises(ValueError, match="总成 SN"):
            station.rp_zero(command(rev, action, robot_id=" "))
    assert not station.controller.backend.zeroed_indices
    station.rp_zero(command(rev, indices=[0, 2, 4], robot_id="ARM-005"))
    with closing(sqlite3.connect(station.controller.backend.rp_journal.path)) as db:
        assert db.execute("SELECT DISTINCT sn,limb FROM events").fetchall() == [
            ("ARM-005", "left_short_arm")
        ]
    with pytest.raises(RuntimeError, match="待复核"):
        station.rp_zero(command(rev, "recheck", [2], robot_id="ARM-006"))


@pytest.mark.parametrize("gateway", [False, True], indirect=True)
def test_fixed_lro_identity_through_gateway(gateway):  # noqa: F811
    from test_chain_gateway import config

    body = {**config(), "limb": "left_arm", "config_path": "left_arm_motors.yaml"}
    del body["chain"]
    snap = accepted(gateway.post(API + "configure", json=body))["snapshot"]
    accepted(gateway.post(API + "can/connect"))
    accepted(gateway.post(API + "motors/discover"))
    identity = {
        "revision": snap["config_revision"],
        "robot_id": "LEFT-01",
        "request_id": uuid4().hex,
    }
    post = lambda d: gateway.post(API + "zero/all", json=d)
    refused(post({**identity, "revision": "old"}))
    refused(post({**identity, "robot_id": " "}))
    receipt = accepted(post(identity))["result"]
    assert receipt["assembly_sn"] == "LEFT-01" and len(receipt["zeroed"]) == 7
    refused(post(identity))
