-- T4: a factory client's browser session remembers the workstation it logged in from, so the
-- manufacturing service can trust the session instead of the request body.
ALTER TABLE iam.auth_session ADD COLUMN workstation text
    CHECK (workstation IS NULL OR (length(workstation) BETWEEN 1 AND 100 AND workstation !~ '[[:cntrl:]]'));

-- Extension overload; the four-argument function stays for every existing caller.
CREATE FUNCTION iam.auth_create_browser_session(
    p_user_public_id uuid,
    p_token_hash text,
    p_csrf_token_hash text,
    p_expires_at timestamptz,
    p_workstation text
)
RETURNS TABLE (session_public_id uuid, expires_at timestamptz)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, iam
AS $$
DECLARE
    v_session uuid;
    v_expires timestamptz;
BEGIN
    SELECT created.session_public_id, created.expires_at INTO v_session, v_expires
    FROM iam.auth_create_browser_session(p_user_public_id, p_token_hash, p_csrf_token_hash, p_expires_at) created;
    UPDATE iam.auth_session SET workstation = NULLIF(btrim(p_workstation), '')
    WHERE public_id = v_session;
    RETURN QUERY SELECT v_session, v_expires;
END;
$$;

CREATE FUNCTION iam.auth_browser_session_workstation(p_session_public_id uuid)
RETURNS text
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = pg_catalog, iam
AS $$
    SELECT s.workstation FROM iam.auth_session s
    WHERE s.public_id = p_session_public_id AND s.session_type = 'BROWSER'
      AND s.revoked_at IS NULL AND s.expires_at > clock_timestamp()
$$;

REVOKE ALL ON FUNCTION iam.auth_create_browser_session(uuid,text,text,timestamptz,text) FROM PUBLIC;
REVOKE ALL ON FUNCTION iam.auth_browser_session_workstation(uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION iam.auth_create_browser_session(uuid,text,text,timestamptz,text) TO __RP1_APP_USER__;
GRANT EXECUTE ON FUNCTION iam.auth_browser_session_workstation(uuid) TO __RP1_APP_USER__;
