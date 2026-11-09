-- Transient display snapshots. There is no execution identity or data approval write here.
SET LOCAL lock_timeout = '5s';

CREATE TABLE integration.whole_machine_presence (
    user_id bigint NOT NULL REFERENCES iam.app_user(id),
    installation_id uuid NOT NULL,
    public_id uuid NOT NULL DEFAULT public.uuid_v7() UNIQUE,
    auth_session_id bigint REFERENCES iam.auth_session(id) ON DELETE SET NULL,
    station_name text NOT NULL CHECK (length(btrim(station_name)) BETWEEN 1 AND 128),
    robots jsonb NOT NULL CHECK (jsonb_typeof(robots)='array' AND jsonb_array_length(robots)<=32
        AND octet_length(robots::text)<=262144),
    last_seen_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (user_id,installation_id)
);
CREATE INDEX ix_whole_machine_presence_session ON integration.whole_machine_presence(auth_session_id);
ALTER TABLE integration.whole_machine_presence ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON integration.whole_machine_presence FROM PUBLIC,__RP1_APP_USER__;

CREATE INDEX ix_execution_approved_asset_history ON test.test_execution
    (asset_id,normalized_ended_at DESC,id DESC)
    WHERE approved_submission_id IS NOT NULL AND status IN ('COMPLETED','FAILED','BLOCKED');

CREATE FUNCTION integration.record_whole_machine_presence(
    p_installation uuid,p_session uuid,p_station text,p_robots jsonb
) RETURNS TABLE(source_id uuid,last_seen_at timestamptz)
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
DECLARE
    actor bigint := iam.current_user_id();
    session_id bigint;
    robot jsonb;
    active_run jsonb;
    started timestamptz;
BEGIN
    SELECT s.id INTO session_id FROM iam.auth_session s
    JOIN iam.app_user u ON u.id=s.user_id
    WHERE s.public_id=p_session AND s.user_id=actor
      AND s.revoked_at IS NULL AND s.expires_at>clock_timestamp()
      AND u.enabled AND NOT u.must_change_password AND u.principal_kind='HUMAN'
      AND u.role IN ('SYSTEM_ADMIN','TEST_EXECUTOR');
    IF session_id IS NULL THEN
        RAISE EXCEPTION '需要有效执行员会话' USING ERRCODE='42501';
    END IF;
    IF p_installation IS NULL OR p_station IS NULL
       OR length(btrim(p_station)) NOT BETWEEN 1 AND 128 OR p_station ~ '[[:cntrl:]]'
       OR jsonb_typeof(p_robots) IS DISTINCT FROM 'array' THEN
        RAISE EXCEPTION '心跳参数无效' USING ERRCODE='22023';
    END IF;
    IF jsonb_array_length(p_robots)>32 OR octet_length(p_robots::text)>262144 THEN
        RAISE EXCEPTION '心跳超过大小限制' USING ERRCODE='22023';
    END IF;
    IF EXISTS(SELECT 1 FROM jsonb_array_elements(p_robots) x GROUP BY x->>'robot_id' HAVING count(*)>1) THEN
        RAISE EXCEPTION '心跳中机器人标识重复' USING ERRCODE='22023';
    END IF;
    FOR robot IN SELECT value FROM jsonb_array_elements(p_robots) LOOP
        IF jsonb_typeof(robot) IS DISTINCT FROM 'object' THEN
            RAISE EXCEPTION '机器人状态不是对象' USING ERRCODE='22023';
        END IF;
        IF robot-ARRAY['robot_id','online','serial_number','model','asset_id','run']<>'{}'::jsonb
           OR jsonb_typeof(robot->'robot_id') IS DISTINCT FROM 'string'
           OR length(btrim(robot->>'robot_id')) NOT BETWEEN 1 AND 128
           OR robot->>'robot_id' ~ '[[:cntrl:]]'
           OR jsonb_typeof(robot->'online') IS DISTINCT FROM 'boolean'
           OR EXISTS(SELECT 1 FROM jsonb_each(robot) field
               WHERE field.key IN ('serial_number','model') AND (
                   jsonb_typeof(field.value) IS DISTINCT FROM 'string'
                   OR length(btrim(robot->>field.key)) NOT BETWEEN 1 AND 255
                   OR robot->>field.key ~ '[[:cntrl:]]')) THEN
            RAISE EXCEPTION '机器人状态字段无效' USING ERRCODE='22023';
        END IF;
        IF robot ? 'asset_id' THEN
            IF jsonb_typeof(robot->'asset_id') IS DISTINCT FROM 'string'
               OR length(robot->>'asset_id')<>36 THEN
                RAISE EXCEPTION '整机样品标识无效' USING ERRCODE='22023';
            END IF;
            IF NOT EXISTS(SELECT 1 FROM test.asset a WHERE a.public_id=(robot->>'asset_id')::uuid
                AND a.asset_kind='WHOLE_MACHINE' AND NOT a.voided AND iam.can_access_asset(a.id,false)) THEN
                RAISE EXCEPTION '整机样品不可访问' USING ERRCODE='P0651';
            END IF;
        END IF;
        IF robot ? 'run' THEN
            active_run := robot->'run';
            IF jsonb_typeof(active_run) IS DISTINCT FROM 'object' THEN
                RAISE EXCEPTION '活动测试不是对象' USING ERRCODE='22023';
            END IF;
            IF active_run-ARRAY['name','case_code','started_at']<>'{}'::jsonb
               OR jsonb_typeof(active_run->'name') IS DISTINCT FROM 'string'
               OR length(btrim(active_run->>'name')) NOT BETWEEN 1 AND 200
               OR active_run->>'name' ~ '[[:cntrl:]]'
               OR jsonb_typeof(active_run->'started_at') IS DISTINCT FROM 'string'
               OR active_run->>'started_at' !~ '^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d{1,6})?(Z|[+-]\d{2}:\d{2})$' THEN
                RAISE EXCEPTION '活动测试字段无效' USING ERRCODE='22023';
            END IF;
            started := (active_run->>'started_at')::timestamptz;
            IF NOT isfinite(started) OR started>clock_timestamp()+interval '5 minutes' THEN
                RAISE EXCEPTION '活动测试开始时间无效' USING ERRCODE='22023';
            END IF;
            IF active_run ? 'case_code' AND (
                jsonb_typeof(active_run->'case_code') IS DISTINCT FROM 'string'
                OR active_run->>'case_code' !~ '^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$'
                OR NOT EXISTS(SELECT 1 FROM catalog.test_case c JOIN catalog.test_case_version v ON v.test_case_id=c.id
                    WHERE c.case_code=active_run->>'case_code' AND c.enabled
                      AND c.asset_kind='WHOLE_MACHINE' AND v.status='PUBLISHED')) THEN
                RAISE EXCEPTION '活动测试用例须为已发布的整机用例' USING ERRCODE='22023';
            END IF;
        END IF;
    END LOOP;

    RETURN QUERY
    INSERT INTO integration.whole_machine_presence AS p(user_id,installation_id,auth_session_id,station_name,robots)
    VALUES(actor,p_installation,session_id,btrim(p_station),p_robots)
    ON CONFLICT(user_id,installation_id) DO UPDATE SET auth_session_id=excluded.auth_session_id,
        station_name=excluded.station_name,robots=excluded.robots,last_seen_at=clock_timestamp()
    RETURNING p.public_id,p.last_seen_at;
END $$;

CREATE FUNCTION integration.list_whole_machine_robots(p_limit integer) RETURNS jsonb
LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog AS $$
    WITH bounds AS (
        SELECT least(greatest(coalesce(p_limit,100),1),200) AS row_limit,statement_timestamp() AS as_of_at
    ), recent AS MATERIALIZED (
        SELECT p.public_id AS source_id, r.value->>'robot_id' AS robot_id,
            p.station_name,p.last_seen_at,a.id AS linked_id,a.public_id AS asset_id,
            CASE WHEN a.id IS NOT NULL THEN coalesce(a.serial_number,r.value->>'serial_number')
                 WHEN NOT (r.value ? 'asset_id') THEN r.value->>'serial_number' END AS serial_number,
            CASE WHEN a.id IS NOT NULL THEN coalesce(w.model,r.value->>'model')
                 WHEN NOT (r.value ? 'asset_id') THEN r.value->>'model' END AS model,
            coalesce((r.value->>'online')::boolean AND p.last_seen_at>b.as_of_at-interval '45 seconds'
                AND s.revoked_at IS NULL AND s.expires_at>b.as_of_at
                AND u.enabled AND NOT u.must_change_password AND u.principal_kind='HUMAN'
                AND u.role IN ('SYSTEM_ADMIN','TEST_EXECUTOR'),false) AS online,
            CASE WHEN a.id IS NOT NULL OR NOT (r.value ? 'asset_id') THEN r.value->'run' END AS reported_run
        FROM integration.whole_machine_presence p
        JOIN iam.app_user u ON u.id=p.user_id
        LEFT JOIN iam.auth_session s ON s.id=p.auth_session_id AND s.user_id=p.user_id
        CROSS JOIN bounds b
        CROSS JOIN LATERAL jsonb_array_elements(p.robots) r
        LEFT JOIN test.asset a ON a.public_id=(r.value->>'asset_id')::uuid
            AND a.asset_kind='WHOLE_MACHINE' AND NOT a.voided AND iam.can_access_asset(a.id,false)
        LEFT JOIN test.whole_machine_profile w ON w.asset_id=a.id
        WHERE iam.current_principal_kind()='HUMAN' AND iam.current_user_role() IN ('SYSTEM_ADMIN','TEST_EXECUTOR','VIEWER')
          AND (p.user_id=iam.current_user_id() OR iam.is_system_admin())
        ORDER BY online DESC,p.last_seen_at DESC,p.public_id,robot_id
        LIMIT (SELECT row_limit+1 FROM bounds)
    ), selected AS MATERIALIZED (
        SELECT * FROM recent ORDER BY online DESC,last_seen_at DESC,source_id,robot_id
        LIMIT (SELECT row_limit FROM bounds)
    ), asset_cases AS (
        SELECT assets.linked_id,h.cases
        FROM (SELECT DISTINCT linked_id FROM selected WHERE linked_id IS NOT NULL) assets
        CROSS JOIN LATERAL (
            SELECT jsonb_agg(jsonb_build_object('case_code',history.case_code,'test_name',history.test_name,
                'execution_id',history.execution_id) ORDER BY history.ended_at DESC NULLS LAST,history.execution_order DESC) AS cases
            FROM (
                SELECT * FROM (
                    SELECT DISTINCT ON (c.id) c.case_code,c.name AS test_name,e.public_id AS execution_id,
                        e.normalized_ended_at AS ended_at,e.id AS execution_order
                    FROM test.test_execution e
                    JOIN integration.data_submission s ON s.id=e.approved_submission_id
                        AND s.campaign_id=e.campaign_id AND s.status='APPROVED'
                    JOIN integration.data_submission_review rv ON rv.submission_id=s.id
                        AND rv.revision=s.revision AND rv.decision='APPROVED'
                    JOIN integration.archive_submission snap ON snap.submission_id=s.id AND snap.submission_revision=s.revision
                    JOIN catalog.test_case_version v ON v.id=e.test_case_version_id
                    JOIN catalog.test_case c ON c.id=v.test_case_id AND c.asset_kind='WHOLE_MACHINE'
                    WHERE e.asset_id=assets.linked_id AND e.status IN ('COMPLETED','FAILED','BLOCKED')
                      AND (v.status='PUBLISHED' OR (v.status='RETIRED' AND v.published_at IS NOT NULL))
                      AND iam.can_access_campaign(e.campaign_id,false)
                      AND integration.execution_data_domain(e.id)='RESEARCH'
                    ORDER BY c.id,e.normalized_ended_at DESC NULLS LAST,e.id DESC
                ) latest
                ORDER BY ended_at DESC NULLS LAST,execution_order DESC LIMIT 50
            ) history
        ) h
    )
    SELECT jsonb_build_object(
        'items',coalesce((SELECT jsonb_agg(jsonb_build_object('source_id',r.source_id,'robot_id',r.robot_id,
            'station_name',r.station_name,'last_seen_at',r.last_seen_at,'asset_id',r.asset_id,
            'serial_number',r.serial_number,'model',r.model,'online',r.online,
            'run',CASE WHEN r.online THEN r.reported_run END,'cases',coalesce(h.cases,'[]'::jsonb))
            ORDER BY r.online DESC,r.last_seen_at DESC,r.source_id,r.robot_id)
            FROM selected r LEFT JOIN asset_cases h ON h.linked_id=r.linked_id),'[]'::jsonb),
        'as_of_at',b.as_of_at,'offline_after_seconds',45,'truncated',(SELECT count(*) FROM recent)>b.row_limit)
    FROM bounds b;
$$;

REVOKE ALL ON FUNCTION integration.record_whole_machine_presence(uuid,uuid,text,jsonb),
    integration.list_whole_machine_robots(integer) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION integration.record_whole_machine_presence(uuid,uuid,text,jsonb),
    integration.list_whole_machine_robots(integer) TO __RP1_APP_USER__;
