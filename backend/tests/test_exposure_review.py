from datetime import datetime, timedelta, timezone
from uuid import uuid4
import pytest
from pydantic import ValidationError
from app.repositories.exposure_review import inclusion_blockers
from app.schemas.exposure_review import ExposureBatch

RULE = {"include":True,"mission_tag_id":None,"evidence_type_pattern":"*","condition_spec":{}}
def row():
    start=datetime.now(timezone.utc)
    return dict(domain="RESEARCH", submission_status="APPROVED",clock_quality="VALID", data_quality="VALID", started_at=start,ended_at=start+timedelta(seconds=60),active_seconds=60, configuration_snapshot_id=1)

def test_supported_published_rule_does_not_invent_conditions():
    assert inclusion_blockers(row(),[RULE]) == []

@pytest.mark.parametrize("field,value",[("domain","FACTORY"),("domain","UNCLASSIFIED"),("submission_status","PENDING"),("submission_status","REJECTED"),("clock_quality","PARTIAL"),("data_quality","MISSING"),("started_at",None),("active_seconds",61),("active_seconds",0),("configuration_snapshot_id",None)])
def test_unsupported_facts_remain_pending(field,value):
    data=row(); data[field]=value
    assert inclusion_blockers(data,[RULE])

@pytest.mark.parametrize("rules",[[],[RULE,RULE],[{**RULE,"include":False}],[{**RULE,"condition_spec":{"approved":True}}],[{**RULE,"mission_tag_id":1}],[{**RULE,"evidence_type_pattern":"NATIVE"}]])
def test_does_not_execute_unimplemented_rule_policy(rules):
    assert inclusion_blockers(row(),rules)

def test_shared_unqualified_assessment_not_silently_promoted():
    assert inclusion_blockers({**row(),"other_included":1,"already_eligible":False},[RULE])

def test_batch_reason_duplicates_and_size():
    item={"id":str(uuid4()),"revision":"v1"}
    for items, reason in [([item]," "),([item,item],"reason"),([],"reason"),([item]*101,"reason")]:
        with pytest.raises(ValidationError): ExposureBatch(items=items,decision="INCLUDED",reason=reason)
    assert ExposureBatch(items=[item],decision="EXCLUDED",reason=" reason ").reason=="reason"
