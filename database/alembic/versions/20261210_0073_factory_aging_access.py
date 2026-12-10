"""Allow factory operators to use only the factory aging capture and archive paths."""
import os
import re
from pathlib import Path

from alembic import op
from sqlalchemy import text

revision = "20261210_0073"
down_revision = "20261202_0072"
branch_labels = None
depends_on = None

FACTORY_ROLE = "iam.current_user_role()='FACTORY_VIEWER'"
OWNED_RECORD = "integration.factory_aging_archive_owned(a.id,iam.current_user_id())"
OWNED_REFERENCE = """EXISTS (
        SELECT FROM integration.execution_archive target
        WHERE target.public_id=p_id
          AND integration.factory_aging_archive_owned(target.id,iam.current_user_id())
    )"""
PUBLISHING_GATE = "NOT iam.can_write_business()"


def archive_gate(predicate):
    return ("NOT (iam.can_write_business() OR "
            f"({FACTORY_ROLE} AND {predicate}))")


# Change only the authorization and normalized station comparisons in the existing
# functions. Keep their validators, row locks, receipts and business checks intact.
REPLACEMENTS = (
    (
        "integration.record_hmi_presence(uuid,uuid,uuid,text,text,bigint,double precision,jsonb,jsonb)",
        "u.role IN ('SYSTEM_ADMIN', 'TEST_EXECUTOR')",
        "(u.role IN ('SYSTEM_ADMIN', 'TEST_EXECUTOR') OR"
        " (u.role='FACTORY_VIEWER' AND integration.factory_aging_presence_allowed(p_bench_id,p_runs)))",
    ),
    (
        "integration.can_read_archive(bigint)",
        "iam.current_user_role()='FACTORY_VIEWER' AND\n     coalesce",
        "iam.current_user_role()='FACTORY_VIEWER' AND\n     "
        "(integration.factory_aging_archive_owned(p_id,iam.current_user_id()) OR coalesce",
    ),
    (
        "integration.can_read_archive(bigint)",
        "a.classification_revision IS NOT NULL))='APPROVED')",
        "a.classification_revision IS NOT NULL))='APPROVED'))",
    ),
    (
        "integration.archive_create(jsonb,text)", PUBLISHING_GATE,
        archive_gate("""p->>'data_domain' IS NOT DISTINCT FROM 'FACTORY'
            AND p->>'origin' IS NOT DISTINCT FROM 'HMI'
            AND integration.factory_aging_station_allowed(p->>'bench_id')
            AND integration.trusted_bench(p->>'bench_id') IS NOT DISTINCT FROM integration.trusted_bench(p->>'station_label')
            AND COALESCE(p->'classification','null'::jsonb)='null'::jsonb"""),
    ),
    (
        "integration.archive_create_pre_partition(jsonb,text)", PUBLISHING_GATE,
        archive_gate("""p->>'origin' IS NOT DISTINCT FROM 'HMI'
            AND integration.factory_aging_station_allowed(p->>'station_label')
            AND COALESCE(p->'classification','null'::jsonb)='null'::jsonb"""),
    ),
    ("integration.archive_lock(uuid)", PUBLISHING_GATE, archive_gate(OWNED_RECORD)),
    ("integration.archive_upload(uuid,bigint,text)", PUBLISHING_GATE, archive_gate(OWNED_RECORD)),
    (
        "integration.archive_edit(uuid,text,jsonb,text)", PUBLISHING_GATE,
        archive_gate(f"p_operation IS NOT DISTINCT FROM 'verification' AND {OWNED_REFERENCE}"),
    ),
    (
        "integration.archive_edit_pre_partition(uuid,text,jsonb,text)", PUBLISHING_GATE,
        archive_gate(f"p_operation IS NOT DISTINCT FROM 'verification' AND {OWNED_REFERENCE}"),
    ),
    (
        "integration.archive_edit(uuid,text,jsonb,text)",
        "d.bench_id IS DISTINCT FROM b",
        "integration.trusted_bench(d.bench_id) IS DISTINCT FROM integration.trusted_bench(b)",
    ),
    (
        "integration.factory_summary_pre_wp1(bigint)",
        "b IS DISTINCT FROM d.bench_id",
        "integration.trusted_bench(b) IS DISTINCT FROM integration.trusted_bench(d.bench_id)",
    ),
    (
        "integration.factory_submit(uuid,jsonb,text)", PUBLISHING_GATE,
        archive_gate(OWNED_REFERENCE),
    ),
    (
        "integration.factory_submit(uuid,jsonb,text)",
        "summary:=integration.factory_summary(a.id);",
        """IF iam.current_user_role()='FACTORY_VIEWER' AND a.classification_revision IS NULL THEN
        IF NOT integration.run_segments_complete(a.id) THEN
            RAISE EXCEPTION '整次执行仍有缺失分段' USING ERRCODE='22023';
        END IF;
        summary:=integration.factory_summary_pre_wp1(a.id) || jsonb_build_object('factory_aging_unclassified',true);
    ELSE
        summary:=integration.factory_summary(a.id);
    END IF;""",
    ),
    (
        "integration.factory_review_archive(uuid,jsonb,text)",
        "u.role IN ('SYSTEM_ADMIN','TEST_EXECUTOR')",
        "(u.role IN ('SYSTEM_ADMIN','TEST_EXECUTOR') OR "
        "(u.role='FACTORY_VIEWER' AND integration.factory_aging_archive_owned(a.id,u.id)))",
    ),
    (
        "integration.factory_review_archive(uuid,jsonb,text)",
        "SELECT * INTO STRICT snap FROM integration.factory_submission_revision WHERE submission_id=s.id AND revision=s.revision;",
        """SELECT * INTO STRICT snap FROM integration.factory_submission_revision WHERE submission_id=s.id AND revision=s.revision;
        IF snap.payload->'factory_aging_unclassified'='true'::jsonb THEN
            RAISE EXCEPTION '工厂老化归档须先补齐正式用例与执行上下文' USING ERRCODE='22023';
        END IF;""",
    ),
)


def replace_bodies(reverse=False):
    replacement_groups = {}
    for signature, old, new in (reversed(REPLACEMENTS) if reverse else REPLACEMENTS):
        replacement_groups.setdefault(signature, []).append((new, old) if reverse else (old, new))
    conn = op.get_bind()
    for signature, replacements in replacement_groups.items():
        definition = conn.execute(
            text("SELECT pg_get_functiondef(CAST(:signature AS regprocedure))"),
            {"signature": signature},
        ).scalar_one()
        for old, new in replacements:
            if definition.count(old) != 1:
                raise RuntimeError(f"Unexpected definition for {signature}")
            definition = definition.replace(old, new, 1)
        conn.exec_driver_sql(definition.replace("%", "%%"))


def upgrade():
    role = os.environ.get("RP1_APP_USER", "rp1_app")
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_$]*", role):
        raise RuntimeError("Invalid application role")
    source = Path(__file__).resolve().parents[2] / "sql/073_factory_aging_access.sql"
    conn = op.get_bind()
    conn.exec_driver_sql(source.read_text().replace("__RP1_APP_USER__", role))
    replace_bodies()


def downgrade():
    replace_bodies(reverse=True)
    op.execute("DROP FUNCTION integration.factory_aging_samples(uuid)")
    op.execute("DROP FUNCTION integration.factory_aging_stations(uuid)")
    op.execute("DROP FUNCTION integration.factory_aging_current_bench(uuid)")
    op.execute("DROP FUNCTION integration.factory_aging_presence_allowed(text,jsonb)")
    op.execute("DROP FUNCTION integration.factory_aging_archive_owned(bigint,bigint)")
    op.execute("DROP FUNCTION integration.factory_aging_station_allowed(text)")
