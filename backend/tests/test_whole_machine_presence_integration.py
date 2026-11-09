"""Session, RLS and display-only presence through the real routes on disposable PostgreSQL."""
from datetime import datetime, timedelta, timezone
import os
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import text

from app.main import app
from test_hmi_presence_integration import environment, signed_in


pytestmark = [pytest.mark.integration, pytest.mark.skipif(
    not os.environ.get("HMI_TEST_ADMIN_URL"), reason="isolated migrated database required")]

ROBOTS = "/api/v1/whole-machine/robots"


def put(client, installation, *robots, station="Synthetic whole-machine station"):
    return client.put(f"/api/v1/whole-machine/presence/{installation}",
                      json={"station_name": station, "robots": list(robots)})


def view(client, **params):
    response = client.get(ROBOTS, params=params)
    assert response.status_code == 200, response.text
    return response.json()["data"]


def card(client, source_id, **params):
    return next(item for item in view(client, **params)["items"] if item["source_id"] == source_id)


def asset_card(client, asset_id):
    (item,) = [item for item in view(client, include_registered=True)["items"] if item["asset_id"] == asset_id]
    return item


def robot(robot_id="robot-a", **fields):
    return {"robot_id": robot_id, "online": True, **fields}


def run(**fields):
    return {"name": "Synthetic read-only observation", "started_at": datetime.now(timezone.utc).isoformat(), **fields}


def setup(client, path, **fields):
    response = client.post("/api/v1/setup/" + path, json={"reason": "Synthetic whole-machine display regression", **fields})
    assert response.status_code == 201, response.text
    return response.json()["data"]


def sample(client, part="SYS", **fields):
    values = {"asset_code": f"RP93.{int(uuid4().hex[:8],16)}-{part}-001", "auto_number": False,
              "creation_scenario": "RND_TEST", "serial_number": "SN-" + uuid4().hex, "model": "24轴"}
    return setup(client, "assets", **(values | fields))


def formal_counts(engine):
    with engine.connect() as db:
        return [db.execute(text(f"SELECT count(*) FROM {table}")).scalar_one() for table in (
            "test.test_execution", "test.runtime_interval", "reliability.exposure_assessment",
            "integration.data_submission", "integration.data_submission_review",
            "integration.execution_archive", "integration.robot_result_archive", "integration.hmi_presence")]


def test_real_login_source_replacement_account_scope_and_no_formal_writes(environment):
    engine, users = environment
    before = formal_counts(engine)
    installation = uuid4()
    with signed_in(users["first"]) as first, signed_in(users["second"]) as second, \
            signed_in(users["admin"]) as admin, signed_in(users["viewer"]) as viewer:
        sent = put(first, installation, robot(run=run()), robot("robot-b", online=False))
        assert sent.status_code == 200, sent.text
        source = sent.json()["data"]["source_id"]
        limited = view(first, limit=1)
        assert limited["truncated"] and limited["offline_after_seconds"] == 45
        assert limited["items"][0]["online"] and limited["items"][0]["run"]["name"] == run()["name"]
        assert limited["items"][0]["asset_id"] is None and limited["items"][0]["cases"] == []
        combined = view(first, limit=1, include_registered=True)["items"][0]
        assert combined == {**limited["items"][0], "asset_code": None, "asset_name": None}
        assert view(second)["items"] == view(viewer)["items"] == []
        assert sum(item["source_id"] == source for item in view(admin)["items"]) == 2
        assert put(viewer, installation, robot()).status_code == 403
        other = put(second, installation, robot("private-robot"))
        assert other.status_code == 200 and other.json()["data"]["source_id"] != source
        offline = put(first, installation, robot(online=False, run=run()))
        assert offline.status_code == 200 and offline.json()["data"]["source_id"] == source
        items = view(first)["items"]
        assert len(items) == 1 and items[0]["source_id"] == source
        assert not items[0]["online"] and items[0]["run"] is None
        assert [item["robot_id"] for item in view(second)["items"]] == ["private-robot"]
        assert put(first, installation).status_code == 200
        assert view(first)["items"] == []
        assert card(admin, other.json()["data"]["source_id"])["robot_id"] == "private-robot"
    assert formal_counts(engine) == before


def test_server_lease_and_revoked_report_session_hide_current_run(environment):
    engine, users = environment
    installation = uuid4()
    with signed_in(users["first"]) as owner, signed_in(users["admin"]) as admin:
        response = put(owner, installation, robot(run=run()))
        assert response.status_code == 200, response.text
        source = response.json()["data"]["source_id"]
        with engine.begin() as db:
            db.execute(text("UPDATE integration.whole_machine_presence SET last_seen_at=clock_timestamp()-interval '46 seconds' WHERE public_id=:id"), {"id": source})
        expired = card(admin, source)
        assert not expired["online"] and expired["run"] is None
        assert put(owner, installation, robot(run=run())).status_code == 200
        assert card(admin, source)["online"]
        assert owner.post("/api/v1/auth/logout").status_code == 204
        revoked = card(admin, source)
        assert not revoked["online"] and revoked["run"] is None


def test_requires_human_session_and_checks_published_case_without_plan(environment):
    _, users = environment
    installation = uuid4()
    with TestClient(app) as anonymous:
        assert anonymous.get(ROBOTS).status_code == 401
        assert put(anonymous, installation, robot()).status_code == 401
    with signed_in(users["first"]) as owner:
        csrf = owner.headers.pop("X-CSRF-Token")
        assert put(owner, installation, robot()).status_code == 403
        owner.headers["X-CSRF-Token"] = csrf
        catalog = owner.get("/api/v1/setup/catalog").json()["data"]
        whole = next(row["code"] for row in catalog if row["asset_kind"] == "WHOLE_MACHINE" and row["enabled"] and row["version_id"])
        module = next(row["code"] for row in catalog if row["asset_kind"] == "MODULE" and row["enabled"] and row["version_id"])
        assert put(owner, installation, robot(run=run(case_code=whole))).status_code == 200
        accepted = view(owner)["items"][0]
        assert accepted["run"]["case_code"] == whole and accepted["cases"] == []
        for invalid in (run(case_code=module), run(case_code="UNKNOWN-CASE"),
                        run(started_at=(datetime.now(timezone.utc)+timedelta(hours=1)).isoformat())):
            response = put(owner, installation, robot(run=invalid))
            assert response.status_code == 422, response.text
        assert view(owner)["items"][0] == accepted


def test_explicit_binding_is_scoped_and_invalid_batch_does_not_replace_snapshot(environment):
    _, users = environment
    installation = uuid4()
    with signed_in(users["first"]) as owner, signed_in(users["second"]) as second:
        whole, module = sample(owner), sample(owner, "ARM")
        response = put(owner, installation, robot(asset_id=whole["id"], serial_number="unverified-SN", model="unverified model"))
        assert response.status_code == 200, response.text
        accepted = view(owner)["items"][0]
        assert accepted["asset_id"] == whole["id"] and accepted["model"] == "24轴"
        assert accepted["serial_number"] != "unverified-SN"
        for invalid in (module["id"], str(uuid4())):
            result = put(owner, installation, robot("would-replace"), robot("invalid", asset_id=invalid))
            assert result.status_code == 403 and result.json()["error"]["code"] == "whole_machine_asset_unavailable"
            assert view(owner)["items"] == [accepted]
        unauthorized = put(second, installation, robot(asset_id=whole["id"]))
        assert unauthorized.status_code == 403 and unauthorized.json()["error"]["code"] == "whole_machine_asset_unavailable"
        assert view(second)["items"] == []


def test_registered_research_sample_without_heartbeat_respects_asset_visibility(environment):
    engine, users = environment
    with signed_in(users["first"]) as owner, signed_in(users["second"]) as other, \
            signed_in(users["admin"]) as admin, signed_in(users["viewer"]) as viewer:
        planned = sample(owner, display_name="Planned monitor fixture", serial_number=None)
        production = sample(owner, creation_scenario="PRODUCTION")
        module = sample(owner, "ARM")
        voided = sample(owner)
        with engine.begin() as db:
            db.execute(text("""UPDATE test.asset SET voided=true,voided_at=now(),void_reason='Synthetic void'
                WHERE public_id=:id"""), {"id": voided["id"]})
        before = formal_counts(engine)
        expected = {"source_id": None, "robot_id": None, "station_name": None, "last_seen_at": None,
                    "asset_id": planned["id"], "asset_code": planned["code"], "asset_name": planned["name"],
                    "serial_number": None, "model": "24轴", "online": False, "run": None, "cases": []}
        assert asset_card(owner, planned["id"]) == asset_card(admin, planned["id"]) == expected
        assert view(owner)["items"] == []
        for client in (other, viewer):
            assert planned["id"] not in {item["asset_id"] for item in view(client, include_registered=True)["items"]}
        excluded = {production["id"], module["id"], voided["id"]}
        assert all(item["asset_id"] not in excluded for item in view(admin, include_registered=True)["items"])
        assert formal_counts(engine) == before


def test_linked_heartbeats_merge_before_limit_without_guessing_unlinked_identity(environment):
    engine, users = environment
    with signed_in(users["first"]) as owner:
        planned = sample(owner, serial_number="Dedup-SN-" + uuid4().hex)
        registry = asset_card(owner, planned["id"])
        before = formal_counts(engine)
        older, newer = uuid4(), uuid4()
        first = put(owner, older, robot("linked-a", asset_id=planned["id"], run=run()))
        assert first.status_code == 200, first.text
        first_id = first.json()["data"]["source_id"]
        second = put(owner, newer, robot("linked-b", online=False, asset_id=planned["id"]),
                     robot("unbound", online=False, serial_number=registry["serial_number"]))
        assert second.status_code == 200, second.text
        second_id = second.json()["data"]["source_id"]
        linked, unbound = view(owner, limit=2, include_registered=True)["items"]
        assert linked["source_id"] == first_id and linked["online"] and linked["run"]
        assert linked["asset_id"] == planned["id"] and linked["asset_name"] == planned["name"]
        assert unbound["robot_id"] == "unbound" and unbound["asset_id"] is unbound["asset_code"] is None
        assert unbound["serial_number"] == linked["serial_number"]
        assert put(owner, older, robot("linked-a", asset_id=planned["id"]), robot("unbound")).status_code == 200
        assert put(owner, newer, robot("linked-b", asset_id=planned["id"])).status_code == 200
        assert [item["robot_id"] for item in view(owner, limit=2, include_registered=True)["items"]] == ["linked-b", "unbound"]
        assert put(owner, newer, robot("linked-b", online=False, asset_id=planned["id"])).status_code == 200
        with engine.begin() as db:
            db.execute(text("""UPDATE integration.whole_machine_presence
                SET last_seen_at=clock_timestamp()-interval '46 seconds' WHERE public_id=:id"""), {"id": first_id})
        offline = asset_card(owner, planned["id"])
        assert offline["source_id"] == second_id and not offline["online"] and offline["run"] is None
        assert offline["last_seen_at"] and offline["robot_id"] == "linked-b"
        assert formal_counts(engine) == before


def test_case_history_uses_approved_research_publication_and_rechecks_current_visibility(environment):
    from test_archive_imports import import_payload
    from test_archive_imports_integration import intake, quick_payload, sample_bytes
    from test_archives_integration import upload
    from test_submissions_integration import review

    engine, users = environment
    installation = uuid4()
    with signed_in(users["first"]) as owner, signed_in(users["admin"]) as admin:
        asset = sample(admin)
        code = "RESEARCH-MONITOR-" + uuid4().hex
        program = setup(admin, "programs", program_code=code, name=code)
        campaign = setup(admin, "campaigns", program_id=program["id"], campaign_code=code, name=code, asset_kind="WHOLE_MACHINE")
        station = setup(admin, "stations", site_code=code, site_name=code, lab_code=code, lab_name=code,
                        station_code=code, name=code, station_type="WHOLE_MACHINE")
        catalog = admin.get("/api/v1/setup/catalog").json()["data"]
        case = next(row for row in catalog if row["asset_kind"] == "WHOLE_MACHINE" and row["enabled"] and row["version_id"])
        linked = setup(admin, f"campaigns/{campaign['id']}/contexts", asset_id=asset["id"],
                       configuration_id=asset["configuration_id"], test_case_version_id=case["version_id"],
                       station_id=station["id"], cycle_code=code)["context"]
        # This separate plan keeps the asset visible while the history plan
        # grant is revoked. Revoking both grants then also hides the identity.
        identity_plan = setup(admin, "campaigns", program_id=program["id"], campaign_code=code+"-VIEW",
                              name=code+"-VIEW", asset_kind="WHOLE_MACHINE")
        setup(admin, f"campaigns/{identity_plan['id']}/contexts", asset_id=asset["id"],
              configuration_id=asset["configuration_id"], test_case_version_id=case["version_id"],
              station_id=station["id"], cycle_code=code+"-VIEW")

        def submit(day):
            raw = sample_bytes()
            evidence = intake(admin, {**import_payload(station["id"], raw),
                "filename": f"LOCAL_SYS-REL-001_2601{day:02d}120000123456_{uuid4().hex}.csv"})["archive"]
            archive = upload(admin, evidence, raw)
            response = admin.post(f"/api/v1/archives/{archive['id']}/verify-and-submit",
                json=quick_payload(archive, linked), headers={"Idempotency-Key": uuid4().hex})
            assert response.status_code == 200, response.text
            return response.json()["data"]

        pending = submit(1)
        assert asset_card(owner, asset["id"])["cases"] == []
        rejected = review(admin, {"id": pending["submission_id"], "revision": pending["submission_revision"]}, "REJECTED")
        assert rejected.status_code == 200, rejected.text
        assert asset_card(owner, asset["id"])["cases"] == []
        first_approved, second_approved = submit(2), submit(3)
        for item in (first_approved, second_approved):
            decision = review(admin, {"id": item["submission_id"], "revision": item["submission_revision"]})
            assert decision.status_code == 200, decision.text
        archived = admin.get(f"/api/v1/archives/{second_approved['id']}").json()["data"]
        expected = [{"case_code": case["code"], "test_name": case["name"], "execution_id": archived["execution_id"]}]
        registry = asset_card(owner, asset["id"])
        assert registry["cases"] == expected and registry["last_seen_at"] is None and registry["source_id"] is None
        reported = put(owner, installation, robot(asset_id=asset["id"], run=run()))
        assert reported.status_code == 200, reported.text
        source = reported.json()["data"]["source_id"]
        assert asset_card(owner, asset["id"])["cases"] == expected
        assert put(owner, installation, robot(online=False, asset_id=asset["id"])).status_code == 200
        offline = asset_card(owner, asset["id"])
        assert offline["cases"] == expected and not offline["online"] and offline["last_seen_at"] is not None
        with engine.begin() as db:
            db.execute(text("DELETE FROM iam.user_campaign_access WHERE campaign_id=(SELECT id FROM test.test_campaign WHERE public_id=:id) AND user_id=(SELECT id FROM iam.app_user WHERE username=:name)"),
                       {"id": campaign["id"], "name": users["first"]})
        hidden_history = asset_card(owner, asset["id"])
        assert hidden_history["asset_id"] == asset["id"] and hidden_history["cases"] == []
        assert card(admin, source)["cases"] == expected
        with engine.begin() as db:
            db.execute(text("DELETE FROM iam.user_campaign_access WHERE campaign_id=(SELECT id FROM test.test_campaign WHERE public_id=:id) AND user_id=(SELECT id FROM iam.app_user WHERE username=:name)"),
                       {"id": identity_plan["id"], "name": users["first"]})
        hidden_asset = card(owner, source, include_registered=True)
        assert hidden_asset["asset_id"] is hidden_asset["serial_number"] is hidden_asset["model"] is hidden_asset["run"] is None
        assert hidden_asset["asset_code"] is hidden_asset["asset_name"] is None
        assert hidden_asset["cases"] == []
