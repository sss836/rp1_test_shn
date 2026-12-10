-- Feishu user_id binding for platform accounts (decision on approver identity; T15 item 7).
-- The platform is the only source: system administrators maintain the binding, every change is
-- audited, and the manufacturing worker reads it through an HMAC-authenticated internal API.
ALTER TABLE iam.app_user ADD COLUMN feishu_user_id text
    CHECK (feishu_user_id IS NULL OR (feishu_user_id ~ '^[A-Za-z0-9_-]{1,64}$'
                                      AND feishu_user_id !~ '^(ou|on)_'));
CREATE UNIQUE INDEX app_user_feishu_user_id ON iam.app_user(feishu_user_id)
    WHERE feishu_user_id IS NOT NULL;

-- Bind (or with NULL unbind) one human account. Returns false when the account does not exist
-- or the binding already has this value; raises 23505 when another account holds the user_id.
CREATE FUNCTION iam.admin_set_feishu_user_id(
    p_user_public_id uuid,
    p_feishu_user_id text,
    p_reason text,
    p_request_id text,
    p_source_ip inet
)
RETURNS boolean
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, iam, audit
AS $$
DECLARE
    v_target iam.app_user%ROWTYPE;
    v_value text := NULLIF(btrim(coalesce(p_feishu_user_id, '')), '');
BEGIN
    IF NOT iam.is_system_admin() OR btrim(coalesce(p_reason, '')) = '' THEN
        RAISE EXCEPTION 'administrator role and reason required' USING ERRCODE = '42501';
    END IF;
    SELECT * INTO v_target FROM iam.app_user WHERE public_id = p_user_public_id FOR UPDATE;
    IF v_target.id IS NULL OR v_target.principal_kind <> 'HUMAN' THEN
        RETURN false;
    END IF;
    IF v_target.feishu_user_id IS NOT DISTINCT FROM v_value THEN
        RETURN false;
    END IF;
    UPDATE iam.app_user SET feishu_user_id = v_value, updated_at = clock_timestamp()
    WHERE id = v_target.id;
    INSERT INTO audit.security_event(
        event_type, actor_user_id, username, outcome, request_id, source_ip, metadata
    ) VALUES (
        'FEISHU_BINDING_CHANGE', iam.current_user_id(), v_target.username, 'SUCCESS',
        coalesce(p_request_id, ''), p_source_ip,
        jsonb_build_object('user_public_id', p_user_public_id, 'reason', btrim(p_reason),
                           'previous', v_target.feishu_user_id, 'current', v_value)
    );
    RETURN true;
END;
$$;

CREATE FUNCTION iam.admin_list_feishu_bindings()
RETURNS TABLE (public_id uuid, feishu_user_id text)
LANGUAGE plpgsql
STABLE
SECURITY DEFINER
SET search_path = pg_catalog, iam
AS $$
BEGIN
    IF NOT iam.is_system_admin() THEN
        RAISE EXCEPTION 'administrator role required' USING ERRCODE = '42501';
    END IF;
    RETURN QUERY SELECT u.public_id, u.feishu_user_id FROM iam.app_user u
        WHERE u.feishu_user_id IS NOT NULL;
END;
$$;

-- Read by the HMAC-authenticated internal API only; returns the current account state so the
-- caller can decide at the moment of use.
CREATE FUNCTION iam.internal_lookup_feishu_users(p_feishu_user_ids text[])
RETURNS TABLE (
    feishu_user_id text,
    public_id uuid,
    username text,
    display_name text,
    role text,
    principal_kind text,
    enabled boolean,
    must_change_password boolean
)
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = pg_catalog, iam
AS $$
    SELECT u.feishu_user_id, u.public_id, u.username, u.display_name, u.role, u.principal_kind,
           u.enabled, u.must_change_password
    FROM iam.app_user u
    WHERE u.feishu_user_id = ANY(p_feishu_user_ids)
$$;

REVOKE ALL ON FUNCTION iam.admin_set_feishu_user_id(uuid,text,text,text,inet) FROM PUBLIC;
REVOKE ALL ON FUNCTION iam.admin_list_feishu_bindings() FROM PUBLIC;
REVOKE ALL ON FUNCTION iam.internal_lookup_feishu_users(text[]) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION iam.admin_set_feishu_user_id(uuid,text,text,text,inet) TO __RP1_APP_USER__;
GRANT EXECUTE ON FUNCTION iam.admin_list_feishu_bindings() TO __RP1_APP_USER__;
GRANT EXECUTE ON FUNCTION iam.internal_lookup_feishu_users(text[]) TO __RP1_APP_USER__;
