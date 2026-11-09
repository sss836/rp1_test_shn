-- Display registered research samples with current observations and approved case history.
SET LOCAL lock_timeout = '5s';

CREATE FUNCTION integration.list_whole_machine_overview(p_limit integer) RETURNS jsonb
LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog AS $$
    WITH bounds AS (
        SELECT least(greatest(coalesce(p_limit,100),1),200) AS row_limit,statement_timestamp() AS as_of_at
    ), actor AS (
        SELECT iam.current_user_id() AS user_id, iam.is_system_admin() AS is_admin
        WHERE iam.current_principal_kind()='HUMAN'
          AND iam.current_user_role() IN ('SYSTEM_ADMIN','TEST_EXECUTOR','VIEWER')
    ), reported AS MATERIALIZED (
        SELECT p.public_id AS source_id, r.value->>'robot_id' AS robot_id,
            p.station_name,p.last_seen_at,a.id AS linked_id,a.public_id AS asset_id,
            a.asset_code,coalesce(nullif(a.display_name,''),a.asset_code) AS asset_name,
            CASE WHEN a.id IS NOT NULL THEN coalesce(a.serial_number,r.value->>'serial_number')
                 WHEN NOT (r.value ? 'asset_id') THEN r.value->>'serial_number' END AS serial_number,
            CASE WHEN a.id IS NOT NULL THEN coalesce(w.model,r.value->>'model')
                 WHEN NOT (r.value ? 'asset_id') THEN r.value->>'model' END AS model,
            coalesce((r.value->>'online')::boolean AND p.last_seen_at>b.as_of_at-interval '45 seconds'
                AND s.revoked_at IS NULL AND s.expires_at>b.as_of_at
                AND u.enabled AND NOT u.must_change_password AND u.principal_kind='HUMAN'
                AND u.role IN ('SYSTEM_ADMIN','TEST_EXECUTOR'),false) AS online,
            CASE WHEN a.id IS NOT NULL OR NOT (r.value ? 'asset_id') THEN r.value->'run' END AS reported_run
        FROM actor CROSS JOIN integration.whole_machine_presence p
        JOIN iam.app_user u ON u.id=p.user_id
        LEFT JOIN iam.auth_session s ON s.id=p.auth_session_id AND s.user_id=p.user_id
        CROSS JOIN bounds b
        CROSS JOIN LATERAL jsonb_array_elements(p.robots) r
        LEFT JOIN test.asset a ON a.public_id=(r.value->>'asset_id')::uuid
            AND a.asset_kind='WHOLE_MACHINE' AND NOT a.voided AND iam.can_access_asset(a.id,false)
        LEFT JOIN test.whole_machine_profile w ON w.asset_id=a.id
        WHERE p.user_id=actor.user_id OR actor.is_admin
    ), reported_cards AS (
        SELECT * FROM reported WHERE linked_id IS NULL
        UNION ALL
        (SELECT DISTINCT ON (linked_id) * FROM reported WHERE linked_id IS NOT NULL
         ORDER BY linked_id,online DESC,last_seen_at DESC,source_id,robot_id)
    ), registered_cards AS (
        SELECT NULL::uuid AS source_id,NULL::text AS robot_id,NULL::text AS station_name,
            NULL::timestamptz AS last_seen_at,a.id AS linked_id,a.public_id AS asset_id,
            a.asset_code,coalesce(nullif(a.display_name,''),a.asset_code) AS asset_name,
            a.serial_number,w.model,false AS online,NULL::jsonb AS reported_run
        FROM actor CROSS JOIN test.asset a
        LEFT JOIN test.whole_machine_profile w ON w.asset_id=a.id
        WHERE a.asset_kind='WHOLE_MACHINE' AND a.creation_scenario='RND_TEST' AND NOT a.voided
          AND iam.can_access_asset(a.id,false)
          AND NOT EXISTS (SELECT 1 FROM reported r WHERE r.linked_id=a.id)
    ), recent AS MATERIALIZED (
        SELECT * FROM (SELECT * FROM reported_cards UNION ALL SELECT * FROM registered_cards) cards
        ORDER BY online DESC,last_seen_at DESC NULLS LAST,source_id,robot_id,asset_code
        LIMIT (SELECT row_limit+1 FROM bounds)
    ), selected AS MATERIALIZED (
        SELECT * FROM recent
        ORDER BY online DESC,last_seen_at DESC NULLS LAST,source_id,robot_id,asset_code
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
            'asset_code',r.asset_code,'asset_name',r.asset_name,
            'serial_number',r.serial_number,'model',r.model,'online',r.online,
            'run',CASE WHEN r.online THEN r.reported_run END,'cases',coalesce(h.cases,'[]'::jsonb))
            ORDER BY r.online DESC,r.last_seen_at DESC NULLS LAST,r.source_id,r.robot_id,r.asset_code)
            FROM selected r LEFT JOIN asset_cases h ON h.linked_id=r.linked_id),'[]'::jsonb),
        'as_of_at',b.as_of_at,'offline_after_seconds',45,'truncated',(SELECT count(*) FROM recent)>b.row_limit)
    FROM bounds b;
$$;

REVOKE ALL ON FUNCTION integration.list_whole_machine_overview(integer) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION integration.list_whole_machine_overview(integer) TO __RP1_APP_USER__;
