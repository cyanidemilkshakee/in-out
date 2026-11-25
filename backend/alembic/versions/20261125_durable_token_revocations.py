"""Keep token revocations through cache and API restarts."""
from alembic import op
import sqlalchemy as sa

revision = "durable_token_revocations"
down_revision = "d0e1f2a3b4c5"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table("token_revocations",
        sa.Column("key", sa.String(80), primary_key=True),
        sa.Column("issued_before", sa.Float(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False))
    op.create_index("idx_token_revocations_expiry", "token_revocations", ["expires_at"])
    # Refresh pre-migration access tokens. Redis may still contain a revocation
    # that cannot be moved transactionally into this database.
    op.execute("INSERT INTO token_revocations VALUES "
               "('migration', extract(epoch FROM clock_timestamp()), clock_timestamp() + interval '1 day')")


def downgrade():
    op.drop_table("token_revocations")
