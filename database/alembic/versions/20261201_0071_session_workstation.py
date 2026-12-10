"""Bind factory browser sessions to the workstation they logged in from."""
import os
import re
from pathlib import Path

from alembic import op

revision = "20261201_0071"
down_revision = "20261201_0070"
branch_labels = None
depends_on = None


def upgrade():
    role = os.environ.get("RP1_APP_USER", "rp1_app")
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_$]*", role):
        raise RuntimeError("Invalid application role")
    source = Path(__file__).resolve().parents[2] / "sql/071_session_workstation.sql"
    op.get_bind().exec_driver_sql(source.read_text().replace("__RP1_APP_USER__", role).replace("%", "%%"))


def downgrade():
    # Removes only what 0071 added; sessions keep working through the four-argument function.
    op.execute("DROP FUNCTION iam.auth_browser_session_workstation(uuid)")
    op.execute("DROP FUNCTION iam.auth_create_browser_session(uuid,text,text,timestamptz,text)")
    op.execute("ALTER TABLE iam.auth_session DROP COLUMN workstation")
