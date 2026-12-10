-- Observations are append-only. This table is deliberately outside MTBF adjudication.
CREATE TABLE test.robot_fault_report (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    public_id uuid NOT NULL DEFAULT public.uuid_v7() UNIQUE,
    asset_id bigint NOT NULL REFERENCES test.asset(id),
    execution_id bigint REFERENCES test.test_execution(id),
    reported_by bigint NOT NULL DEFAULT iam.current_user_id() REFERENCES iam.app_user(id),
    reporter_name text NOT NULL,
    request_key uuid NOT NULL,
    occurred_at timestamptz NOT NULL,
    reported_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    kind text NOT NULL CHECK(kind IN ('FALL','UNSTABLE','PROTECTION','OTHER')),
    station text NOT NULL CHECK(length(btrim(station)) BETWEEN 1 AND 100),
    action text NOT NULL CHECK(length(btrim(action)) BETWEEN 1 AND 100),
    description text NOT NULL CHECK(length(btrim(description)) BETWEEN 1 AND 1000),
    test_stopped text NOT NULL CHECK(test_stopped IN ('YES','NO','UNKNOWN')),
    evidence_note text NOT NULL DEFAULT '' CHECK(length(evidence_note)<=500),
    UNIQUE (reported_by,request_key)
);
CREATE INDEX robot_fault_report_asset_idx ON test.robot_fault_report(asset_id,id DESC);
ALTER TABLE test.robot_fault_report ENABLE ROW LEVEL SECURITY;
CREATE POLICY robot_fault_read ON test.robot_fault_report FOR SELECT USING (
    iam.current_user_role() IN ('SYSTEM_ADMIN','TEST_EXECUTOR','VIEWER') AND iam.can_access_asset(asset_id,false)
    AND (execution_id IS NULL OR EXISTS (SELECT 1 FROM test.research_execution e
        WHERE e.id=robot_fault_report.execution_id AND e.asset_id=robot_fault_report.asset_id
        AND iam.can_access_campaign(e.campaign_id,false)))
);
CREATE POLICY robot_fault_insert ON test.robot_fault_report FOR INSERT WITH CHECK (
    iam.current_user_role() IN ('SYSTEM_ADMIN','TEST_EXECUTOR') AND reported_by=iam.current_user_id()
    AND iam.can_access_asset(asset_id,true)
    AND EXISTS (SELECT 1 FROM test.asset a WHERE a.id=robot_fault_report.asset_id
        AND a.asset_kind='WHOLE_MACHINE' AND a.creation_scenario='RND_TEST'
        AND nullif(btrim(a.serial_number),'') IS NOT NULL AND NOT a.voided)
    AND (execution_id IS NULL OR EXISTS (SELECT 1 FROM test.research_execution e
        WHERE e.id=robot_fault_report.execution_id AND e.asset_id=robot_fault_report.asset_id
        AND iam.can_access_campaign(e.campaign_id,true)))
);
REVOKE ALL ON test.robot_fault_report FROM PUBLIC,__RP1_APP_USER__,__RP1_READONLY_USER__;
GRANT SELECT, INSERT ON test.robot_fault_report TO __RP1_APP_USER__;
GRANT USAGE ON SEQUENCE test.robot_fault_report_id_seq TO __RP1_APP_USER__;
