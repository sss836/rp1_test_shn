"""Factory aging with real password sessions and disposable evidence storage."""
import os
from uuid import uuid4

import pytest
from argon2 import PasswordHasher
from fastapi.testclient import TestClient
from sqlalchemy import text

from app.core.config import get_settings
from app.main import app
from app.services.archive_storage import ArchiveStorage
from test_archives import archive_payload
from test_archives_integration import RAW, create, headers, submit, upload, verify
from test_factory_partition_integration import factory_review, stats
from test_hmi_presence_integration import PASSWORD, environment, heartbeat_payload, signed_in  # noqa: F401


pytestmark = [pytest.mark.integration, pytest.mark.skipif(
    not os.environ.get("HMI_TEST_ADMIN_URL"), reason="requires disposable PostgreSQL",
)]


def test_factory_operator_uses_only_factory_aging_permissions(environment):
    engine, users = environment
    assert engine.url.database.startswith("rp1_presence_aging")
    with engine.begin() as db:
        for username in ("sxy", "other-factory-test-operator"):
            user_id = db.execute(text("""
                INSERT INTO iam.app_user(username,display_name,role,principal_kind,must_change_password)
                VALUES (:name,:name,'FACTORY_VIEWER','HUMAN',false) RETURNING id
            """), {"name": username}).scalar_one()
            db.execute(text("INSERT INTO iam.user_credential(user_id,password_hash) VALUES (:id,:hash)"),
                       {"id": user_id, "hash": PasswordHasher().hash(PASSWORD)})
    with signed_in(users["admin"]) as admin, signed_in("sxy") as operator, signed_in("other-factory-test-operator") as other:
        with TestClient(app, client=("127.0.0.1", 50001)) as monitor:
            login = monitor.post("/api/v1/auth/login", headers={"X-RP1-System": "MFG"},
                                 json={"username": "sxy", "password": PASSWORD})
            assert login.status_code == 200, login.text
            assert monitor.cookies["rp1_mfg_client"] == "1"

        def create_station(code):
            result = admin.post("/api/v1/setup/stations", json={
                "site_code": "AGING-QA", "site_name": "Aging QA", "lab_code": "AGING-LAB",
                "lab_name": "Aging Lab", "station_code": code, "name": code,
                "station_type": "MODULE", "reason": "Synthetic permissions test",
            })
            assert result.status_code == 201, result.text
            return result.json()["data"]["id"]

        station_id = create_station("a8")
        outside_station = create_station("RD-AGING-QA")
        with engine.begin() as db:
            db.execute(text("""
                INSERT INTO integration.factory_station_scope(station_id,enabled,source,reason)
                SELECT id,true,'ADMIN','Synthetic permission check' FROM test.station WHERE public_id=:id
                ON CONFLICT(station_id) DO UPDATE SET enabled=true
            """), {"id": station_id})

        route = f"/api/v1/hmi/presence/{uuid4()}"
        idle = {**heartbeat_payload(), "bench_id": "A8", "runs": [{"session_key": "left", "state": "idle"}]}
        assert operator.get("/api/v1/hmi/samples").json()["data"] == []
        assert operator.get("/api/v1/setup/catalog").json()["data"] == []
        assert operator.get("/api/v1/setup/campaigns").json()["data"] == []
        assert operator.get("/api/v1/setup/stations").status_code == 403
        assert operator.get("/api/v1/dashboard/home").status_code == 403
        assert operator.put(route, json={**idle, "bench_id": "RD-AGING-QA"}).status_code == 403
        assert operator.put(route, json={**idle, "runs": heartbeat_payload()["runs"]}).status_code == 403
        result = operator.put(route, json=idle)
        assert result.status_code == 200, result.text
        assert operator.get("/api/v1/setup/options").json()["data"]["stations"][0]["id"] == station_id
        monitor = operator.get("/api/v1/factory/monitor")
        assert monitor.status_code == 200, monitor.text
        station = next(row for row in monitor.json()["data"]["items"] if row["station_id"] == station_id)
        assert station["connections"][0]["operator_name"] == "sxy"
        assert station["connections"][0]["online"] is True
        assert operator.post("/api/v1/archives", json=archive_payload(), headers=headers()).status_code == 403

        sn = "000aBc-A8"
        running = {**heartbeat_payload()["runs"][0], "data_domain": "FACTORY", "serial_number": sn}
        denied = operator.put(route, json={**idle, "sequence": 2, "runs": [{**running, "asset_id": str(uuid4())}]})
        assert denied.status_code == 403, denied.text
        result = operator.put(route, json={**idle, "sequence": 2, "runs": [running]})
        assert result.status_code == 200, result.text
        assert result.json()["data"]["executions"] == []
        payload = {**archive_payload(raw=RAW), "data_domain": "FACTORY", "station_label": "A8",
                   "serial_number": sn, "bench_id": "A8"}
        assert operator.post("/api/v1/archives", json={**payload, "bench_id": "RD-AGING-QA"}, headers=headers()).status_code == 403
        item = create(operator, payload)
        assert other.get(f"/api/v1/archives/{item['id']}").status_code == 404
        item = upload(operator, item)
        assert item["processing_state"] == "READY", item
        assert submit(operator, item).status_code == 422
        assert verify(operator, item, outside_station).status_code == 422
        result = verify(operator, item, station_id)
        assert result.status_code == 200, result.text
        verified = result.json()["data"]
        assert verified["factory_submission_ready"] is True
        key = uuid4().hex
        result = submit(operator, verified, key=key)
        assert result.status_code == 200, result.text
        pending = result.json()["data"]
        assert pending["submission_status"] == "PENDING"
        assert submit(operator, verified, key=key).json()["data"]["submission_id"] == pending["submission_id"]
        assert factory_review(operator, pending).status_code == 403
        assert factory_review(admin, pending).status_code == 422
        assert stats(admin, sn)["approved_count"] == 0
        samples = operator.get("/api/v1/hmi/samples")
        assert samples.status_code == 200, samples.text
        assert [sample["code"] for sample in samples.json()["data"]] == [sn]
        assert samples.json()["data"][0]["running"] is True
        evidence = ArchiveStorage(get_settings().archive_root).path(item["execution_uuid"], "raw.csv")
        assert evidence.read_bytes() == RAW
        assert operator.delete(route).status_code == 200
        assert operator.get("/api/v1/hmi/samples").json()["data"] == []
