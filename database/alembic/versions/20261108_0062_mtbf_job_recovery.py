"""MTBF job lease recovery and coalesced input generations."""
from pathlib import Path
from alembic import op

revision = "20261108_0062"
down_revision = "20261108_0061"
branch_labels = None
depends_on = None


def upgrade():
    source = Path(__file__).resolve().parents[2] / "sql/062_mtbf_job_recovery.sql"
    op.get_bind().exec_driver_sql(source.read_text().replace("%", "%%"))


def downgrade():
    raise RuntimeError("Forward-only: preserve queued input generations; restore application with compatible worker")
