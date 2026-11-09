ALTER TABLE integration.robot_result_archive ADD COLUMN trace_sha256 text CHECK(trace_sha256 ~ '^[0-9a-f]{64}$');
-- Append-only local summary provenance. This is not signed instrument evidence.
CREATE TABLE integration.robot_result_trace (
 archive_id bigint PRIMARY KEY REFERENCES integration.robot_result_archive(id),
 raw_manifest text NOT NULL CHECK(octet_length(raw_manifest) BETWEEN 1 AND 8388608),
 sha256 text NOT NULL CHECK(sha256 ~ '^[0-9a-f]{64}$'),
 actor_id bigint NOT NULL REFERENCES iam.app_user(id),
 created_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
ALTER TABLE integration.robot_result_trace ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON integration.robot_result_trace FROM PUBLIC,__RP1_APP_USER__;
GRANT SELECT ON integration.robot_result_trace TO __RP1_APP_USER__;
CREATE POLICY robot_trace_read ON integration.robot_result_trace FOR SELECT USING(integration.can_read_robot_result(archive_id));
CREATE TRIGGER robot_trace_immutable BEFORE UPDATE OR DELETE ON integration.robot_result_trace
 FOR EACH ROW EXECUTE FUNCTION integration.robot_result_immutable();

CREATE FUNCTION integration.attach_robot_result_trace(p_id uuid,p_raw text) RETURNS text
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,integration,iam,public AS $$
DECLARE a integration.robot_result_archive%ROWTYPE; old integration.robot_result_trace%ROWTYPE;
 p jsonb; digest text:=encode(public.digest(convert_to(p_raw,'UTF8'),'sha256'),'hex');
BEGIN
 IF iam.current_principal_kind() IS DISTINCT FROM 'HUMAN' OR iam.current_user_role() NOT IN ('SYSTEM_ADMIN','TEST_EXECUTOR') THEN
  RAISE EXCEPTION '需要提交权限' USING ERRCODE='42501'; END IF;
 SELECT * INTO a FROM integration.robot_result_archive WHERE public_id=p_id FOR UPDATE;
 IF NOT FOUND THEN RAISE EXCEPTION '归档不存在' USING ERRCODE='P0002'; END IF;
 IF a.owner_id<>iam.current_user_id() AND iam.current_user_role()<>'SYSTEM_ADMIN' THEN
  RAISE EXCEPTION '仅原提交人或管理员可关联证据' USING ERRCODE='42501'; END IF;
 IF a.trace_sha256 IS NULL THEN RAISE EXCEPTION '归档创建时未声明追溯清单' USING ERRCODE='PT004'; END IF;
 SELECT * INTO old FROM integration.robot_result_trace WHERE archive_id=a.id;
 IF FOUND THEN
  IF old.raw_manifest IS DISTINCT FROM p_raw THEN RAISE EXCEPTION '证据不可覆盖' USING ERRCODE='PT001'; END IF;
  RETURN old.sha256;
 END IF;
 IF a.status<>'PENDING' THEN RAISE EXCEPTION '已审核归档不可追加证据，请重新提交版本' USING ERRCODE='PT002'; END IF;
 IF p_raw IS NULL OR octet_length(p_raw) NOT BETWEEN 1 AND 8388608 THEN RAISE EXCEPTION '证据过大或为空' USING ERRCODE='22023'; END IF;
 IF a.trace_sha256<>digest THEN RAISE EXCEPTION '清单与提交声明不符' USING ERRCODE='22023'; END IF;
 p:=p_raw::jsonb;
 IF p->>'schema' IS DISTINCT FROM 'rp1.summary-trace.v1' OR p->>'csv_sha256' IS DISTINCT FROM a.sha256
 OR p->>'sample_id' IS DISTINCT FROM a.serial_number OR p->'formal_statistics_eligible' IS DISTINCT FROM 'false'::jsonb
 OR jsonb_typeof(p->'rows') IS DISTINCT FROM 'array' OR jsonb_typeof(p->'edit_history') IS DISTINCT FROM 'array'
 OR jsonb_typeof(p->'source_history') IS DISTINCT FROM 'array' THEN
  RAISE EXCEPTION '清单身份或结构不匹配' USING ERRCODE='22023'; END IF;
 IF jsonb_array_length(p->'rows')<>a.row_count
 OR (SELECT count(DISTINCT r->>'record_id') FROM jsonb_array_elements(p->'rows') r)<>a.row_count
 OR EXISTS(SELECT 1 FROM jsonb_array_elements(p->'rows') r WHERE NOT EXISTS(
 SELECT 1 FROM integration.robot_result_row stored WHERE stored.archive_id=a.id AND stored.record_id=r->>'record_id')) THEN
  RAISE EXCEPTION '清单记录与CSV不匹配' USING ERRCODE='22023'; END IF;
 IF EXISTS(SELECT 1 FROM jsonb_array_elements(p->'rows') r
 WHERE jsonb_typeof(r->'row_key') IS DISTINCT FROM 'string' OR length(btrim(coalesce(r->>'row_key','')))=0
 OR jsonb_typeof(r->'source_token') IS DISTINCT FROM 'string' OR length(btrim(coalesce(r->>'source_token','')))=0)
 OR EXISTS(SELECT 1 FROM jsonb_array_elements(p->'edit_history') e
 WHERE e->>'sn' IS DISTINCT FROM a.serial_number OR jsonb_typeof(e->'row_key') IS DISTINCT FROM 'string'
 OR length(btrim(coalesce(e->>'row_key','')))=0 OR jsonb_typeof(e->'source_token') IS DISTINCT FROM 'string'
 OR length(btrim(coalesce(e->>'source_token','')))=0 OR jsonb_typeof(e->'before') IS DISTINCT FROM 'object'
 OR jsonb_typeof(e->'after') IS DISTINCT FROM 'object') THEN
  RAISE EXCEPTION '追溯缺少来源身份或修改前后值' USING ERRCODE='22023'; END IF;
 INSERT INTO integration.robot_result_trace(archive_id,raw_manifest,sha256,actor_id) VALUES(a.id,p_raw,digest,iam.current_user_id());
 RETURN digest;
END $$;

CREATE FUNCTION integration.robot_result_requires_quality(p_id bigint) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog,integration AS $$
 -- Routine operator/notes/evidence completion stays auditable without quality gates.
 SELECT EXISTS(SELECT 1 FROM integration.robot_result_row r WHERE r.archive_id=p_id AND
 (r.verdict IN ('不通过','待复核','中断') OR EXISTS(
  SELECT 1 FROM integration.robot_result_row prior WHERE prior.source_id=r.source_id
   AND prior.record_id=r.record_id AND prior.version=(SELECT coalesce(max(previous.version) FILTER (WHERE previous_archive.status='APPROVED'),min(previous.version))
    FROM integration.robot_result_row previous JOIN integration.robot_result_archive previous_archive ON previous_archive.id=previous.archive_id
    WHERE previous.source_id=r.source_id AND previous.record_id=r.record_id AND previous.version<r.version)
   AND (prior.cell_values->>14 IS DISTINCT FROM r.cell_values->>14
    OR (prior.verdict IN ('通过','不通过','中断') AND prior.verdict IS DISTINCT FROM r.verdict)))))
 OR EXISTS(
  -- A new manifest or a metadata-only CSV revision cannot erase a known critical
  -- edit of the same record. Use its indexed immutable record identity first.
  WITH relevant_archives AS (
   SELECT DISTINCT prior.archive_id FROM integration.robot_result_row current_result
   JOIN integration.robot_result_row prior ON prior.source_id=current_result.source_id
    AND prior.record_id=current_result.record_id AND prior.version<=current_result.version
   WHERE current_result.archive_id=p_id
  )
  SELECT 1 FROM relevant_archives relevant
  JOIN integration.robot_result_trace t ON t.archive_id=relevant.archive_id
  JOIN integration.robot_result_archive evidence_archive ON evidence_archive.id=t.archive_id
  JOIN integration.robot_result_archive current_archive ON current_archive.id=p_id
   AND current_archive.source_id=evidence_archive.source_id AND current_archive.robot_id=evidence_archive.robot_id
   AND current_archive.serial_number=evidence_archive.serial_number AND current_archive.source_kind=evidence_archive.source_kind
  CROSS JOIN LATERAL jsonb_array_elements(t.raw_manifest::jsonb->'edit_history') e
  WHERE ((e->'before'->'criterion' IS DISTINCT FROM e->'after'->'criterion')
   OR (e->'before'->'criterion_source' IS DISTINCT FROM e->'after'->'criterion_source')
   OR (e->'before'->>'verdict' IN ('通过','不通过','中断')
       AND e->'before'->'verdict' IS DISTINCT FROM e->'after'->'verdict')
   -- Imported overrides lack original values: do not invent a safe prior verdict.
   OR (e->>'origin'='legacy_import' AND e->'after' ? 'verdict'))
  AND EXISTS(
   SELECT 1 FROM jsonb_array_elements(t.raw_manifest::jsonb->'rows') evidence_row
   JOIN integration.robot_result_row current_result ON current_result.archive_id=p_id
    AND current_result.record_id=evidence_row->>'record_id'
   WHERE evidence_row->>'row_key'=e->>'row_key' AND evidence_row->>'source_token'=e->>'source_token'
    AND NOT EXISTS(
     SELECT 1 FROM integration.robot_result_trace old_trace
     JOIN integration.robot_result_archive old_archive ON old_archive.id=old_trace.archive_id
     WHERE old_archive.status='APPROVED' AND old_archive.source_id=current_archive.source_id
      AND old_archive.robot_id=current_archive.robot_id AND old_archive.serial_number=current_archive.serial_number
      AND old_trace.raw_manifest::jsonb->'edit_history' @> jsonb_build_array(e)
      AND EXISTS(SELECT 1 FROM jsonb_array_elements(old_trace.raw_manifest::jsonb->'rows') old_current
       WHERE old_current->>'record_id'=current_result.record_id
        AND old_current->>'row_key'=e->>'row_key' AND old_current->>'source_token'=e->>'source_token'))))
$$;
CREATE FUNCTION integration.guard_robot_result_quality() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,integration,iam AS $$
BEGIN
 IF NEW.decision='APPROVE' AND EXISTS(SELECT 1 FROM integration.robot_result_archive a WHERE a.id=NEW.archive_id AND a.trace_sha256 IS NOT NULL AND NOT EXISTS(SELECT 1 FROM integration.robot_result_trace t WHERE t.archive_id=a.id AND t.sha256=a.trace_sha256)) THEN
 RAISE EXCEPTION '追溯清单尚未完成上传' USING ERRCODE='P0001'; END IF;
 IF NEW.decision='APPROVE' AND integration.robot_result_requires_quality(NEW.archive_id)
 AND iam.current_user_role() NOT IN ('SYSTEM_ADMIN','FACTORY_REVIEWER') THEN
  RAISE EXCEPTION '异常或关键判定/标准变更需要质量审核' USING ERRCODE='42501'; END IF;
 RETURN NEW;
END $$;
CREATE TRIGGER robot_result_quality_gate BEFORE INSERT ON integration.robot_result_review
 FOR EACH ROW EXECUTE FUNCTION integration.guard_robot_result_quality();
REVOKE ALL ON FUNCTION integration.attach_robot_result_trace(uuid,text),integration.robot_result_requires_quality(bigint),integration.guard_robot_result_quality() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION integration.attach_robot_result_trace(uuid,text),integration.robot_result_requires_quality(bigint) TO __RP1_APP_USER__;

CREATE OR REPLACE FUNCTION integration.create_robot_result_archive(p jsonb,p_key text) RETURNS uuid
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,integration,iam,public AS $$
DECLARE source text:=p->>'source_id'; archive integration.robot_result_archive%ROWTYPE;
 oldrow integration.robot_result_row%ROWTYPE; robot integration.factory_robot_presence%ROWTYPE;
 request integration.robot_result_request%ROWTYPE; item jsonb; cells jsonb; number integer;
 digest text:=encode(public.digest((p-'public_id')::text,'sha256'),'hex');
BEGIN
 IF p_key IS NULL OR length(p_key) NOT BETWEEN 8 AND 200 OR p->>'protocol'<>'reliability_v1'
  OR p->'verified' IS DISTINCT FROM 'true'::jsonb OR p->'completed' IS DISTINCT FROM 'true'::jsonb
  OR p->>'source_kind' NOT IN ('real','simulated')
  OR jsonb_typeof(p->'rows') IS DISTINCT FROM 'array' OR jsonb_array_length(p->'rows') NOT BETWEEN 1 AND 1000
  -- This unreleased migration still keeps the original CSV at 4 MiB. Its
  -- parsed JSON needs a separate bound: cell control characters can expand
  -- sixfold (<=24 MiB); duplicated record IDs add <=1000*200*4 bytes, and
  -- bounded row/top-level structure stays below 1 MiB. Thus 32 MiB covers
  -- every API-valid 4 MiB CSV without removing the derived-payload ceiling.
  OR octet_length(p::text)>33554432
  OR p->'columns' IS DISTINCT FROM '["记录编号","上位机编号","样品编号","机型","测试体系","测试分类","记录层级","测试项目编号","原始检查ID","测试内容","开始时间","结束时间","测试人员","实际结果","通过标准","是否通过","备注"]'::jsonb THEN
  RAISE EXCEPTION '需核实已结束且符合17列的专用工厂结果归档' USING ERRCODE='22023'; END IF;
 PERFORM integration.bind_robot_result_source(source);
 PERFORM pg_advisory_xact_lock(hashtextextended(iam.current_user_id()::text||':'||p_key,60));
 SELECT * INTO request FROM integration.robot_result_request WHERE actor_id=iam.current_user_id() AND idempotency_key=p_key;
 IF FOUND THEN
  IF request.operation<>'CREATE' OR request.request_sha256<>digest THEN RAISE EXCEPTION '工厂结果幂等键冲突' USING ERRCODE='P0001'; END IF;
  RETURN (SELECT public_id FROM integration.robot_result_archive WHERE id=request.archive_id);
 END IF;
 SELECT * INTO robot FROM integration.factory_robot_presence WHERE source_id=source AND robot_id=p->>'robot_id';
 IF FOUND AND (robot.serial_number<>p->>'serial_number' OR robot.model<>p->>'model') THEN
  RAISE EXCEPTION '上传对象与已登记来源机器人身份冲突' USING ERRCODE='P0001'; END IF;
 IF NOT FOUND THEN
  INSERT INTO integration.factory_robot_presence(source_id,robot_id,serial_number,model,station_name,source_kind,online)
   VALUES(source,p->>'robot_id',p->>'serial_number',p->>'model',source,p->>'source_kind',false);
 END IF;
 SELECT * INTO archive FROM integration.robot_result_archive WHERE source_id=source AND sha256=p->>'sha256' ORDER BY id DESC LIMIT 1;
 IF FOUND AND (archive.robot_id<>p->>'robot_id' OR archive.source_kind<>p->>'source_kind' OR archive.serial_number<>p->>'serial_number') THEN
  RAISE EXCEPTION '相同原件不能重新绑定其他身份或来源类型' USING ERRCODE='P0001'; END IF;
 IF archive.id IS NOT NULL AND archive.trace_sha256 IS NOT NULL AND p->>'trace_sha256' IS NULL THEN
  RAISE EXCEPTION '已有追溯证据的CSV不能降级省略清单' USING ERRCODE='PT003'; END IF;
 -- Same measurement CSV with new provenance is a new immutable evidence version.
 IF archive.id IS NULL OR archive.status='REJECTED' OR archive.trace_sha256 IS DISTINCT FROM p->>'trace_sha256' THEN
  INSERT INTO integration.robot_result_archive(public_id,source_id,robot_id,owner_id,protocol,source_kind,serial_number,model,filename,size_bytes,sha256,
    verified,completed,reason,columns,row_count,previous_archive_id,trace_sha256)
  VALUES((p->>'public_id')::uuid,source,p->>'robot_id',iam.current_user_id(),'reliability_v1',p->>'source_kind',p->>'serial_number',p->>'model',
    p->>'filename',(p->>'size_bytes')::integer,p->>'sha256',true,true,p->>'reason',p->'columns',jsonb_array_length(p->'rows'),archive.id,p->>'trace_sha256')
  RETURNING * INTO archive;
  FOR item IN SELECT value FROM jsonb_array_elements(p->'rows') LOOP
   cells:=item->'values';
   IF jsonb_typeof(cells) IS DISTINCT FROM 'array' OR jsonb_array_length(cells)<>17
    OR EXISTS(SELECT 1 FROM jsonb_array_elements(cells) value WHERE jsonb_typeof(value)<>'string')
    OR item->>'record_id' IS DISTINCT FROM cells->>0 OR cells->>1 IS DISTINCT FROM source
    OR cells->>2 IS DISTINCT FROM archive.serial_number OR cells->>3 IS DISTINCT FROM archive.model
    OR cells->>6 NOT IN ('项目','子项') OR cells->>15 NOT IN ('未测试','通过','不通过','待复核','中断','不适用')
    OR length(btrim(coalesce(cells->>9,''))) NOT BETWEEN 1 AND 500
    OR cells->>4 IS DISTINCT FROM 'SYS' OR cells->>7 !~ '^SYS-00[1-9]$|^SYS-01[0-2]$'
    OR (p->>'source_kind'='real' AND cells::text ~* 'simulated|simulation|数据来源[：:]\s*模拟') THEN
    RAISE EXCEPTION '工厂汇总行身份、来源或格式无效' USING ERRCODE='22023'; END IF;
   SELECT * INTO oldrow FROM integration.robot_result_row WHERE source_id=source AND record_id=item->>'record_id' ORDER BY version DESC LIMIT 1;
   IF FOUND AND (oldrow.serial_number<>archive.serial_number OR oldrow.model<>archive.model OR oldrow.suite<>cells->>4
    OR oldrow.level<>cells->>6 OR oldrow.case_code<>cells->>7 OR oldrow.original_check_id<>cells->>8) THEN
    RAISE EXCEPTION '同一记录编号不可改绑SN、机型、体系、项目或子项身份' USING ERRCODE='P0001'; END IF;
   -- Unmeasured template rows can appear in either export. A recorded outcome
   -- fixes its source kind across versions, even when the original CSV changes.
   IF EXISTS(SELECT 1 FROM integration.robot_result_row prior
    JOIN integration.robot_result_archive prior_archive ON prior_archive.id=prior.archive_id
    WHERE prior.source_id=source AND prior.record_id=item->>'record_id'
      AND prior.verdict NOT IN ('未测试','不适用') AND prior_archive.source_kind<>archive.source_kind) THEN
    RAISE EXCEPTION '已有测试结论的记录编号不可改绑实测或模拟来源' USING ERRCODE='PT005'; END IF;
   number:=coalesce(oldrow.version,0)+1;
   INSERT INTO integration.robot_result_row(archive_id,source_id,record_id,version,serial_number,model,suite,level,case_code,original_check_id,test_name,verdict,cell_values,row_sha256)
   VALUES(archive.id,source,item->>'record_id',number,archive.serial_number,archive.model,cells->>4,cells->>6,cells->>7,cells->>8,cells->>9,cells->>15,cells,
    encode(public.digest(cells::text,'sha256'),'hex'));
  END LOOP;
 END IF;
 INSERT INTO integration.robot_result_request(actor_id,idempotency_key,operation,request_sha256,archive_id)
  VALUES(iam.current_user_id(),p_key,'CREATE',digest,archive.id);
 RETURN archive.public_id;
END $$;
