"""Bound active work and associate triage evidence with its ticket."""
from alembic import op
import sqlalchemy as sa

revision = "0005"
down_revision = "0004"
branch_labels = depends_on = None

fields = {
    "tickets": {"owner": sa.String(80), "triage_run_id": sa.String(36)},
    "runs": {"request_key": sa.String(64), "active_key": sa.String(120), "lease": sa.String(36),
             **{key: sa.DateTime(timezone=True) for key in ("submitted_at", "started_at", "finished_at")}},
}


def upgrade():
    # Revision 0001 creates today's metadata on fresh installations.
    for table, columns in fields.items():
        existing = {col["name"] for col in sa.inspect(op.get_bind()).get_columns(table)}
        for name, dtype in columns.items():
            if name not in existing:
                op.add_column(table, sa.Column(name, dtype, nullable=True))
                if name in ("request_key", "active_key"):
                    op.create_index("uq_runs_" + name, table, [name], unique=True)
    op.create_index("ix_runs_recovery", "runs", ["status", "next_dispatch_at"])


def downgrade():
    op.drop_index("ix_runs_recovery", table_name="runs")
    for table, columns in fields.items():
        with op.batch_alter_table(table) as batch:
            for index in sa.inspect(op.get_bind()).get_indexes(table):
                if index["name"] in ("uq_runs_request_key", "uq_runs_active_key"):
                    batch.drop_index(index["name"])
            for name in columns:
                batch.drop_column(name)
