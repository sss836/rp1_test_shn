-- Password plan A (T9): login lockout and login-time password policy flag.
-- Additive only: two new SECURITY DEFINER functions. The original
-- iam.auth_record_login_failure(text,text,inet) stays unchanged, so an API built
-- before this migration keeps working against an upgraded database.

-- Five consecutive failures lock a human account for 15 minutes.
-- Differences from iam.auth_record_login_failure:
--   * after an earlier lock has expired, counting restarts at 1 instead of
--     re-locking the account on the first new failure;
--   * attempts during an active lock are audited but neither counted nor extend
--     the lock (unchanged behaviour), and the resulting state is returned.
-- The credential row is locked FOR UPDATE, so concurrent failures are counted
-- one by one. State is stored in iam.user_credential and survives API restarts.
CREATE FUNCTION iam.auth_record_login_failure_v2(
    p_username text,
    p_request_id text,
    p_source_ip inet
)
RETURNS TABLE (attempts integer, lock_expires_at timestamptz, lock_started boolean)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, iam, audit
AS $$
DECLARE
    c_max_attempts CONSTANT integer := 5;
    c_lock_interval CONSTANT interval := interval '15 minutes';
    v_user iam.app_user%ROWTYPE;
    v_credential iam.user_credential%ROWTYPE;
    v_now timestamptz;
    v_attempts integer;
    v_locked_until timestamptz;
    v_counted boolean := false;
    v_lock_started boolean := false;
BEGIN
    SELECT * INTO v_user
    FROM iam.app_user u
    WHERE u.username = lower(btrim(p_username))
    LIMIT 1;

    IF v_user.id IS NOT NULL AND v_user.principal_kind = 'HUMAN' AND v_user.enabled THEN
        SELECT * INTO v_credential
        FROM iam.user_credential c
        WHERE c.user_id = v_user.id
        FOR UPDATE;
        v_now := clock_timestamp();

        IF v_credential.user_id IS NOT NULL THEN
            IF v_credential.locked_until IS NOT NULL AND v_credential.locked_until > v_now THEN
                v_attempts := v_credential.failed_attempts;
                v_locked_until := v_credential.locked_until;
            ELSE
                v_attempts := CASE
                    WHEN v_credential.locked_until IS NULL THEN v_credential.failed_attempts + 1
                    ELSE 1
                END;
                v_lock_started := v_attempts >= c_max_attempts;
                v_locked_until := CASE WHEN v_lock_started THEN v_now + c_lock_interval END;
                v_counted := true;
                UPDATE iam.user_credential c
                SET failed_attempts = v_attempts,
                    locked_until = v_locked_until,
                    updated_at = v_now
                WHERE c.user_id = v_user.id;
            END IF;
        END IF;
    END IF;

    INSERT INTO audit.security_event(
        event_type, actor_user_id, username, outcome,
        request_id, source_ip, metadata
    ) VALUES (
        'LOGIN_FAILURE',
        v_user.id,
        lower(btrim(coalesce(p_username, ''))),
        'FAILURE',
        coalesce(p_request_id, ''),
        p_source_ip,
        jsonb_build_object(
            'failed_attempts', coalesce(v_attempts, 0),
            'locked_until', v_locked_until,
            'counted', v_counted,
            'lock_started', v_lock_started
        )
    );

    RETURN QUERY SELECT coalesce(v_attempts, 0), v_locked_until, v_lock_started;
END;
$$;

-- Called by the API in the same transaction as a successful login when an
-- existing account's password no longer satisfies the password policy.
-- The application then allows only /auth/me, /auth/change-password and
-- /auth/logout until the password is changed.
CREATE FUNCTION iam.auth_require_password_change(
    p_user_public_id uuid,
    p_request_id text,
    p_source_ip inet
)
RETURNS boolean
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, iam, audit
AS $$
DECLARE
    v_user iam.app_user%ROWTYPE;
BEGIN
    SELECT * INTO v_user
    FROM iam.app_user u
    WHERE u.public_id = p_user_public_id
      AND u.enabled
      AND u.principal_kind = 'HUMAN'
    FOR UPDATE;

    IF v_user.id IS NULL THEN
        RAISE EXCEPTION 'invalid login principal' USING ERRCODE = '28000';
    END IF;
    IF v_user.must_change_password THEN
        RETURN false;
    END IF;

    UPDATE iam.app_user u
    SET must_change_password = true,
        updated_at = clock_timestamp()
    WHERE u.id = v_user.id;

    INSERT INTO audit.security_event(
        event_type, actor_user_id, username, outcome,
        request_id, source_ip, metadata
    ) VALUES (
        'PASSWORD_CHANGE_REQUIRED', v_user.id, v_user.username, 'SUCCESS',
        coalesce(p_request_id, ''), p_source_ip,
        jsonb_build_object('reason', 'PASSWORD_POLICY', 'policy',
            CASE WHEN v_user.role = 'SYSTEM_ADMIN' THEN 'MIN_12_NOT_ALL_DIGITS' ELSE 'MIN_8_NOT_ALL_DIGITS' END)
    );
    RETURN true;
END;
$$;

REVOKE ALL ON FUNCTION iam.auth_record_login_failure_v2(text,text,inet) FROM PUBLIC;
REVOKE ALL ON FUNCTION iam.auth_require_password_change(uuid,text,inet) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION iam.auth_record_login_failure_v2(text,text,inet) TO __RP1_APP_USER__;
GRANT EXECUTE ON FUNCTION iam.auth_require_password_change(uuid,text,inet) TO __RP1_APP_USER__;
