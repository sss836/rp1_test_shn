CREATE TABLE iam.factory_account_request (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    username text NOT NULL CHECK (username ~ '^[a-z0-9][a-z0-9._-]{0,127}$'),
    display_name text NOT NULL CHECK (length(btrim(display_name)) BETWEEN 1 AND 255),
    role text NOT NULL CHECK (role IN ('FACTORY_REVIEWER','FACTORY_VIEWER')),
    reason text NOT NULL CHECK (length(btrim(reason)) BETWEEN 1 AND 300),
    requested_by bigint NOT NULL DEFAULT iam.current_user_id() REFERENCES iam.app_user(id),
    created_at timestamptz NOT NULL DEFAULT now(),
    status text NOT NULL DEFAULT 'PENDING' CHECK (status IN ('PENDING','APPROVED','REJECTED')),
    decided_by bigint REFERENCES iam.app_user(id),
    decided_at timestamptz,
    decision_reason text,
    CHECK ((status='PENDING') = (decided_by IS NULL AND decided_at IS NULL))
);
CREATE UNIQUE INDEX factory_account_request_pending ON iam.factory_account_request(username) WHERE status='PENDING';
ALTER TABLE iam.factory_account_request ENABLE ROW LEVEL SECURITY;
CREATE POLICY list_factory_requests ON iam.factory_account_request FOR SELECT USING (
    iam.is_system_admin() OR (iam.current_user_role()='FACTORY_REVIEWER' AND requested_by=iam.current_user_id()));
CREATE POLICY request_factory_account ON iam.factory_account_request FOR INSERT WITH CHECK (
    iam.current_principal_kind()='HUMAN' AND iam.current_user_role() IN ('SYSTEM_ADMIN','FACTORY_REVIEWER')
    AND requested_by=iam.current_user_id() AND status='PENDING');
CREATE POLICY decide_factory_request ON iam.factory_account_request FOR UPDATE
    USING (iam.is_system_admin() AND status='PENDING') WITH CHECK (iam.is_system_admin() AND decided_by=iam.current_user_id());
GRANT SELECT, INSERT(username,display_name,role,reason), UPDATE(status,decided_by,decided_at,decision_reason)
    ON iam.factory_account_request TO __RP1_APP_USER__;
