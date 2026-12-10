"""Run only through the existing disposable rp1_presence fixture."""
import os
from uuid import uuid4
import pytest
from sqlalchemy import text
from test_hmi_presence_integration import environment, signed_in
from test_submissions_integration import context, review, grant
from test_archives import archive_payload
from test_archives_integration import RAW, create, upload, verify, submit
from test_archive_publication_integration import planned
pytestmark=[pytest.mark.integration,pytest.mark.skipif(not os.environ.get("HMI_TEST_ADMIN_URL"),reason="isolated database required")]

def test_batch_review_is_audited_atomic_scoped_and_versioned(environment):
    engine, users=environment
    with engine.connect() as db:
        assert not db.execute(text("SELECT has_function_privilege('rp1_app','reliability.interval_disposition_pre_partition(bigint,bigint)','EXECUTE')")).scalar_one()
    with signed_in(users["admin"]) as admin, signed_in(users["viewer"]) as viewer, signed_in(users["second"]) as stranger:
        ctx=context(admin)
        item=upload(admin,create(admin,archive_payload(context=planned(ctx),raw=RAW)))
        item=verify(admin,item,ctx["station_id"]).json()["data"]
        item=submit(admin,item).json()["data"]
        approved=review(admin,{"id":item["submission_id"],"revision":item["submission_revision"]})
        assert approved.status_code==200,approved.text
        scope="QA-"+uuid4().hex[:10].upper()
        with engine.begin() as db:
            db.execute(text("INSERT INTO reliability.mtbf_scope(scope_code,name,asset_kind,version,status) VALUES(:scope,'synthetic review','MODULE','1','PUBLISHED')"),{"scope":scope})
        path=f"/api/v1/campaigns/{ctx['campaign_id']}/mtbf/{scope}/exposure-review"
        response=admin.get(path); assert response.status_code==200,response.text
        rows=response.json()["data"]["items"]; assert rows and rows[0]["state"]=="PENDING"
        selected={"id":rows[0]["id"],"revision":rows[0]["revision"]}
        body={"items":[selected],"decision":"INCLUDED","reason":"synthetic unsupported policy"}
        assert admin.post(path,json=body).status_code==422
        grant(admin,engine,users["viewer"],ctx["campaign_id"],"VIEW")
        body.update(decision="EXCLUDED",reason="synthetic exclusion")
        assert viewer.post(path,json=body).status_code==403
        assert stranger.post(path,json=body).status_code==403
        invalid={**body,"items":[selected,{"id":str(uuid4()),"revision":"missing"}]}
        assert admin.post(path,json=invalid).status_code==404
        assert admin.get(path).json()["data"]["items"][0]["revision"]==selected["revision"]
        result=admin.post(path,json=body); assert result.status_code==200,result.text
        assert admin.post(path,json=body).status_code==409
        fresh=admin.get(path).json()["data"]["items"][0]
        assert fresh["state"]=="EXCLUDED" and fresh["reason"]==body["reason"]
        reset=admin.post(path,json={"items":[{"id":fresh["id"],"revision":fresh["revision"]}],"decision":"PENDING","reason":"synthetic re-review"})
        assert reset.status_code==200,reset.text
        assert admin.get(path).json()["data"]["items"][0]["state"]=="PENDING"
        with engine.connect() as db:
            assert db.execute(text("SELECT count(*) FROM audit.change_log WHERE change_reason IN ('synthetic exclusion','synthetic re-review')")).scalar_one()>=2

        # A specifically published simple rule plus explicit operator action can
        # qualify normal archived evidence; no rule is created by the API.
        with engine.begin() as db:
            db.execute(text("INSERT INTO reliability.mtbf_scope_rule(scope_id,rule_order,include,rationale) SELECT id,1,true,'synthetic approved rule' FROM reliability.mtbf_scope WHERE scope_code=:scope"),{"scope":scope})
        fresh=admin.get(path).json()["data"]["items"][0]
        assert fresh["blockers"]==[],fresh
        included=admin.post(path,json={"items":[{"id":fresh["id"],"revision":fresh["revision"]}],"decision":"INCLUDED","reason":"synthetic explicit normal qualification"})
        assert included.status_code==200,included.text
        assert admin.get(path).json()["data"]["items"][0]["state"]=="INCLUDED"

        # Exclusion/reset are local even when another scope has an INCLUDED
        # assignment against a still-unqualified shared assessment.
        other="QA-"+uuid4().hex[:10].upper()
        with engine.begin() as db:
            db.execute(text("INSERT INTO reliability.mtbf_scope(scope_code,name,asset_kind,version,status) VALUES(:scope,'synthetic other scope','MODULE','1','PUBLISHED')"),{"scope":other})
            assessment=db.execute(text("SELECT ea.id FROM reliability.exposure_assessment ea JOIN test.runtime_interval ri ON ri.id=ea.runtime_interval_id WHERE ri.public_id=:id"),{"id":fresh["id"]}).scalar_one()
            db.execute(text("UPDATE reliability.exposure_assessment SET eligible=false,assignment_status='PENDING_CONFIG_REVIEW',quality_status='MISSING' WHERE id=:id"),{"id":assessment})
            db.execute(text("INSERT INTO reliability.exposure_scope_assignment(campaign_id,assessment_id,scope_id,inclusion_status) SELECT ea.campaign_id,ea.id,s.id,'INCLUDED' FROM reliability.exposure_assessment ea CROSS JOIN reliability.mtbf_scope s WHERE ea.id=:id AND s.scope_code=:scope"),{"id":assessment,"scope":other})
        otherpath=f"/api/v1/campaigns/{ctx['campaign_id']}/mtbf/{other}/exposure-review"
        assert admin.get(otherpath).json()["data"]["items"][0]["state"]=="PENDING"
        fresh=admin.get(path).json()["data"]["items"][0]
        local=admin.post(path,json={"items":[{"id":fresh["id"],"revision":fresh["revision"]}],"decision":"EXCLUDED","reason":"scope-local exclusion"})
        assert local.status_code==200,local.text
        assert admin.get(path).json()["data"]["items"][0]["state"]=="EXCLUDED"
        assert admin.get(otherpath).json()["data"]["items"][0]["state"]=="PENDING"
        # Already eligible shared quality and evidence must remain intact.
        with engine.begin() as db:
            db.execute(text("UPDATE reliability.exposure_assessment SET eligible=true,assignment_status='CONFIRMED',quality_status='PARTIAL',assessment_method='prior-scope-review',assessment_rule_version='prior-v1' WHERE id=:id"),{"id":assessment})
            prior=dict(db.execute(text("SELECT * FROM reliability.exposure_assessment WHERE id=:id"),{"id":assessment}).mappings().one())
        grant(admin,engine,users["first"],ctx["campaign_id"],"EDIT")
        with signed_in(users["first"]) as executor:
            fresh=executor.get(path).json()["data"]["items"][0]
            result=executor.post(path,json={"items":[{"id":fresh["id"],"revision":fresh["revision"]}],"decision":"INCLUDED","reason":"executor explicit qualification"})
            assert result.status_code==200,result.text
        with engine.connect() as db:
            current=dict(db.execute(text("SELECT * FROM reliability.exposure_assessment WHERE id=:id"),{"id":assessment}).mappings().one())
        assert current==prior
        assert admin.get(otherpath).json()["data"]["items"][0]["state"]=="INCLUDED"
        # Concurrent same-revision reviews serialize without duplicating a decision.
        from concurrent.futures import ThreadPoolExecutor
        fresh=admin.get(path).json()["data"]["items"][0]
        concurrent={"items":[{"id":fresh["id"],"revision":fresh["revision"]}],"decision":"PENDING","reason":"concurrent explicit review"}
        with ThreadPoolExecutor(max_workers=2) as pool:
            statuses=list(pool.map(lambda _: admin.post(path,json=concurrent).status_code,range(2)))
        assert sorted(statuses)==[200,409]
        # SQL failure on the second write must roll back the first and its audit.
        from datetime import datetime, timedelta
        second_payload=archive_payload(context=planned(ctx),raw=RAW)
        for field in ("started_at", "ended_at"):
            second_payload["facts"][field]=(datetime.fromisoformat(second_payload["facts"][field])-timedelta(hours=1)).isoformat()
        second=upload(admin,create(admin,second_payload))
        second=verify(admin,second,ctx["station_id"]).json()["data"]
        second=submit(admin,second).json()["data"]
        second_review=review(admin,{"id":second["submission_id"],"revision":second["submission_revision"]})
        assert second_review.status_code==200,second_review.text
        batch=admin.get(path).json()["data"]["items"]
        assert len(batch)==2
        with engine.begin() as db:
            runtime_id=db.execute(text("SELECT id FROM test.runtime_interval WHERE public_id=:id"),{"id":batch[1]["id"]}).scalar_one()
            db.execute(text(f"""CREATE FUNCTION reliability.qa_fail_second_exposure() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN
                IF NEW.rationale='synthetic forced failure' AND EXISTS(SELECT 1 FROM reliability.exposure_assessment WHERE id=NEW.assessment_id AND runtime_interval_id={runtime_id}) THEN RAISE EXCEPTION 'synthetic rollback'; END IF;
                RETURN NEW; END $$"""))
            db.execute(text("CREATE TRIGGER qa_fail_second_exposure AFTER INSERT OR UPDATE ON reliability.exposure_scope_assignment FOR EACH ROW EXECUTE FUNCTION reliability.qa_fail_second_exposure()"))
        try:
            with pytest.raises(Exception,match="synthetic rollback"):
                admin.post(path,json={"items":[{"id":r["id"],"revision":r["revision"]} for r in batch],"decision":"EXCLUDED","reason":"synthetic forced failure"})
            assert admin.get(path).json()["data"]["items"]==batch
            with engine.connect() as db:
                assert db.execute(text("SELECT count(*) FROM audit.change_log WHERE change_reason='synthetic forced failure'")).scalar_one()==0
        finally:
            with engine.begin() as db:
                db.execute(text("DROP TRIGGER qa_fail_second_exposure ON reliability.exposure_scope_assignment"))
                db.execute(text("DROP FUNCTION reliability.qa_fail_second_exposure()"))
        config=admin.put(f"/api/v1/campaigns/{ctx['campaign_id']}/mtbf-config/{scope}",json={},headers={"Idempotency-Key":uuid4().hex})
        assert config.status_code==200,config.text
        def matching_cards():
            response=admin.get("/api/v1/mtbf/conclusions?asset_kind=MODULE&limit=100")
            assert response.status_code==200,response.text
            return [r for r in response.json()["data"]["items"] if r["campaign_id"]==ctx["campaign_id"] and r["scope"]==scope]
        assert len(matching_cards())==1
        displayed_scope=matching_cards()[0]["scope_id"]
        assert displayed_scope and matching_cards()[0]["scope_version"]=="1"
        # A newly published version or retiring the selected scope cannot reuse
        # an old confirmation revision, including empty/no-op rule sets.
        fresh=admin.get(path).json()["data"]["items"][0]
        with engine.begin() as db:
            db.execute(text("INSERT INTO reliability.mtbf_scope(scope_code,name,asset_kind,version,status) VALUES(:scope,'synthetic v2','MODULE','2','PUBLISHED')"),{"scope":scope})
        stale={"items":[{"id":fresh["id"],"revision":fresh["revision"]}],"decision":"EXCLUDED","reason":"stale scope version"}
        assert admin.post(path,json=stale).status_code==409
        assert matching_cards()==[]  # Do not display v1 while edits resolve to v2.
        assert admin.get(path+"?scope_id="+displayed_scope).status_code==409
        refreshed=admin.get(path).json()["data"]["items"][0]
        assert admin.post(path,json={**stale,"scope_id":displayed_scope,"items":[{"id":refreshed["id"],"revision":refreshed["revision"]}]}).status_code==409
        with engine.begin() as db:
            db.execute(text("UPDATE reliability.mtbf_scope SET status='RETIRED' WHERE scope_code=:scope"),{"scope":scope})
        assert admin.post(path,json=stale).status_code==404
