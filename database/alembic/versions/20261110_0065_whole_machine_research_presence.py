"""Bounded display presence and approved research case history for whole machines."""
import os
import re
from pathlib import Path

from alembic import op


revision = "20261110_0065"
down_revision = "20261109_0063"
branch_labels = None
depends_on = None


def upgrade():
    role = os.environ.get("RP1_APP_USER", "rp1_app")
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_$]*", role):
        raise RuntimeError("Invalid application role")
    source = Path(__file__).resolve().parents[2] / "sql/065_whole_machine_research_presence.sql"
    op.get_bind().exec_driver_sql(source.read_text().replace("__RP1_APP_USER__", role).replace("%", "%%"))


def downgrade():
    op.execute("DROP FUNCTION integration.list_whole_machine_robots(integer)")
    op.execute("DROP FUNCTION integration.record_whole_machine_presence(uuid,uuid,text,jsonb)")
    op.execute("DROP TABLE integration.whole_machine_presence")
    op.execute("DROP INDEX test.ix_execution_approved_asset_history")
