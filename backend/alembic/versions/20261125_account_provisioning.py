"""Store safe retry state for account creation without storing passwords."""
from alembic import op
import sqlalchemy as sa

revision = "account_provisioning"
down_revision = "durable_token_revocations"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table("account_provisioning",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("username", sa.String(64), nullable=False, unique=True),
        sa.Column("email", sa.String(254), nullable=False, unique=True),
        sa.Column("actor_id", sa.String(), nullable=False),
        sa.Column("profile_digest", sa.String(64), nullable=False),
        sa.Column("user_id", sa.String(), nullable=True))


def downgrade():
    op.drop_table("account_provisioning")
