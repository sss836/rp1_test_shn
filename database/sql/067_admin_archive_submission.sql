-- A submission belongs to the original archive owner. Each revision records
-- the authenticated person who sent that version to review.
CREATE FUNCTION integration.record_test_submission(
    p jsonb, p_expected integer, p_key text, p_reason text, p_owner bigint
) RETURNS uuid LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, integration, iam, public AS $$
DECLARE
    actor bigint := iam.current_user_id();
    ctx record;
    s integration.data_submission%ROWTYPE;
    receipt integration.data_submission_revision%ROWTYPE;
    digest text := encode(public.digest(convert_to(jsonb_build_object(
        'payload',p,'expected',p_expected,'reason',p_reason
    )::text,'UTF8'),'sha256'),'hex');
BEGIN
    IF iam.current_principal_kind() <> 'HUMAN' OR NOT iam.can_write_business()
       OR (p_owner IS DISTINCT FROM actor AND NOT iam.is_system_admin()) THEN
        RAISE EXCEPTION '需要执行员或管理员身份' USING ERRCODE='42501';
    END IF;
    IF p IS NULL OR p_expected IS NULL OR p_key IS NULL OR p_reason IS NULL
        OR jsonb_typeof(p) <> 'object' OR octet_length(p::text)>8192
        OR length(p_key) NOT BETWEEN 8 AND 200 OR length(btrim(p_reason)) NOT BETWEEN 3 AND 300
        OR p_expected < 0 THEN RAISE EXCEPTION '提交参数无效' USING ERRCODE='22023'; END IF;
    IF (SELECT count(*) FROM jsonb_object_keys(p)) <> 18 OR EXISTS (SELECT 1 FROM jsonb_each(p) e WHERE e.value='null'::jsonb) OR EXISTS (
        SELECT 1 FROM jsonb_object_keys(p) k WHERE k <> ALL(ARRAY[
            'execution_uuid','campaign_id','cycle_id','segment_id','asset_id','configuration_id',
            'test_case_version_id','station_id','started_at','ended_at','active_seconds','completed_cycles',
            'source_status','data_quality','clock_quality','exception_count','summary','evidence_sha256'])
    ) THEN RAISE EXCEPTION '只接受有界测试摘要，禁止附件与时序数据' USING ERRCODE='22023'; END IF;
    PERFORM pg_advisory_xact_lock(hashtextextended(actor::text || ':' || p_key,0));
    SELECT * INTO receipt FROM integration.data_submission_revision WHERE submitter_id=actor AND idempotency_key=p_key;
    IF FOUND THEN
        IF receipt.request_hash <> digest THEN RAISE EXCEPTION '幂等键内容冲突' USING ERRCODE='P0001'; END IF;
        SELECT * INTO s FROM integration.data_submission WHERE id=receipt.submission_id;
        IF s.submitter_id IS DISTINCT FROM p_owner THEN
            RAISE EXCEPTION '提交身份必须与归档所有人一致' USING ERRCODE='42501';
        END IF;
        RETURN s.public_id;
    END IF;
    IF p->>'source_status' NOT IN ('passed','failed','blocked')
        OR p->>'data_quality' NOT IN ('VALID','PARTIAL','INVALID','MISSING')
        OR p->>'clock_quality' NOT IN ('VALID','PARTIAL','INVALID')
        OR (p->>'evidence_sha256') !~ '^[0-9a-f]{64}$' OR length(p->>'summary') > 500
        OR (p->>'active_seconds')::numeric NOT BETWEEN 0 AND 315360000
        OR (p->>'completed_cycles')::bigint NOT BETWEEN 0 AND 2147483647
        OR (p->>'exception_count')::bigint NOT BETWEEN 0 AND 2147483647
        OR NOT isfinite((p->>'started_at')::timestamptz) OR NOT isfinite((p->>'ended_at')::timestamptz)
        OR (p->>'ended_at')::timestamptz < (p->>'started_at')::timestamptz
        OR (p->>'ended_at')::timestamptz > clock_timestamp()+interval '5 minutes'
        OR (p->>'active_seconds')::numeric > extract(epoch FROM ((p->>'ended_at')::timestamptz-(p->>'started_at')::timestamptz))+.001
    THEN RAISE EXCEPTION '摘要状态、时长或证据摘要无效' USING ERRCODE='22023'; END IF;
    SELECT * INTO ctx FROM integration.submission_context(p);
    IF NOT FOUND THEN RAISE EXCEPTION '执行上下文无效或已停用' USING ERRCODE='22023'; END IF;
    PERFORM pg_advisory_xact_lock(hashtextextended(p->>'execution_uuid',1));
    SELECT * INTO s FROM integration.data_submission WHERE execution_uuid=(p->>'execution_uuid')::uuid FOR UPDATE;
    PERFORM set_config('app.change_reason',p_reason,true);
    IF s.id IS NULL THEN
        IF p_expected <> 0 THEN RAISE EXCEPTION '提交版本冲突' USING ERRCODE='P0001'; END IF;
        INSERT INTO integration.data_submission(execution_uuid,submitter_id,campaign_id,revision,status)
        VALUES((p->>'execution_uuid')::uuid,p_owner,ctx.campaign_id,1,'PENDING') RETURNING * INTO s;
    ELSE
        IF s.submitter_id IS DISTINCT FROM p_owner THEN RAISE EXCEPTION '不能提交他人的记录' USING ERRCODE='42501'; END IF;
        IF s.campaign_id <> ctx.campaign_id OR s.revision <> p_expected OR s.status <> 'REJECTED' THEN
            RAISE EXCEPTION '仅驳回的当前版本可重提，已批准记录不可改写' USING ERRCODE='P0001'; END IF;
        UPDATE integration.data_submission SET revision=revision+1,status='PENDING',updated_at=clock_timestamp()
        WHERE id=s.id RETURNING * INTO s;
    END IF;
    INSERT INTO integration.data_submission_revision(submission_id,revision,submitter_id,idempotency_key,request_hash,payload,reason)
    VALUES(s.id,s.revision,actor,p_key,digest,p,p_reason);
    RETURN s.public_id;
END $$;
REVOKE ALL ON FUNCTION integration.record_test_submission(jsonb,integer,text,text,bigint) FROM PUBLIC,__RP1_APP_USER__;

-- Generic summary submission still uses the authenticated actor as the owner.
CREATE OR REPLACE FUNCTION integration.submit_test_data_pre_archive(p jsonb,p_expected integer,p_key text,p_reason text)
RETURNS uuid LANGUAGE sql SECURITY DEFINER SET search_path=pg_catalog,integration,iam AS $$
    SELECT integration.record_test_submission(p,p_expected,p_key,p_reason,iam.current_user_id())
$$;

CREATE FUNCTION integration.submit_research_archive_as_admin(
    p_id uuid, p_archive_revision integer, p_submission_revision integer, p_key text, p_reason text
) RETURNS uuid LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, integration, iam, public AS $$
DECLARE
    actor bigint := iam.current_user_id();
    archive integration.execution_archive%ROWTYPE;
    receipt integration.archive_request%ROWTYPE;
    archive_execution_uuid uuid;
    request_digest text;
BEGIN
    IF iam.current_principal_kind() IS DISTINCT FROM 'HUMAN' OR NOT iam.is_system_admin() THEN
        RAISE EXCEPTION '仅系统管理员可以代送审' USING ERRCODE='42501';
    END IF;
    IF p_id IS NULL OR p_archive_revision IS NULL OR p_archive_revision < 0
        OR p_submission_revision IS NULL OR p_submission_revision < 0
        OR p_key IS NULL OR length(p_key) NOT BETWEEN 8 AND 200
        OR p_reason IS NULL OR length(btrim(p_reason)) NOT BETWEEN 3 AND 300 THEN
        RAISE EXCEPTION '提交参数无效' USING ERRCODE='22023';
    END IF;
    request_digest := encode(public.digest(convert_to(jsonb_build_object(
        'archive_id', p_id, 'archive_revision', p_archive_revision,
        'submission_revision', p_submission_revision, 'reason', p_reason
    )::text,'UTF8'),'sha256'),'hex');
    PERFORM pg_advisory_xact_lock(hashtextextended(actor::text || ':' || p_key,37));
    SELECT * INTO receipt FROM integration.archive_request WHERE actor_id=actor AND idempotency_key=p_key;
    IF FOUND THEN
        IF receipt.operation <> 'admin-submit' OR receipt.request_hash <> request_digest THEN
            RAISE EXCEPTION '送审幂等键内容冲突' USING ERRCODE='P0001';
        END IF;
        RETURN p_id;
    END IF;
    SELECT execution_uuid INTO archive_execution_uuid FROM integration.execution_archive WHERE public_id=p_id;
    IF NOT FOUND THEN RAISE EXCEPTION '归档不存在' USING ERRCODE='P0002'; END IF;
    PERFORM pg_advisory_xact_lock(hashtextextended(archive_execution_uuid::text,38));
    SELECT * INTO STRICT archive FROM integration.execution_archive WHERE public_id=p_id FOR UPDATE;
    IF archive.owner_id = actor THEN
        RAISE EXCEPTION '本人归档请使用普通送审入口' USING ERRCODE='42501';
    END IF;
    IF archive.revision <> p_archive_revision THEN
        RAISE EXCEPTION '核实或归类版本已变化，请刷新' USING ERRCODE='P0001';
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM iam.app_user u WHERE u.id=archive.owner_id AND u.enabled AND u.principal_kind='HUMAN'
           AND u.role IN ('SYSTEM_ADMIN','TEST_EXECUTOR')
    ) THEN RAISE EXCEPTION '原提交账号已停用或没有测试执行权限' USING ERRCODE='42501'; END IF;
    -- This is the current summary entry, including domain, evidence and formal context checks.
    PERFORM integration.record_test_submission(
        integration.archive_summary(archive.id),p_submission_revision,p_key,p_reason,archive.owner_id
    );
    INSERT INTO integration.archive_request(actor_id,idempotency_key,request_hash,archive_id,operation)
    VALUES(actor,p_key,request_digest,archive.id,'admin-submit');
    RETURN p_id;
END $$;
REVOKE ALL ON FUNCTION integration.submit_research_archive_as_admin(uuid,integer,integer,text,text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION integration.submit_research_archive_as_admin(uuid,integer,integer,text,text) TO __RP1_APP_USER__;

CREATE OR REPLACE FUNCTION integration.submission_person(p_user_id bigint)
RETURNS TABLE(username text,display_name text) LANGUAGE sql STABLE SECURITY DEFINER
SET search_path=pg_catalog,integration,iam AS $$
    SELECT u.username,u.display_name FROM iam.app_user u
    WHERE u.id=p_user_id AND iam.current_principal_kind()='HUMAN' AND iam.can_write_business()
      AND (EXISTS(SELECT 1 FROM integration.data_submission s WHERE s.submitter_id=u.id)
           OR EXISTS(SELECT 1 FROM integration.data_submission_revision v WHERE v.submitter_id=u.id)
           OR EXISTS(SELECT 1 FROM integration.data_submission_review r WHERE r.reviewer_id=u.id))
$$;
