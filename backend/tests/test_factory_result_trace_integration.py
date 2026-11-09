"""Synthetic data only, using disposable HMI integration database."""
import hashlib
import json
import os
from uuid import uuid4
import pytest
from sqlalchemy import text
from app.services.factory_result_trace import FIELDS
from app.services.factory_robot_results import parse_result_csv
from test_factory_robot_results import result_csv, result_row
from test_factory_robot_results_integration import upload, do_review
from test_hmi_presence_integration import environment, signed_in
pytestmark = [pytest.mark.integration, pytest.mark.skipif(not os.environ.get("HMI_TEST_ADMIN_URL"), reason="disposable DB required")]

def manifest(body, row, edited=False):
    return json.dumps(dict(schema="rp1.summary-trace.v1", csv_sha256=hashlib.sha256(body).hexdigest(),
        sample_id=row[2], rows=[dict(dict(zip(FIELDS,row)),row_key="SYS-012",source_token="source-token")], source_history=[],
        edit_history=[dict(sn=row[2],actor="local-os:test",reason="synthetic",row_key="SYS-012",source_token="source-token",before={"verdict":"不通过"},after={"verdict":"通过"})] if edited else [],
        identity_scope="local OS, not authenticated central reviewer", history_scope="post-upgrade only",
        formal_statistics_eligible=False),ensure_ascii=False).encode()

def test_trace_identity_immutability_receipt_permissions_and_quality_gate(environment):
    engine, users = environment
    source="PC-"+uuid4().hex[:12]; row=result_row(**{"上位机编号":source});body=result_csv(row)
    raw=manifest(body,row,True);sha=hashlib.sha256(raw).hexdigest()
    with signed_in(users["first"]) as owner, signed_in(users["second"]) as stranger, signed_in(users["admin"]) as admin, signed_in(users["viewer"]) as viewer:
        archive=upload(owner,source,body,trace_sha256=sha).json()["data"]["id"]
        path=f"/api/v1/factory/robot-result-archives/{archive}/trace"
        assert do_review(admin,archive).status_code==409
        assert viewer.get(path).status_code==404
        assert stranger.post(path,content=raw,headers={"Content-Type":"application/json"}).status_code==403
        changed=json.loads(raw);changed["sample_id"]="other"
        assert owner.post(path,json=changed).status_code==422
        sent=owner.post(path,content=raw,headers={"Content-Type":"application/json"})
        assert sent.status_code==200,sent.text
        assert sent.json()["data"]["trace_sha256"]==sha
        assert owner.post(path,content=raw,headers={"Content-Type":"application/json"}).status_code==200
        assert owner.post(path,content=raw+b" ",headers={"Content-Type":"application/json"}).status_code==409
        detail_path = f"/api/v1/factory/robot-result-archives/{archive}"
        for reader, can_approve in ((owner, False), (admin, True)):
            detail = reader.get(detail_path).json()["data"]
            assert detail["can_review"] is True and detail["can_approve"] is can_approve
        assert do_review(owner,archive).status_code==403
        assert do_review(admin,archive).status_code==200
        assert viewer.get(path).content==raw
        assert viewer.get(path).headers["X-Content-SHA256"]==sha
        assert owner.post(path,content=raw,headers={"Content-Type":"application/json"}).status_code==200
        with engine.connect() as db:
            trace=db.execute(text("SELECT t.sha256,u.username FROM integration.robot_result_trace t JOIN iam.app_user u ON u.id=t.actor_id WHERE t.sha256=:s"),{"s":sha}).one()
            assert trace.username==users["first"]

def test_plain_legacy_pass_still_self_reviews_but_failure_requires_quality(environment):
    _,users=environment
    with signed_in(users["first"]) as owner,signed_in(users["admin"]) as admin:
        for verdict in ("通过","不通过"):
            source="PC-"+uuid4().hex[:12]; body=result_csv(result_row(**{"上位机编号":source,"是否通过":verdict}))
            archive=upload(owner,source,body).json()["data"]["id"]
            assert do_review(owner,archive).status_code==(200 if verdict=="通过" else 403)
            if verdict!="通过": assert do_review(admin,archive).status_code==200


def test_trace_requires_create_declaration_and_cannot_downgrade_after_rejection(environment):
    _, users = environment
    source = "PC-" + uuid4().hex[:12]
    row = result_row(**{"上位机编号": source})
    body = result_csv(row)
    raw = manifest(body, row, edited=True)
    digest = hashlib.sha256(raw).hexdigest()
    prefix = "/api/v1/factory/robot-result-archives/"
    with signed_in(users["first"]) as owner, signed_in(users["admin"]) as admin:
        legacy = upload(owner, source, body).json()["data"]["id"]
        trace_path = prefix + legacy + "/trace"
        unexpected = owner.post(trace_path, content=raw, headers={"Content-Type": "application/json"})
        assert unexpected.status_code == 409
        assert unexpected.json()["error"]["code"] == "factory_trace_not_declared"
        assert owner.get(trace_path).status_code == 404
        assert owner.get(prefix + legacy + "/file").content == body
        assert do_review(owner, legacy).status_code == 200

        declared = upload(owner, source, body, trace_sha256=digest).json()["data"]["id"]
        assert declared != legacy
        pending = admin.get(prefix + declared).json()["data"]
        assert pending["can_review"] is True and pending["can_approve"] is False
        assert do_review(admin, declared).status_code == 409
        attached = owner.post(prefix + declared + "/trace", content=raw, headers={"Content-Type": "application/json"})
        assert attached.status_code == 200
        assert do_review(owner, declared).status_code == 403
        rejected = do_review(owner, declared, decision="REJECT")
        assert rejected.status_code == 200
        reviewed = rejected.json()["data"]
        assert reviewed["can_review"] is False and reviewed["can_approve"] is False
        downgrade = upload(owner, source, body)
        assert downgrade.status_code == 409
        assert downgrade.json()["error"]["code"] == "factory_trace_required"


def test_simulated_pending_result_can_be_rejected_but_not_approved(environment):
    _, users = environment
    source = "PC-" + uuid4().hex[:12]
    row = result_row(**{"上位机编号": source, "备注": "数据来源：simulated（模拟数据，不代表实机验收）"})
    with signed_in(users["admin"]) as admin:
        archive = upload(admin, source, result_csv(row), kind="simulated").json()["data"]["id"]
        detail = admin.get(f"/api/v1/factory/robot-result-archives/{archive}").json()["data"]
        assert detail["can_review"] is True and detail["can_approve"] is False
        assert do_review(admin, archive).status_code == 422
        assert do_review(admin, archive, decision="REJECT").status_code == 200


def test_stable_effective_record_cannot_change_source_kind(environment):
    engine, users = environment
    source = "PC-" + uuid4().hex[:12]
    marker = "数据来源：simulated（模拟数据，不代表实机验收）"
    simulated = result_row(**{"上位机编号": source, "备注": marker})
    placeholder = result_row(**{"上位机编号": source, "是否通过": "未测试", "实际结果": ""})
    original = result_csv(simulated, placeholder)
    with signed_in(users["first"]) as owner:
        first = upload(owner, source, original, kind="simulated")
        assert first.status_code == 201
        first_id = first.json()["data"]["id"]
        # An intervening untested version cannot erase a previously effective conclusion.
        intermediate = simulated.copy()
        intermediate[15] = "未测试"
        assert upload(owner, source, result_csv(intermediate, placeholder), kind="simulated").status_code == 201
        relabelled = simulated.copy()
        relabelled[16] = ""
        blocked = upload(owner, source, result_csv(relabelled, placeholder))
        assert blocked.status_code == 409
        assert blocked.json()["error"]["code"] == "factory_result_content_conflict"
        with engine.connect() as db:
            kinds = db.execute(text("SELECT source_kind FROM integration.robot_result_archive WHERE source_id=:source"),
                               {"source": source}).scalars().all()
        assert kinds == ["simulated", "simulated"]
        assert owner.get(f"/api/v1/factory/robot-result-archives/{first_id}/file").content == original

        # A real retest uses a fresh identity and can still include an unchanged template row.
        retest = result_row(**{"上位机编号": source})
        accepted = upload(owner, source, result_csv(retest, placeholder))
        assert accepted.status_code == 201
        assert do_review(owner, accepted.json()["data"]["id"]).status_code == 200


def test_legacy_create_idempotency_digest_and_receipt_survive_trace_upgrade(environment):
    engine, users = environment
    source, key = "PC-" + uuid4().hex[:12], str(uuid4())
    body = result_csv(result_row(**{"上位机编号": source}))
    digest = hashlib.sha256(body).hexdigest()
    # The exact 0060/0061 request shape had no trace key, including null.
    old_metadata = {"source_id": source, "robot_id": "qa-robot", "source_kind": "real",
                    "filename": "results.csv", "size_bytes": len(body), "sha256": digest,
                    "verified": True, "completed": True, "reason": "隔离夹具人工核实并显式提交",
                    **parse_result_csv(body, source, "real"), "protocol": "reliability_v1"}
    with signed_in(users["first"]) as owner:
        original = upload(owner, source, body, key=key)
        assert original.status_code == 201
        original = original.json()["data"]
        with engine.connect() as db:
            assert db.execute(text("""SELECT request_sha256=encode(public.digest(CAST(:old_metadata AS jsonb)::text,'sha256'),'hex')
                FROM integration.robot_result_request WHERE idempotency_key=:key AND operation='CREATE'"""),
                {"old_metadata": json.dumps(old_metadata, ensure_ascii=False), "key": key}).scalar_one()
        replay = upload(owner, source, body, key=key)
        assert replay.status_code == 201 and replay.json()["data"] == original
        assert owner.get(f"/api/v1/factory/robot-result-archives/{original['id']}/file").content == body


@pytest.mark.parametrize("change_csv_note", [False, True])
def test_new_evidence_cannot_erase_known_unapproved_critical_edit(environment, change_csv_note):
    _, users = environment
    source = "PC-" + uuid4().hex[:12]
    row = result_row(**{"上位机编号": source})
    prefix = "/api/v1/factory/robot-result-archives/"
    with signed_in(users["first"]) as owner, signed_in(users["admin"]) as admin:
        def submit(edited):
            body = result_csv(row)
            raw = manifest(body, row, edited=edited)
            receipt = upload(owner, source, body, trace_sha256=hashlib.sha256(raw).hexdigest())
            assert receipt.status_code == 201
            archive_id = receipt.json()["data"]["id"]
            assert owner.post(prefix + archive_id + "/trace", content=raw, headers={"Content-Type": "application/json"}).status_code == 200
            return archive_id

        original = submit(edited=True)
        assert do_review(owner, original).status_code == 403
        assert do_review(admin, original, decision="REJECT").status_code == 200
        if change_csv_note:
            row[16] = "later note on the same recorded result"
        replacement = submit(edited=False)
        assert replacement != original
        assert do_review(owner, replacement).status_code == 403
        assert do_review(admin, replacement).status_code == 200


@pytest.mark.parametrize("before,after,origin,token,needs_quality", [
 ({"operator":""},{"operator":"operator"},"local_edit","source-token",False),
 ({"notes":""},{"notes":"note"},"local_edit","source-token",False),
 ({"evidence":""},{"evidence":"attachment"},"local_edit","source-token",False),
 ({"actual_result":""},{"actual_result":"measured"},"local_edit","source-token",False),
 ({"verdict":"未测试"},{"verdict":"通过"},"local_edit","source-token",False),
 ({"verdict":"不通过"},{"verdict":"通过"},"local_edit","source-token",True),
 ({"criterion":"old"},{"criterion":"new"},"local_edit","source-token",True),
 ({"criterion_source":"v1"},{"criterion_source":"v2"},"local_edit","source-token",True),
 ({"verdict":"不通过"},{"verdict":"通过"},"local_edit","previous-run",False),
 ({},{"notes":"old note"},"legacy_import","source-token",False),
 ({},{"verdict":"通过"},"legacy_import","source-token",True),
])
def test_only_current_critical_edits_require_quality(environment,before,after,origin,token,needs_quality):
    _,users=environment
    source="PC-"+uuid4().hex[:12];row=result_row(**{"上位机编号":source});body=result_csv(row)
    item=json.loads(manifest(body,row));item["edit_history"]=[dict(sn=row[2],row_key="SYS-012",source_token=token,
      before=before,after=after,origin=origin,actor="local-os:synthetic",reason="synthetic")]
    raw=json.dumps(item,ensure_ascii=False).encode();digest=hashlib.sha256(raw).hexdigest()
    with signed_in(users["first"]) as owner:
        archive=upload(owner,source,body,trace_sha256=digest).json()["data"]["id"]
        sent=owner.post(f"/api/v1/factory/robot-result-archives/{archive}/trace",content=raw,headers={"Content-Type":"application/json"})
        assert sent.status_code==200,sent.text
        detail=owner.get(f"/api/v1/factory/robot-result-archives/{archive}").json()["data"]
        assert detail["requires_quality_review"] is needs_quality
        assert do_review(owner,archive).status_code==(403 if needs_quality else 200)


def test_metadata_only_csv_version_is_not_quality_change(environment):
    _,users=environment;source="PC-"+uuid4().hex[:12]
    row=result_row(**{"上位机编号":source})
    with signed_in(users["first"]) as owner:
        first=upload(owner,source,result_csv(row)).json()["data"]["id"]
        assert do_review(owner,first).status_code==200
        row[12]="filled operator";row[16]="new note"
        second=upload(owner,source,result_csv(row)).json()["data"]["id"]
        assert do_review(owner,second).status_code==200
        row[14]="changed acceptance criterion"
        third=upload(owner,source,result_csv(row)).json()["data"]["id"]
        assert do_review(owner,third).status_code==403


def test_same_csv_new_evidence_creates_immutable_version(environment):
    _,users=environment;source="PC-"+uuid4().hex[:12];row=result_row(**{"上位机编号":source});body=result_csv(row)
    raw=manifest(body,row);first_sha=hashlib.sha256(raw).hexdigest()
    with signed_in(users["first"]) as owner:
        first=upload(owner,source,body,trace_sha256=first_sha).json()["data"]["id"]
        url=f"/api/v1/factory/robot-result-archives/{first}/trace"
        assert owner.post(url,content=raw,headers={"Content-Type":"application/json"}).status_code==200
        assert do_review(owner,first).status_code==200
        changed=json.loads(raw);changed["rows"][0]["evidence"]="new attachment reference"
        newer=json.dumps(changed,ensure_ascii=False).encode();sha=hashlib.sha256(newer).hexdigest()
        second=upload(owner,source,body,trace_sha256=sha).json()["data"]["id"]
        assert second!=first
        detail=owner.get(f"/api/v1/factory/robot-result-archives/{second}").json()["data"]
        assert detail["previous_archive_id"]==first
        assert owner.get(url).content==raw
        assert owner.post(f"/api/v1/factory/robot-result-archives/{second}/trace",content=newer,headers={"Content-Type":"application/json"}).status_code==200
        assert do_review(owner,second).status_code==200
        assert upload(owner,source,body,trace_sha256=sha).json()["data"]["id"]==second
        assert upload(owner,source,body).status_code==409


@pytest.mark.parametrize("field",["row_key","source_token"])
def test_missing_manifest_source_identity_cannot_bypass_quality(environment,field):
    _,users=environment;source="PC-"+uuid4().hex[:12];row=result_row(**{"上位机编号":source});body=result_csv(row)
    value=json.loads(manifest(body,row,True));value["rows"][0].pop(field)
    raw=json.dumps(value).encode()
    with signed_in(users["first"]) as owner:
        archive=upload(owner,source,body,trace_sha256=hashlib.sha256(raw).hexdigest()).json()["data"]["id"]
        response=owner.post(f"/api/v1/factory/robot-result-archives/{archive}/trace",content=raw,headers={"Content-Type":"application/json"})
        assert response.status_code==422
        assert do_review(owner,archive).status_code==409


def test_rejected_critical_csv_resubmission_still_requires_quality(environment):
    _,users=environment;source="PC-"+uuid4().hex[:12];row=result_row(**{"上位机编号":source})
    with signed_in(users["first"]) as owner,signed_in(users["admin"]) as admin:
        first=upload(owner,source,result_csv(row)).json()["data"]["id"]
        assert do_review(owner,first).status_code==200
        row[14]="changed standard"
        second=upload(owner,source,result_csv(row)).json()["data"]["id"]
        assert do_review(admin,second,"REJECT").status_code==200
        third=upload(owner,source,result_csv(row)).json()["data"]["id"]
        assert third!=second
        assert do_review(owner,third).status_code==403


def test_already_approved_critical_history_does_not_gate_later_metadata(environment):
    _,users=environment;source="PC-"+uuid4().hex[:12];row=result_row(**{"上位机编号":source});body=result_csv(row)
    raw=manifest(body,row,True)
    with signed_in(users["first"]) as owner,signed_in(users["admin"]) as admin:
        first=upload(owner,source,body,trace_sha256=hashlib.sha256(raw).hexdigest()).json()["data"]["id"]
        assert owner.post(f"/api/v1/factory/robot-result-archives/{first}/trace",content=raw,headers={"Content-Type":"application/json"}).status_code==200
        assert do_review(admin,first).status_code==200
        newer=json.loads(raw);newer["rows"][0]["evidence"]="later attachment"
        second_raw=json.dumps(newer,ensure_ascii=False).encode()
        second=upload(owner,source,body,trace_sha256=hashlib.sha256(second_raw).hexdigest()).json()["data"]["id"]
        assert owner.post(f"/api/v1/factory/robot-result-archives/{second}/trace",content=second_raw,headers={"Content-Type":"application/json"}).status_code==200
        assert do_review(owner,second).status_code==200


def test_unrelated_approved_retest_cannot_launder_unapproved_critical_history(environment):
    _,users=environment;source="PC-"+uuid4().hex[:12]
    a=result_row(**{"上位机编号":source});a_body=result_csv(a)
    a_manifest=json.loads(manifest(a_body,a,True))
    b=result_row(**{"上位机编号":source});b_body=result_csv(b)
    b_manifest=json.loads(manifest(b_body,b))
    b_manifest["rows"][0]["source_token"]="independent-source-B"
    b_manifest["edit_history"]=a_manifest["edit_history"]
    with signed_in(users["first"]) as owner:
        def send(body,item):
            raw=json.dumps(item,ensure_ascii=False).encode()
            archive=upload(owner,source,body,trace_sha256=hashlib.sha256(raw).hexdigest()).json()["data"]["id"]
            response=owner.post(f"/api/v1/factory/robot-result-archives/{archive}/trace",content=raw,headers={"Content-Type":"application/json"})
            assert response.status_code==200,response.text
            return archive
        a_id=send(a_body,a_manifest)
        assert do_review(owner,a_id).status_code==403
        b_id=send(b_body,b_manifest)
        assert do_review(owner,b_id).status_code==200
        # B's approved retained history was never approval of A's current result.
        assert do_review(owner,a_id).status_code==403
