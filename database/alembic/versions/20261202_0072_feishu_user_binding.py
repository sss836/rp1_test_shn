"""Feishu user_id binding on platform accounts, maintained by system administrators."""
import os
import re
from pathlib import Path

from alembic import op

revision = "20261202_0072"
down_revision = "20261201_0071"
branch_labels = None
depends_on = None


def upgrade():
    role = os.environ.get("RP1_APP_USER", "rp1_app")
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_$]*", role):
        raise RuntimeError("Invalid application role")
    source = Path(__file__).resolve().parents[2] / "sql/072_feishu_user_binding.sql"
    op.get_bind().exec_driver_sql(source.read_text().replace("__RP1_APP_USER__", role).replace("%", "%%"))


def downgrade():
    # Removes only what 0072 added; audit events of earlier binding changes stay.
    op.execute("DROP FUNCTION iam.internal_lookup_feishu_users(text[])")
    op.execute("DROP FUNCTION iam.admin_list_feishu_bindings()")
    op.execute("DROP FUNCTION iam.admin_set_feishu_user_id(uuid,text,text,text,inet)")
    op.execute("DROP INDEX iam.app_user_feishu_user_id")
    op.execute("ALTER TABLE iam.app_user DROP COLUMN feishu_user_id")
