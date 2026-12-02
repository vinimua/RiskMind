"""保存本轮聊天读取的压缩边界，原始交互继续保留。"""
from alembic import op
import sqlalchemy as sa

revision = "20261201_0033"
down_revision = "20261129_0032"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table("chat_read_contexts",
        sa.Column("turn_id", sa.String(128), primary_key=True),
        sa.Column("version", sa.Integer(), primary_key=True),
        sa.Column("payload", sa.Text(), nullable=False),
        sa.Column("digest", sa.String(64), nullable=False),
        sa.ForeignKeyConstraint(["turn_id"], ["chat_turns.turn_id"]),
        sa.CheckConstraint("version > 0", name="ck_chat_read_context_version"))
    op.execute("CREATE TRIGGER immutable_history BEFORE UPDATE OR DELETE ON chat_read_contexts "
               "FOR EACH ROW EXECUTE FUNCTION ledger_immutable()")


def downgrade():
    raise RuntimeError("已有读取压缩边界不可静默删除，请明确数据退役方案")
