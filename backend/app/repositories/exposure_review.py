"""Batch qualification without touching acquisition or inventing statistical rules."""
from hashlib import sha256
import json
from sqlalchemy import text
from app.core.errors import ApiError
from app.repositories.mtbf import MtbfRepository


def inclusion_blockers(row, rules):
    blockers = []
    if row["domain"] != "RESEARCH": blockers.append("非研发域")
    if row["submission_status"] != "APPROVED": blockers.append("证据尚未审批")
    if row["clock_quality"] != "VALID" or row["data_quality"] != "VALID": blockers.append("时钟或数据质量需核实")
    if not row["started_at"] or not row["ended_at"] or float(row["active_seconds"]) <= 0: blockers.append("缺少完整有效时段")
    elif float(row["active_seconds"]) > (row["ended_at"] - row["started_at"]).total_seconds(): blockers.append("有效时间超过区间长度")
    if not row["configuration_snapshot_id"]: blockers.append("缺少配置证据")
    if row.get("other_included", 0) and not row.get("already_eligible"): blockers.append("共享认定影响其他范围，需专项处理")
    # Never interpret arbitrary condition_spec as an approved automatic policy.
    if len(rules) != 1 or not rules[0]["include"] or rules[0]["mission_tag_id"] is not None or rules[0]["evidence_type_pattern"] != "*" or rules[0]["condition_spec"]:
        blockers.append("无可直接适用的已发布简单纳入规则，需专项认定")
    return blockers


class ExposureReviewRepository:
    def __init__(self, session): self.session = session

    def _read(self, campaign_id, scope, edit=False, ids=None, cursor=None, scope_id=None):
        if edit:
            self.session.execute(text("SET LOCAL lock_timeout = '2s'"))
            self.session.execute(text("SET LOCAL statement_timeout = '5s'"))
            # Table locks are not filtered by row UPDATE policies. Freeze both
            # publication and rule inserts before resolving the published scope.
            # Neither table is written by acquisition.
            self.session.execute(text("LOCK TABLE reliability.mtbf_scope, reliability.mtbf_scope_rule IN SHARE MODE"))
        context = MtbfRepository(self.session)._campaign_scope(campaign_id, scope, require_edit=edit)
        if scope_id is not None and str(context["scope_public_id"]) != str(scope_id):
            raise ApiError(409,"stale_scope","统计范围版本已变化，请刷新结论后认定")
        context["ids"] = ids
        context["cursor"] = str(cursor) if cursor else None
        if edit:
            self.session.execute(text("SELECT pg_advisory_xact_lock(hashtextextended('exposure-review:' || CAST(:campaign_id AS text),0))"), context)
        scope_revision = dict(self.session.execute(text("SELECT public_id, version, status, published_at, updated_at FROM reliability.mtbf_scope WHERE id=:scope_id"), context).mappings().one())
        # Raw runtime facts deliberately have no UPDATE grant. Do not request
        # row locks that require it or weaken that permission boundary.
        rules = [dict(r) for r in self.session.execute(text("SELECT id, include, mission_tag_id, evidence_type_pattern, condition_spec FROM reliability.mtbf_scope_rule WHERE scope_id=:scope_id ORDER BY rule_order"), context).mappings()]
        rows = [dict(r) for r in self.session.execute(text("""
            SELECT ri.*, a.asset_code, e.configuration_snapshot_id,
                   s.status AS submission_status,
                   integration.interval_data_domain(ri.id) AS domain,
                   reliability.interval_disposition(ri.id,:scope_id) AS disposition,
                   ea.updated_at AS assessment_revision, esa.updated_at AS assignment_revision,
                   coalesce(esa.rationale,'') AS rationale,
                   (SELECT count(*) FROM reliability.exposure_scope_assignment other WHERE other.assessment_id=ea.id AND other.scope_id<>:scope_id AND other.inclusion_status='INCLUDED') AS other_included,
                   ea.eligible AS already_eligible
            FROM test.runtime_interval ri
            JOIN test.asset a ON a.id=ri.asset_id
            LEFT JOIN test.test_execution e ON e.id=ri.execution_id
            LEFT JOIN integration.data_submission s ON s.id=e.approved_submission_id
            LEFT JOIN reliability.exposure_assessment ea ON ea.runtime_interval_id=ri.id
            LEFT JOIN reliability.exposure_scope_assignment esa ON esa.assessment_id=ea.id AND esa.scope_id=:scope_id
            WHERE ri.campaign_id=:campaign_id AND NOT ri.voided AND (CAST(:ids AS uuid[]) IS NULL OR ri.public_id=ANY(CAST(:ids AS uuid[])))
            AND (CAST(:cursor AS uuid) IS NULL OR ri.id < (SELECT id FROM test.runtime_interval WHERE public_id=CAST(:cursor AS uuid) AND campaign_id=:campaign_id))
            ORDER BY ri.id DESC LIMIT 501
        """),context).mappings()]
        for row in rows:
            row["blockers"] = inclusion_blockers(row, rules)
            row["revision"] = sha256(json.dumps([row, rules, scope_revision],default=str,sort_keys=True).encode()).hexdigest()
        return context, rules, rows

    def list(self, campaign_id, scope, cursor=None, scope_id=None):
        context, _, rows = self._read(campaign_id, scope, cursor=cursor, scope_id=scope_id)
        can_edit = self.session.execute(text("SELECT iam.can_access_campaign(:campaign_id,true)"), context).scalar_one()
        next_cursor = str(rows[499]["public_id"]) if len(rows)>500 else None
        rows = rows[:500]
        return {"items": [{"id":r["public_id"],"asset":r["asset_code"],"seconds":r["active_seconds"],"state":r["disposition"],"revision":r["revision"],"blockers":r["blockers"],"reason":r["rationale"],"started_at":r["started_at"],"ended_at":r["ended_at"]} for r in rows],
                "can_edit":can_edit, "next_cursor":next_cursor, "collected_seconds":sum(r["active_seconds"] for r in rows)}

    def apply(self, campaign_id, scope, payload):
        context, rules, rows = self._read(campaign_id, scope, True, [str(i.id) for i in payload.items], scope_id=payload.scope_id)
        indexed = {str(r["public_id"]):r for r in rows}
        selected = []
        for item in payload.items:
            row = indexed.get(str(item.id))
            if not row: raise ApiError(404,"not_found","时段不存在或不可访问")
            if row["revision"] != item.revision: raise ApiError(409,"stale_revision","时段或规则已变化，请刷新后重试；本批次未修改")
            if payload.decision == "INCLUDED" and row["blockers"]: raise ApiError(422,"qualification_required","；".join(row["blockers"]))
            selected.append(row)
        self.session.execute(text("SELECT set_config('app.change_reason', :reason, true)"), {"reason":payload.reason})
        for row in selected:
            params = {**context,"rule_version":sha256(json.dumps(rules,default=str,sort_keys=True).encode()).hexdigest(),"interval":row["id"],"asset":row["asset_id"],"config":row["configuration_snapshot_id"],"reason":payload.reason,"decision":payload.decision,"include":payload.decision=="INCLUDED","rule":rules[0]["id"] if payload.decision=="INCLUDED" else None}
            # Existing assessments may be shared by several scopes: never revoke
            # their qualification when excluding/resetting just this scope.
            assessment = self.session.execute(text("""
                INSERT INTO reliability.exposure_assessment(campaign_id,asset_id,runtime_interval_id,configuration_snapshot_id,eligible,assignment_status,quality_status,assessment_method,assessment_rule_version,assessed_by)
                VALUES(:campaign_id,:asset,:interval,:config,:include,CASE WHEN :include THEN 'CONFIRMED' ELSE 'PENDING_CONFIG_REVIEW' END,CASE WHEN :include THEN 'VALID' ELSE 'MISSING' END,'explicit-batch-review-v1',:rule_version,iam.current_user_id())
                ON CONFLICT(runtime_interval_id) DO UPDATE SET
                    assessment_rule_version=CASE WHEN :include THEN :rule_version ELSE exposure_assessment.assessment_rule_version END,
                    assessment_method=CASE WHEN :include THEN 'explicit-batch-review-v1' ELSE exposure_assessment.assessment_method END,
                    eligible=CASE WHEN :include THEN true ELSE exposure_assessment.eligible END,
                    assignment_status=CASE WHEN :include THEN 'CONFIRMED' ELSE exposure_assessment.assignment_status END,
                    configuration_snapshot_id=CASE WHEN :include THEN :config ELSE exposure_assessment.configuration_snapshot_id END,
                    quality_status=CASE WHEN :include THEN 'VALID' ELSE exposure_assessment.quality_status END,
                    assessed_by=CASE WHEN :include THEN iam.current_user_id() ELSE exposure_assessment.assessed_by END,
                    assessed_at=CASE WHEN :include THEN now() ELSE exposure_assessment.assessed_at END
                WHERE :include AND NOT exposure_assessment.eligible
                RETURNING id
            """), params).scalar_one_or_none()
            if assessment is None:
                assessment = self.session.execute(text("SELECT id FROM reliability.exposure_assessment WHERE runtime_interval_id=:interval"), params).scalar_one()
            self.session.execute(text("""
                INSERT INTO reliability.exposure_scope_assignment(campaign_id,assessment_id,scope_id,inclusion_status,rule_id,rationale)
                VALUES(:campaign_id,:assessment,:scope_id,:decision,:rule,:reason)
                ON CONFLICT(assessment_id,scope_id) DO UPDATE SET inclusion_status=EXCLUDED.inclusion_status,rule_id=EXCLUDED.rule_id,rationale=EXCLUDED.rationale
            """), {**params,"assessment":assessment})
        enabled = self.session.execute(text("SELECT EXISTS(SELECT 1 FROM reliability.campaign_mtbf_config WHERE campaign_id=:campaign_id AND scope_id=:scope_id AND enabled)"), context).scalar_one()
        return {"updated":len(selected),"recalculation":"queued" if enabled else "not_configured"}
