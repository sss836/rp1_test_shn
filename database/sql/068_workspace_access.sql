-- Keep existing user and approval identities. Apply business-domain visibility before pagination.
ALTER TABLE iam.app_user DROP CONSTRAINT app_user_role_check;
ALTER TABLE iam.app_user ADD CONSTRAINT app_user_role_check CHECK
  (role IN ('SYSTEM_ADMIN','TEST_EXECUTOR','VIEWER','FACTORY_VIEWER','FACTORY_REVIEWER'));

CREATE OR REPLACE FUNCTION iam.can_review_factory() RETURNS boolean LANGUAGE sql STABLE AS $$
 SELECT coalesce(iam.current_principal_kind()='HUMAN' AND iam.current_user_role() IN ('SYSTEM_ADMIN','FACTORY_REVIEWER'),false)
$$;
CREATE OR REPLACE FUNCTION integration.robot_result_reader() RETURNS boolean LANGUAGE sql STABLE AS $$
 SELECT coalesce(iam.current_principal_kind()='HUMAN' AND iam.current_user_role() IN ('SYSTEM_ADMIN','FACTORY_REVIEWER','FACTORY_VIEWER'),false)
$$;
CREATE OR REPLACE FUNCTION integration.can_read_robot_result(p_id bigint) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog,integration,iam AS $$
 SELECT integration.robot_result_reader() AND EXISTS(SELECT FROM integration.robot_result_archive a
 WHERE a.id=p_id AND (iam.current_user_role()<>'FACTORY_VIEWER' OR a.status='APPROVED'))
$$;
CREATE OR REPLACE FUNCTION integration.can_read_archive(p_id bigint) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog,integration,iam AS $$
 SELECT coalesce(iam.is_internal_service() OR (iam.current_principal_kind()='HUMAN' AND
 CASE WHEN iam.is_system_admin() THEN true
 WHEN (integration.archive_domain_internal(p_id)).data_domain='FACTORY' THEN
   iam.current_user_role()='FACTORY_REVIEWER' OR (iam.current_user_role()='FACTORY_VIEWER' AND
     coalesce((SELECT s.status FROM integration.factory_submission s WHERE s.archive_id=p_id),
              (SELECT s.status FROM integration.execution_archive a JOIN integration.data_submission s ON s.id=a.submission_id
               WHERE a.id=p_id AND a.classification_revision IS NOT NULL))='APPROVED')
 ELSE iam.current_user_role()='TEST_EXECUTOR' OR (iam.current_user_role()='VIEWER' AND EXISTS
   (SELECT FROM integration.execution_archive a JOIN integration.data_submission s ON s.id=a.submission_id
    WHERE a.id=p_id AND a.classification_revision IS NOT NULL AND s.status='APPROVED'
    AND iam.can_access_campaign(s.campaign_id,false))) END),false)
$$;

CREATE FUNCTION integration.enforce_archive_workspace() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 IF iam.current_user_role() IN ('VIEWER','TEST_EXECUTOR') AND
   (NEW.data_domain='FACTORY' OR (integration.archive_domain_internal(NEW.archive_id)).data_domain='FACTORY') THEN
   RAISE EXCEPTION 'factory workspace required' USING ERRCODE='42501';
 END IF;
 RETURN NEW;
END $$;
ALTER FUNCTION integration.enforce_archive_workspace() SECURITY DEFINER SET search_path=pg_catalog,integration,iam;
CREATE TRIGGER enforce_archive_workspace BEFORE INSERT ON integration.archive_domain_revision
 FOR EACH ROW EXECUTE FUNCTION integration.enforce_archive_workspace();

CREATE FUNCTION iam.admin_change_workspace_role(p_target uuid,p_expected text,p_role text,p_reason text,p_request text,p_ip inet)
RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,iam,audit AS $$
DECLARE target iam.app_user%ROWTYPE;
BEGIN
 IF NOT iam.is_system_admin() THEN RAISE EXCEPTION 'administrator required' USING ERRCODE='42501'; END IF;
 IF p_role NOT IN ('SYSTEM_ADMIN','TEST_EXECUTOR','VIEWER','FACTORY_VIEWER','FACTORY_REVIEWER')
    OR nullif(btrim(p_reason),'') IS NULL THEN RAISE EXCEPTION 'invalid change' USING ERRCODE='22023'; END IF;
 SELECT * INTO target FROM iam.app_user WHERE public_id=p_target AND principal_kind='HUMAN' AND enabled FOR UPDATE;
 IF NOT FOUND OR target.id=iam.current_user_id() OR target.role<>p_expected THEN RETURN false; END IF;
 IF target.role=p_role THEN RETURN true; END IF;
 UPDATE iam.app_user SET role=p_role WHERE id=target.id;
 UPDATE iam.auth_session SET revoked_at=clock_timestamp() WHERE user_id=target.id AND revoked_at IS NULL;
 INSERT INTO audit.security_event(event_type,actor_user_id,username,outcome,request_id,source_ip,metadata)
 VALUES ('WORKSPACE_ROLE_CHANGE',iam.current_user_id(),target.username,'SUCCESS',p_request,p_ip,
   jsonb_build_object('user_public_id',p_target,'previous_role',target.role,'role',p_role,'reason',p_reason));
 RETURN true;
END $$;
REVOKE ALL ON FUNCTION iam.admin_change_workspace_role(uuid,text,text,text,text,inet) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION iam.admin_change_workspace_role(uuid,text,text,text,text,inet) TO __RP1_APP_USER__;

CREATE OR REPLACE FUNCTION iam.admin_create_user(
    p_username text,
    p_display_name text,
    p_role text,
    p_password_hash text,
    p_must_change_password boolean,
    p_request_id text,
    p_source_ip inet
)
RETURNS uuid
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, iam, audit, public
AS $$
DECLARE
    v_user_id bigint;
    v_public_id uuid;
    v_username text := lower(btrim(p_username));
BEGIN
    IF NOT iam.is_system_admin() THEN
        RAISE EXCEPTION 'administrator role required' USING ERRCODE = '42501';
    END IF;
    IF v_username = '' OR p_role NOT IN ('VIEWER', 'TEST_EXECUTOR', 'SYSTEM_ADMIN','FACTORY_REVIEWER','FACTORY_VIEWER')
       OR p_password_hash NOT LIKE '$argon2id$%' THEN
        RAISE EXCEPTION 'invalid user parameters' USING ERRCODE = '22023';
    END IF;

    INSERT INTO iam.app_user(
        username, display_name, role, principal_kind, enabled, must_change_password
    ) VALUES (
        v_username, btrim(p_display_name), p_role, 'HUMAN', true,
        CASE WHEN p_role IN ('FACTORY_REVIEWER','FACTORY_VIEWER') THEN true ELSE coalesce(p_must_change_password, true) END
    )
    RETURNING id, public_id INTO v_user_id, v_public_id;

    INSERT INTO iam.user_credential(user_id, password_hash, hash_algorithm)
    VALUES (v_user_id, p_password_hash, 'argon2id');

    INSERT INTO audit.security_event(
        event_type, actor_user_id, username, outcome,
        request_id, source_ip, metadata
    ) VALUES (
        'USER_CREATE', iam.current_user_id(), v_username, 'SUCCESS',
        coalesce(p_request_id, ''), p_source_ip,
        jsonb_build_object('user_public_id', v_public_id, 'role', p_role)
    );
    RETURN v_public_id;
END;
$$;

-- Monitoring is read-only and uses the same factory station/run scope as before.
CREATE OR REPLACE FUNCTION integration.list_factory_benches(p_after uuid,p_limit integer)
RETURNS TABLE(station_id uuid,bench_id text,name text,site_name text,lab_name text,available boolean,connections jsonb)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog,integration,iam,test AS $$
 WITH selected AS (
  SELECT s.*,f.source AS scope_source,l.name AS lab_name,l.enabled AS lab_enabled,site.name AS site_name,site.enabled AS site_enabled
  FROM integration.factory_station_scope f JOIN test.station s ON s.id=f.station_id
  JOIN test.lab l ON l.id=s.lab_id JOIN test.site site ON site.id=l.site_id
  WHERE f.enabled AND integration.robot_result_reader() AND (p_after IS NULL OR s.public_id>p_after)
  ORDER BY s.public_id LIMIT greatest(1,least(p_limit,101))
 )
 SELECT s.public_id,s.station_code,s.name,s.site_name,s.lab_name,s.enabled AND s.lab_enabled AND s.site_enabled,
 coalesce((SELECT jsonb_agg(c.payload ORDER BY c.last_seen_at DESC,c.installation_id) FROM (
  SELECT p.last_seen_at,p.installation_id,jsonb_build_object(
   'scope_source',s.scope_source,'scope_unconfirmed',EXISTS(SELECT 1 FROM jsonb_array_elements(p.runs) r WHERE coalesce(r->>'data_domain','UNCLASSIFIED')='UNCLASSIFIED'),
   'connection_id',p.connection_id,'installation_id',p.installation_id,'station_name',p.station_name,'bench_id',p.bench_id,
   'operator_name',u.username,'operator_display_name',u.display_name,
   'online',p.disconnected_at IS NULL AND p.last_seen_at>statement_timestamp()-interval '45 seconds'
       AND session.revoked_at IS NULL AND session.expires_at>statement_timestamp() AND u.enabled AND NOT u.must_change_password,
   'connected_at',p.connected_at,'last_seen_at',p.last_seen_at,'snapshot_at',p.snapshot_at,
   'runs',coalesce((SELECT jsonb_agg(r||jsonb_build_object('scope_unconfirmed',coalesce(r->>'data_domain','UNCLASSIFIED')<>'FACTORY')) FROM jsonb_array_elements(p.runs) r WHERE coalesce(r->>'data_domain','UNCLASSIFIED') IN ('FACTORY','UNCLASSIFIED')),'[]'::jsonb),
   'scope_conflict',EXISTS(SELECT 1 FROM jsonb_array_elements(p.runs) r WHERE r->>'data_domain'='RESEARCH' AND coalesce(r->>'state','unknown') NOT IN ('idle','completed')),
   'plc',p.plc
  ) AS payload
  FROM integration.hmi_presence p JOIN iam.app_user u ON u.id=p.user_id JOIN iam.auth_session session ON session.id=p.auth_session_id
  WHERE upper(btrim(p.bench_id))=upper(btrim(s.station_code))
    AND NOT EXISTS(SELECT 1 FROM integration.hmi_presence newer WHERE newer.installation_id=p.installation_id
      AND (newer.connected_at,newer.connection_id)>(p.connected_at,p.connection_id))
  ORDER BY p.last_seen_at DESC,p.installation_id LIMIT 16
 ) c),'[]'::jsonb)
 FROM selected s ORDER BY s.public_id
$$;

CREATE OR REPLACE FUNCTION iam.can_access_campaign(
    p_campaign_id bigint,
    p_require_edit boolean DEFAULT false
)
RETURNS boolean
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = pg_catalog, iam
AS $$
    SELECT CASE
        WHEN iam.current_user_role() IN ('FACTORY_REVIEWER','FACTORY_VIEWER') THEN false
        WHEN p_campaign_id IS NULL THEN false
        WHEN iam.is_system_admin() THEN true
        WHEN p_require_edit AND iam.current_user_role() <> 'TEST_EXECUTOR' THEN false
        ELSE EXISTS (
            SELECT 1
            FROM iam.user_campaign_access uca
            WHERE uca.user_id = iam.current_user_id()
              AND uca.campaign_id = p_campaign_id
              AND (NOT p_require_edit OR uca.access_level = 'EDIT')
        )
    END
$$;

-- Apply business scope before paginating the research station monitor.
CREATE OR REPLACE FUNCTION integration.list_hmi_presence(p_after uuid, p_limit integer)
RETURNS TABLE (
    connection_id uuid, installation_id uuid, station_name text, bench_id text,
    operator_name text, operator_display_name text, online boolean,
    connected_at timestamptz, last_seen_at timestamptz, snapshot_at timestamptz,
    runs jsonb, plc jsonb
) LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = pg_catalog, integration, iam
AS $$
    WITH latest AS (
        SELECT DISTINCT ON (p.installation_id) p.*
        FROM integration.hmi_presence p
        WHERE p_after IS NULL OR p.installation_id > p_after
        ORDER BY p.installation_id, p.connected_at DESC, p.connection_id DESC
    )
    SELECT p.connection_id, p.installation_id, p.station_name, p.bench_id,
           u.username, u.display_name,
           p.disconnected_at IS NULL
               AND p.last_seen_at > statement_timestamp() - interval '45 seconds'
               AND s.revoked_at IS NULL AND s.expires_at > statement_timestamp()
               AND u.enabled AND NOT u.must_change_password AS online,
           p.connected_at, p.last_seen_at, p.snapshot_at, visible.runs, p.plc
    FROM latest p
    JOIN iam.app_user u ON u.id = p.user_id
    JOIN iam.auth_session s ON s.id = p.auth_session_id
    CROSS JOIN LATERAL (SELECT EXISTS (
        SELECT FROM integration.factory_station_scope f JOIN test.station st ON st.id=f.station_id
        WHERE f.enabled AND upper(btrim(st.station_code))=upper(btrim(p.bench_id))
    ) AS factory_bench) scope
    CROSS JOIN LATERAL (
        SELECT coalesce(jsonb_agg(r ORDER BY n),'[]'::jsonb) AS runs
        FROM jsonb_array_elements(p.runs) WITH ORDINALITY AS reported(r,n)
        WHERE r->>'data_domain'='RESEARCH' OR
              (coalesce(r->>'data_domain','UNCLASSIFIED')='UNCLASSIFIED' AND NOT scope.factory_bench)
    ) visible
    WHERE (jsonb_array_length(visible.runs)>0 OR (NOT scope.factory_bench AND jsonb_array_length(p.runs)=0))
      AND iam.current_principal_kind() = 'HUMAN'
      AND (p.user_id = iam.current_user_id() OR iam.is_system_admin())
    ORDER BY p.installation_id
    LIMIT greatest(1, least(p_limit, 201));
$$;

-- Older factory archives can still reference the predecessor approval tables.
CREATE FUNCTION integration.is_factory_submission_record(p_id bigint) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog,integration AS $$
 SELECT EXISTS (SELECT FROM integration.execution_archive a WHERE a.submission_id=p_id
   AND (integration.archive_domain_internal(a.id)).data_domain='FACTORY')
$$;
REVOKE ALL ON FUNCTION integration.is_factory_submission_record(bigint) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION integration.is_factory_submission_record(bigint) TO __RP1_APP_USER__;
CREATE POLICY workspace_submission_read ON integration.data_submission AS RESTRICTIVE FOR SELECT USING
 (iam.is_system_admin() OR NOT integration.is_factory_submission_record(id));
