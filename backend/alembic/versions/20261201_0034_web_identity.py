"""Store registered accounts and revocable login sessions."""
from alembic import op
import sqlalchemy as sa

revision = "20261201_0034"
down_revision = "20261201_0033"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table("web_accounts",
        sa.Column("actor_id", sa.String(128), primary_key=True),
        sa.Column("username", sa.String(64), nullable=False, unique=True),
        sa.Column("password_hash", sa.String(256), nullable=False),
        sa.Column("role", sa.String(16), nullable=False),
        sa.Column("active", sa.Boolean(), nullable=False),
        sa.CheckConstraint("role IN ('user','admin')", name="ck_web_account_role"))
    op.create_table("web_login_sessions",
        sa.Column("digest", sa.String(64), primary_key=True),
        sa.Column("actor_id", sa.String(128), sa.ForeignKey("web_accounts.actor_id"), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False))
    op.create_index("ix_web_login_sessions_actor_id", "web_login_sessions", ["actor_id"])
    op.create_index("ix_web_login_sessions_expires_at", "web_login_sessions", ["expires_at"])
    op.create_index("ix_chat_conversations_owner_page", "chat_conversations", ["owner_id", "conversation_id"])


def downgrade():
    op.drop_index("ix_chat_conversations_owner_page", table_name="chat_conversations")
    op.drop_table("web_login_sessions")
    op.drop_table("web_accounts")
