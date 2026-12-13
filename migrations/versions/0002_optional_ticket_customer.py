from alembic import op
from sqlalchemy import String

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("tickets") as batch:
        batch.alter_column("customer_id", existing_type=String(80), nullable=True)


def downgrade():
    with op.batch_alter_table("tickets") as batch:
        batch.alter_column("customer_id", existing_type=String(80), nullable=False)
