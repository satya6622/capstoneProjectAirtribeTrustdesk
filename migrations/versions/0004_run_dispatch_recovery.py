from alembic import op
from sqlalchemy import Column, DateTime, inspect

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade():
    columns = {column["name"] for column in inspect(op.get_bind()).get_columns("runs")}
    if "next_dispatch_at" not in columns:
        op.add_column("runs", Column("next_dispatch_at", DateTime(timezone=True), nullable=True))


def downgrade():
    op.drop_column("runs", "next_dispatch_at")
