"""Include visible registered samples in the whole-machine research read model."""
import os
import re
from pathlib import Path

from alembic import op


revision = "20261110_0066"
down_revision = "20261110_0065"
branch_labels = None
depends_on = None


def upgrade():
    role = os.environ.get("RP1_APP_USER", "rp1_app")
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_$]*", role):
        raise RuntimeError("Invalid application role")
    source = Path(__file__).resolve().parents[2] / "sql/066_whole_machine_registered_cards.sql"
    op.get_bind().exec_driver_sql(source.read_text().replace("__RP1_APP_USER__", role))


def downgrade():
    op.execute("DROP FUNCTION integration.list_whole_machine_overview(integer)")
