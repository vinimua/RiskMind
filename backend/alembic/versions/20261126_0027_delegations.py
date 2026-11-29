"""会话委派投递与不可变助手回报。"""
from alembic import op
import sqlalchemy as sa

revision = "20261126_0027"
down_revision = "20261125_0026"
branch_labels = depends_on = None


def upgrade():
    op.create_table("chat_delegations",
        sa.Column("delegation_id", sa.String(128), primary_key=True),
        sa.Column("turn_id", sa.String(128), sa.ForeignKey("chat_entry_decisions.turn_id"), unique=True, nullable=False),
        sa.Column("phase", sa.String(32), nullable=False),
        sa.Column("generation", sa.Integer(), nullable=False),
        sa.Column("lease_until", sa.DateTime(timezone=True)),
        sa.Column("available_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("cancel_requested", sa.Boolean(), nullable=False),
        sa.Column("report_attempts", sa.Integer(), nullable=False),
        sa.Column("material", sa.Text()), sa.Column("material_digest", sa.String(64)),
        sa.Column("error", sa.String(128)),
        sa.CheckConstraint("phase IN ('RUN','REPORT','WAITING_APPROVAL','WAITING_VERIFICATION','REPORT_FAILED','DONE')", name="ck_delegation_phase"),
        sa.CheckConstraint("generation >= 0 AND report_attempts >= 0", name="ck_delegation_counts"),
        sa.CheckConstraint("(material IS NULL) = (material_digest IS NULL)", name="ck_delegation_material"))
    op.create_index("ix_delegation_due", "chat_delegations", ["phase", "available_at"])
    op.create_table("chat_delegation_reports",
        sa.Column("report_id", sa.String(128), primary_key=True),
        sa.Column("delegation_id", sa.String(128), sa.ForeignKey("chat_delegations.delegation_id"), unique=True, nullable=False),
        sa.Column("answer", sa.Text(), nullable=False), sa.Column("material_digest", sa.String(64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False))
    op.execute("CREATE TRIGGER immutable_history BEFORE UPDATE OR DELETE ON chat_delegation_reports FOR EACH ROW EXECUTE FUNCTION ledger_immutable()")
    op.execute("""
    CREATE FUNCTION protect_delegation() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
      IF TG_OP='DELETE' THEN RAISE EXCEPTION 'delegation history is retained'; END IF;
      IF ROW(NEW.delegation_id,NEW.turn_id) IS DISTINCT FROM ROW(OLD.delegation_id,OLD.turn_id)
         OR (OLD.material IS NOT NULL AND ROW(NEW.material,NEW.material_digest) IS DISTINCT FROM ROW(OLD.material,OLD.material_digest))
         OR (OLD.cancel_requested AND NOT NEW.cancel_requested)
         THEN RAISE EXCEPTION 'delegation association and report material are immutable'; END IF;
      RETURN NEW;
    END $$;
    CREATE TRIGGER protect_delegation BEFORE UPDATE OR DELETE ON chat_delegations FOR EACH ROW EXECUTE FUNCTION protect_delegation();
    """)


def downgrade():
    raise RuntimeError("委派和回报是历史记录，退役前需明确数据处理范围")
