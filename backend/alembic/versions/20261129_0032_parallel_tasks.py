"""正式并发额度与任务级停止、重新授权事实。"""
from pathlib import Path
import runpy
from alembic import op
import sqlalchemy as sa

revision = "20261129_0032"
down_revision = "20261129_0031"
branch_labels = depends_on = None


def upgrade():
    op.drop_constraint("ck_ledger_plan", "investigation_plans", type_="check")
    op.create_check_constraint("ck_ledger_plan", "investigation_plans", "schema_version IN (1,2,3,4,5) AND plan_version > 0")
    replace = runpy.run_path(str(Path(__file__).with_name("20261114_0018_registered_tools.py")))["replace_trigger_body"]
    replace("ledger_task_check", {"(parent_payload::jsonb->>'schema_version')='4'":
        "(parent_payload::jsonb->>'schema_version') IN ('4','5')"})
    op.create_table("investigation_task_controls",
        sa.Column("control_id", sa.String(128), primary_key=True),
        sa.Column("investigation_id", sa.String(128), nullable=False),
        sa.Column("plan_id", sa.String(128), nullable=False),
        sa.Column("task_id", sa.String(128), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("actor_id", sa.String(128), nullable=False),
        sa.Column("result_id", sa.String(128)), sa.Column("next_round_id", sa.String(128)),
        sa.Column("schema_version", sa.Integer, nullable=False),
        sa.Column("payload", sa.Text, nullable=False), sa.Column("input_digest", sa.String(64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.ForeignKeyConstraint(["plan_id", "task_id"], ["investigation_plan_tasks.plan_id", "investigation_plan_tasks.task_id"]),
        sa.ForeignKeyConstraint(["result_id"], ["investigation_results.result_id"]),
        sa.ForeignKeyConstraint(["investigation_id", "next_round_id"], ["investigation_rounds.investigation_id", "investigation_rounds.round_id"]),
        sa.UniqueConstraint("plan_id", "task_id", "kind", name="uq_task_control_kind"),
        sa.UniqueConstraint("result_id", name="uq_task_continue_result"),
        sa.CheckConstraint("schema_version=1 AND kind IN ('CANCEL','CONTINUE')", name="ck_task_control"))
    op.execute("CREATE TRIGGER immutable_history BEFORE UPDATE OR DELETE ON investigation_task_controls "
        "FOR EACH ROW EXECUTE FUNCTION ledger_immutable()")
    op.execute("""CREATE FUNCTION task_control_check() RETURNS trigger LANGUAGE plpgsql AS $$
    DECLARE body jsonb; parent_case text; field text;
    BEGIN
      body := NEW.payload::jsonb;
      IF encode(sha256(convert_to(NEW.payload,'UTF8')),'hex') <> NEW.input_digest
        THEN RAISE EXCEPTION 'task control digest differs'; END IF;
      FOREACH field IN ARRAY ARRAY['investigation_id','plan_id','task_id','actor_id','kind','result_id','next_round_id'] LOOP
        IF body->>field IS DISTINCT FROM to_jsonb(NEW)->>field
          THEN RAISE EXCEPTION 'task control identity differs'; END IF;
      END LOOP;
      SELECT investigation_id INTO parent_case FROM investigation_plans WHERE plan_id=NEW.plan_id;
      IF parent_case IS DISTINCT FROM NEW.investigation_id
        OR body->>'schema_version' IS DISTINCT FROM NEW.schema_version::text
        OR (NEW.kind='CONTINUE') IS DISTINCT FROM (NEW.result_id IS NOT NULL AND NEW.next_round_id IS NOT NULL)
        OR (NEW.kind='CANCEL' AND (NEW.result_id IS NOT NULL OR NEW.next_round_id IS NOT NULL))
        THEN RAISE EXCEPTION 'task control association differs'; END IF;
      IF NEW.kind='CONTINUE' AND NOT EXISTS (
        SELECT 1 FROM investigation_results r JOIN investigation_operations o USING(operation_key)
        JOIN investigation_run_selections s ON s.result_id=r.result_id
        WHERE r.result_id=NEW.result_id AND o.plan_id=NEW.plan_id AND o.task_id=NEW.task_id
          AND o.operation_type='AGENT_RESULT' AND r.payload::jsonb#>>'{task_result,status}'='CANCELLED')
        THEN RAISE EXCEPTION 'continuation requires the selected cancelled task result'; END IF;
      RETURN NEW;
    END $$""")
    op.execute("CREATE TRIGGER payload_integrity BEFORE INSERT ON investigation_task_controls "
        "FOR EACH ROW EXECUTE FUNCTION task_control_check()")
    op.add_column("chat_delegations", sa.Column("continuation_id", sa.String(128),
        sa.ForeignKey("investigation_task_controls.control_id"), unique=True))
    op.drop_constraint("chat_delegations_turn_id_key", "chat_delegations", type_="unique")
    op.create_index("uq_original_delegation_turn", "chat_delegations", ["turn_id"], unique=True,
        postgresql_where=sa.text("continuation_id IS NULL"))
    replace("protect_delegation", {"ROW(NEW.delegation_id,NEW.turn_id) IS DISTINCT FROM ROW(OLD.delegation_id,OLD.turn_id)":
        "ROW(NEW.delegation_id,NEW.turn_id,NEW.continuation_id) IS DISTINCT FROM ROW(OLD.delegation_id,OLD.turn_id,OLD.continuation_id)"})


def downgrade():
    raise RuntimeError("任务控制及继续历史不可自动删除")
