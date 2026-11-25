"""Index the earlier pending command lookup used by workflow delivery."""
from alembic import op

revision = "index_pending_workflows"
down_revision = "account_provisioning"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("CREATE INDEX idx_event_outbox_pending_workflow "
               "ON event_outbox ((coalesce(payload ->> 'workflowId', '')), id) "
               "WHERE delivered_at IS NULL")


def downgrade():
    op.drop_index("idx_event_outbox_pending_workflow", table_name="event_outbox")
