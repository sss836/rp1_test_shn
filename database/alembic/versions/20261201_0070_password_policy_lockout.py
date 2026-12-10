"""Password plan A: login lockout restart after expiry and login-time policy flag."""
import os
import re
from pathlib import Path

from alembic import op

revision = "20261201_0070"
down_revision = "20261201_0069"
branch_labels = None
depends_on = None


def upgrade():
    role = os.environ.get("RP1_APP_USER", "rp1_app")
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_$]*", role):
        raise RuntimeError("Invalid application role")
    source = Path(__file__).resolve().parents[2] / "sql/070_password_policy_lockout.sql"
    op.get_bind().exec_driver_sql(source.read_text().replace("__RP1_APP_USER__", role).replace("%", "%%"))


def downgrade():
    # Removes only the two functions added here. Counters, locks, must_change_password
    # flags and audit events written while they were in use are kept.
    # Downgrade only together with an API that calls iam.auth_record_login_failure again.
    op.execute("DROP FUNCTION IF EXISTS iam.auth_require_password_change(uuid,text,inet)")
    op.execute("DROP FUNCTION IF EXISTS iam.auth_record_login_failure_v2(text,text,inet)")
