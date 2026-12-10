"""Add per-robot research fault observations without changing formal statistics."""
import os
import re
from pathlib import Path

from alembic import op

revision = "20261210_0074"
down_revision = "20261210_0073"
branch_labels = None
depends_on = None


def upgrade():
    sql = (Path(__file__).resolve().parents[2] / "sql/074_rd_robot_fault_report.sql").read_text()
    for variable, default in [("RP1_APP_USER", "rp1_app"), ("RP1_READONLY_USER", "rp1_readonly")]:
        role = os.environ.get(variable, default)
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_$]*", role):
            raise ValueError("Invalid role identifier")
        sql = sql.replace(f"__{variable}__", '"' + role + '"')
    op.get_bind().exec_driver_sql(sql)


def downgrade():
    # Never silently discard a field incident during a rollback.
    op.execute("""DO $$ BEGIN IF EXISTS (SELECT 1 FROM test.robot_fault_report)
        THEN RAISE EXCEPTION 'Cannot drop nonempty robot fault report ledger'; END IF; END $$""")
    op.execute("DROP TABLE test.robot_fault_report")
