"""持久化唤醒请求和安全重试次数，不改写历史交付材料。"""
from alembic import op
import sqlalchemy as sa

revision = "20261127_0028"
down_revision = "20261126_0027"
branch_labels = depends_on = None


def upgrade():
    op.add_column("chat_delegations", sa.Column("resume_requested", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.add_column("chat_delegations", sa.Column("run_attempts", sa.Integer(), nullable=False, server_default="0"))
    op.drop_constraint("ck_delegation_phase", "chat_delegations", type_="check")
    op.create_check_constraint("ck_delegation_phase", "chat_delegations",
        "phase IN ('RUN','REPORT','WAITING_APPROVAL','WAITING_VERIFICATION','REPORT_FAILED','FAILED','DONE')")
    op.create_check_constraint("ck_delegation_run_attempts", "chat_delegations", "run_attempts >= 0")


def downgrade():
    raise RuntimeError("需先明确恢复记录的退役范围")
