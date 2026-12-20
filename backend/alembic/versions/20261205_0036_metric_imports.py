"""Store immutable batches of precomputed model metrics."""
from alembic import op
import sqlalchemy as sa

revision = "20261205_0036"
down_revision = "20261205_0035"
branch_labels = depends_on = None


def upgrade():
    op.create_table("metric_snapshot_imports",
        sa.Column("batch_id", sa.String(128), primary_key=True),
        sa.Column("payload", sa.Text(), nullable=False),
        sa.Column("imported_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("payload::jsonb->>'batch_id' = batch_id", name="ck_metric_import_batch_id"))
    op.execute("CREATE TRIGGER immutable_history BEFORE UPDATE OR DELETE ON metric_snapshot_imports "
               "FOR EACH ROW EXECUTE FUNCTION ledger_immutable()")


def downgrade():
    raise RuntimeError("Imported metric history cannot be removed by an automatic downgrade")
