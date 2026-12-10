"""Synthetic per-SN incident reporting with real HTTP sessions, CSRF and PostgreSQL RLS."""
import os
from uuid import uuid4

import pytest
from sqlalchemy import text

from test_hmi_presence_integration import environment, signed_in

pytestmark = [pytest.mark.integration, pytest.mark.skipif(
    not os.getenv("HMI_TEST_ADMIN_URL"), reason="disposable migrated database required")]


def robot(db, owner, *, scenario="RND_TEST", bind=True):
    code = f"RP1.{int(uuid4().hex[:12], 16)}-SYS-001"
    return db.execute(text("""INSERT INTO test.asset
        (asset_code,asset_kind,creation_scenario,product_family,serial_number,created_by)
        VALUES (:code,'WHOLE_MACHINE',:scenario,'SYNTHETIC',:sn,
        (SELECT id FROM iam.app_user WHERE username=:owner)) RETURNING public_id"""),
        {"code": code, "scenario": scenario, "sn": code if bind else None, "owner": owner}).scalar_one()


def body(**overrides):
    return {"occurred_at": "2026-01-03T10:10:11+08:00", "kind": "FALL", "action": "转向",
            "station": "QA", "test_stopped": "YES", "description": "合成观察，向左侧摔倒，原因待查。",
            "evidence_note": "演示记录第 32 秒", **overrides}


def test_fall_without_finished_test_and_idempotent_retries(environment):
    engine, users = environment
    with engine.begin() as db:
        asset, other = robot(db, users["first"]), robot(db, users["first"])
        count = db.execute(text("SELECT count(*) FROM reliability.interruption")).scalar_one()
    path = f"/api/v1/assets/{asset}/fault-reports"
    key = {"Idempotency-Key": str(uuid4())}
    with signed_in(users["first"]) as api:
        assert api.get(path).json()["data"]["can_report"]
        original = api.post(path, json=body(), headers=key)
        assert original.status_code == 201, original.text
        receipt = original.json()["data"]
        assert receipt["reporter_name"] == users["first"] and receipt["execution_id"] is None
        assert api.post(path, json=body(), headers=key).json()["data"] == receipt
        assert api.post(path, json=body(description="Changed"), headers=key).status_code == 409
        assert api.post(path.replace(str(asset), str(other)), json=body(), headers=key).status_code == 409
        assert api.post(path, json=body(), headers={"Idempotency-Key": str(uuid4())}).status_code == 201
        first = api.get(path + "?limit=1").json()["data"]
        next_page = api.get(path + f"?before={first['next_cursor']}&limit=1").json()["data"]
        assert first["items"][0]["id"] != receipt["id"]
        assert next_page["items"] == [receipt] and next_page["next_cursor"] is None
        assert api.get(path.replace(str(asset), str(other))).json()["data"]["items"] == []
    with signed_in(users["admin"]) as api:
        assert len(api.get(path).json()["data"]["items"]) == 2
    with engine.connect() as db:
        assert db.execute(text("SELECT count(*) FROM reliability.interruption")).scalar_one() == count


def test_report_requires_valid_robot_permissions_time_and_csrf(environment):
    engine, users = environment
    with engine.begin() as db:
        owned = robot(db, users["first"])
        hidden = robot(db, users["second"])
        production = robot(db, users["first"], scenario="PRODUCTION")
        unbound = robot(db, users["first"], bind=False)
    path = lambda id: f"/api/v1/assets/{id}/fault-reports"
    key = {"Idempotency-Key":str(uuid4())}
    with signed_in(users["first"]) as api:
        for asset in hidden, production, unbound:
            assert api.get(path(asset)).status_code == 404
            assert api.post(path(asset), json=body(), headers=key).status_code == 404
        for invalid in [dict(occurred_at="2026-01-03T10:00:00"), dict(description="  "), dict(description="invalid\x00text"),
                        dict(execution_id=str(uuid4())), dict(reported_by=9)]:
            assert api.post(path(owned), json=body(**invalid), headers=key).status_code == 422
        assert api.post(path(owned), json=body()).status_code == 422
        del api.headers["X-CSRF-Token"]
        assert api.post(path(owned), json=body(), headers=key).status_code == 403
    with signed_in(users["viewer"]) as api:
        assert api.post(path(owned), json=body(), headers=key).status_code == 403


def test_native_upload_blocked_by_fall_visible_before_approval_and_link_after_review(environment):
    from test_monitor_recording_archive_integration import (
        whole_context, recording_fixture, encode_recording, import_recording, native_intake, upload, headers, review
    )
    engine, users = environment
    with signed_in(users["admin"]) as admin:
        ctx = whole_context(admin)
        root = f"/api/v1/assets/{ctx['asset_id']}"
        ctx2 = whole_context(admin)
        other = f"/api/v1/assets/{ctx2['asset_id']}"
        incident = admin.post(root+"/fault-reports", json=body(), headers={"Idempotency-Key":str(uuid4())})
        assert incident.status_code == 201, incident.text
        fault_id = incident.json()["data"]["id"]
        record, rows = recording_fixture()
        raw = encode_recording(record, rows)
        item = upload(admin, import_recording(admin, ctx, raw, record), raw)
        payload = native_intake(item, ctx, record)
        payload["verification"].update(verdict="blocked", notes=f"Synthetic fall {fault_id}", declared_exception_count=1)
        pending = admin.post(f"/api/v1/archives/{item['id']}/verify-and-submit", json=payload, headers=headers())
        assert pending.status_code == 200, pending.text
        page = admin.get(root+"/test-records")
        assert page.status_code == 200, page.text
        observed, = page.json()["data"]["items"]
        assert (observed["id"], observed["submission_status"], observed["verdict"], observed["declared_seconds"]) == (
            item["id"], "PENDING", "blocked", 1.5)
        assert admin.get(other+"/test-records").json()["data"]["items"] == []
        assert review(admin,{"id":pending.json()["data"]["submission_id"],"revision":1}).status_code == 200
        final = admin.get(f"/api/v1/archives/{item['id']}").json()["data"]
        assert fault_id in final["current_verification"]["notes"]
        assert admin.get(root+"/test-records").json()["data"]["items"][0]["submission_status"] == "APPROVED"
        linked = body(execution_id=final["execution_id"])
        assert admin.post(root+"/fault-reports", json=linked, headers={"Idempotency-Key":str(uuid4())}).status_code == 201
        assert admin.post(other+"/fault-reports", json=linked, headers={"Idempotency-Key":str(uuid4())}).status_code == 422
        with engine.connect() as db:
            assert db.execute(text("SELECT count(*) FROM reliability.interruption WHERE asset_id=(SELECT id FROM test.asset WHERE public_id=:asset)"),
                              {"asset":ctx["asset_id"]}).scalar_one() == 0
