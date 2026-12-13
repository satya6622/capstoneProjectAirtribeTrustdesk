from alembic import op
from sqlalchemy import Column, Integer, JSON, String, inspect
from sqlalchemy.dialects.postgresql import JSONB

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade():
    # 0001 calls the current Base.metadata.create_all, so a fresh install can already have these columns.
    existing = {column["name"] for column in inspect(op.get_bind()).get_columns("documents")}
    for column in (
        Column("checksum", String(64)),
        Column("ingestion_metadata", JSON().with_variant(JSONB(), "postgresql")),
        Column("ingestion_version", Integer(), nullable=False, server_default="0"),
    ):
        if column.name not in existing:
            op.add_column("documents", column)


def downgrade():
    for name in ("ingestion_version", "ingestion_metadata", "checksum"):
        op.drop_column("documents", name)
