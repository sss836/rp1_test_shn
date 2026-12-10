-- Factory aging only. These predicates never grant general test or setup writes.
CREATE FUNCTION integration.factory_aging_station_allowed(p_code text)
RETURNS boolean LANGUAGE sql STABLE SECURITY DEFINER
SET search_path=pg_catalog,integration,test AS $$
    SELECT EXISTS (
        SELECT FROM integration.factory_station_scope f
        JOIN test.station st ON st.id=f.station_id
        JOIN test.lab l ON l.id=st.lab_id
        JOIN test.site site ON site.id=l.site_id
        WHERE f.enabled AND st.enabled AND l.enabled AND site.enabled
          AND integration.trusted_bench(st.station_code)=integration.trusted_bench(p_code)
    )
$$;

CREATE FUNCTION integration.factory_aging_archive_owned(p_id bigint, p_owner bigint)
RETURNS boolean LANGUAGE sql STABLE SECURITY DEFINER
SET search_path=pg_catalog,integration AS $$
    SELECT EXISTS (
        SELECT FROM integration.execution_archive a
        CROSS JOIN LATERAL integration.archive_domain_internal(a.id) d
        WHERE a.id=p_id AND a.owner_id=p_owner AND a.origin='HMI'
          AND d.data_domain='FACTORY' AND integration.factory_aging_station_allowed(d.bench_id)
    )
$$;

CREATE FUNCTION integration.factory_aging_presence_allowed(p_bench text, p_runs jsonb)
RETURNS boolean LANGUAGE sql STABLE SECURITY DEFINER
SET search_path=pg_catalog,integration AS $$
    SELECT integration.factory_aging_station_allowed(p_bench)
       AND NOT EXISTS (
           SELECT FROM jsonb_array_elements(p_runs) r
           WHERE NOT COALESCE(
               (r->>'data_domain'='FACTORY'
                AND COALESCE(integration.trusted_bench(r->>'bench_id'), integration.trusted_bench(p_bench))
                    = integration.trusted_bench(p_bench)
                AND COALESCE(r->>'campaign_id','')='' AND COALESCE(r->>'cycle_id','')=''
                AND COALESCE(r->>'asset_id','')='' AND COALESCE(r->>'configuration_id','')=''
                AND COALESCE(r->>'test_case_version_id','')='')
               OR (r->>'data_domain' IS NULL AND r->>'state'='idle'
                   AND COALESCE(r->>'execution_uuid','')='' AND COALESCE(r->>'test_id','')=''
                   AND COALESCE(r->>'sample_id','')=''), false)
       )
$$;

CREATE FUNCTION integration.factory_aging_current_bench(p_session uuid)
RETURNS text LANGUAGE sql STABLE SECURITY DEFINER
SET search_path=pg_catalog,integration,iam AS $$
    SELECT integration.trusted_bench(p.bench_id)
    FROM integration.hmi_presence p
    JOIN iam.auth_session s ON s.id=p.auth_session_id
    WHERE iam.current_principal_kind()='HUMAN' AND iam.current_user_role()='FACTORY_VIEWER'
      AND p.user_id=iam.current_user_id() AND s.public_id=p_session AND s.revoked_at IS NULL
      AND s.expires_at>statement_timestamp()
      AND p.disconnected_at IS NULL AND p.last_seen_at>statement_timestamp()-interval '45 seconds'
      AND integration.factory_aging_station_allowed(p.bench_id)
    ORDER BY p.last_seen_at DESC,p.connection_id DESC LIMIT 1
$$;

CREATE FUNCTION integration.factory_aging_stations(p_session uuid)
RETURNS TABLE(id uuid,code text,name text,station_type text,can_edit boolean)
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path=pg_catalog,integration,test AS $$
    SELECT st.public_id, integration.trusted_bench(st.station_code), st.name, st.station_type, false
    FROM test.station st
    WHERE st.enabled AND EXISTS (
        SELECT FROM integration.factory_station_scope f
        WHERE f.station_id=st.id AND f.enabled
    ) AND integration.trusted_bench(st.station_code)=integration.factory_aging_current_bench(p_session)
    ORDER BY st.public_id
$$;

-- Offer submitted/owned factory SNs from this bench without exposing the research asset catalog.
CREATE FUNCTION integration.factory_aging_samples(p_session uuid)
RETURNS TABLE(id uuid,code text,asset_kind text,target_part_code text,running boolean)
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path=pg_catalog,integration,iam AS $$
    WITH current_bench AS (SELECT integration.factory_aging_current_bench(p_session) AS code),
    candidates AS (
        SELECT a.public_id, d.serial_number, a.created_at
        FROM current_bench b
        JOIN integration.archive_domain_revision d ON integration.trusted_bench(d.bench_id)=b.code
        JOIN integration.execution_archive a ON a.id=d.archive_id
        WHERE d.data_domain='FACTORY' AND a.origin='HMI' AND d.serial_number IS NOT NULL
          AND d.revision=(SELECT max(newer.revision) FROM integration.archive_domain_revision newer WHERE newer.archive_id=a.id)
          AND (a.owner_id=iam.current_user_id() OR EXISTS (
              SELECT FROM integration.factory_submission s WHERE s.archive_id=a.id AND s.status='APPROVED'
          ))
        ORDER BY a.created_at DESC,a.public_id LIMIT 300
    )
    SELECT DISTINCT ON (c.serial_number) c.public_id,c.serial_number,'MODULE'::text,NULL::text,
        EXISTS (
            SELECT FROM current_bench b
            JOIN integration.hmi_presence p ON integration.trusted_bench(p.bench_id)=b.code
            JOIN iam.auth_session s ON s.id=p.auth_session_id
            JOIN iam.app_user u ON u.id=p.user_id
            CROSS JOIN LATERAL jsonb_array_elements(p.runs) r
            WHERE p.disconnected_at IS NULL AND p.last_seen_at>statement_timestamp()-interval '45 seconds'
              AND p.snapshot_at>statement_timestamp()-interval '20 seconds'
              AND u.enabled AND NOT u.must_change_password
              AND s.revoked_at IS NULL AND s.expires_at>statement_timestamp()
              AND r->>'data_domain'='FACTORY' AND r->>'serial_number'=c.serial_number
              AND r->>'state' IN ('armed','running','paused','stopping')
        )
    FROM candidates c ORDER BY c.serial_number,c.created_at DESC,c.public_id
$$;

REVOKE ALL ON FUNCTION integration.factory_aging_station_allowed(text),
    integration.factory_aging_archive_owned(bigint,bigint),
    integration.factory_aging_presence_allowed(text,jsonb),
    integration.factory_aging_current_bench(uuid),
    integration.factory_aging_stations(uuid),integration.factory_aging_samples(uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION integration.factory_aging_stations(uuid),integration.factory_aging_samples(uuid)
    TO __RP1_APP_USER__;
