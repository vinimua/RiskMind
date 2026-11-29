"""子 Agent 的步骤身份；保留历史原文，不自动升级旧运行。"""
from alembic import op
import sqlalchemy as sa
from pathlib import Path
import runpy

revision = "20261127_0029"
down_revision = "20261127_0028"
branch_labels = depends_on = None


def upgrade():
    op.drop_constraint("ck_ledger_plan", "investigation_plans", type_="check")
    op.create_check_constraint("ck_ledger_plan", "investigation_plans", "schema_version IN (1,2,3) AND plan_version > 0")
    op.drop_constraint("ck_planning_schema", "investigation_planning_runs", type_="check")
    op.create_check_constraint("ck_planning_schema", "investigation_planning_runs", "schema_version IN (1,2,3)")
    replace_trigger = runpy.run_path(str(Path(__file__).with_name("20261114_0018_registered_tools.py")))["replace_trigger_body"]
    replace_trigger("planning_integrity", {
        "NEW.schema_version NOT IN (1,2)": "NEW.schema_version NOT IN (1,2,3)",
        "NEW.candidate::jsonb->>'schema_version' IS DISTINCT FROM '2'":
        "NEW.candidate::jsonb->>'schema_version' IS DISTINCT FROM '3'",
    })
    op.add_column("investigation_plan_tasks", sa.Column("agent_name", sa.String(128)))
    op.alter_column("investigation_plan_tasks", "capability", nullable=True)
    op.add_column("investigation_operations", sa.Column("step_id", sa.String(128)))
    op.drop_index("uq_ledger_task_operation", table_name="investigation_operations")
    op.create_index("uq_ledger_task_operation", "investigation_operations",
        ["plan_id", "task_id", "operation_type", sa.text("COALESCE(step_id, '')")], unique=True,
        postgresql_where=sa.text("task_id IS NOT NULL"))
    op.drop_constraint("ck_ledger_operation_schema", "investigation_operations", type_="check")
    op.create_check_constraint("ck_ledger_operation_schema", "investigation_operations",
        "schema_version IN (1,2,3,4) AND (schema_version = 1 OR created_by IS NOT NULL) AND (schema_version <> 4 OR step_id IS NOT NULL)")
    op.drop_constraint("ck_ledger_operation_type", "investigation_operations", type_="check")
    op.create_check_constraint("ck_ledger_operation_type", "investigation_operations",
        "(operation_type = 'OBSERVATION' AND task_id IS NULL) OR (operation_type IN ('QUERY_FORMULATION','KNOWLEDGE_EXECUTION','TOOL_EXECUTION','AGENT_MODEL','AGENT_RESULT') AND task_id IS NOT NULL)")
    op.drop_constraint("ck_ledger_result", "investigation_results", type_="check")
    op.create_check_constraint("ck_ledger_result", "investigation_results",
        "schema_version IN (1,2,3,4) AND NOT (execution_id IS NOT NULL AND observation_id IS NOT NULL)")
    op.add_column("controlled_actions", sa.Column("step_id", sa.String(128)))
    op.drop_constraint("uq_controlled_action_task", "controlled_actions", type_="unique")
    op.create_index("uq_controlled_action_step", "controlled_actions",
        ["run_id", "task_id", sa.text("COALESCE(step_id, '')")], unique=True)
    replace_trigger("controlled_action_integrity", {
        "NEW.task_id,NEW.created_at": "NEW.task_id,NEW.step_id,NEW.created_at",
        "OLD.task_id,OLD.created_at": "OLD.task_id,OLD.step_id,OLD.created_at",
        "OR body->>'task_id' IS DISTINCT FROM NEW.task_id":
        "OR body->>'task_id' IS DISTINCT FROM NEW.task_id OR body->>'step_id' IS DISTINCT FROM NEW.step_id",
    })
    # 扩展现有摘要及归属触发器，不删除历史协议的完整性约束。
    op.execute("""DO $migration$ DECLARE body text; BEGIN
      SELECT pg_get_functiondef('ledger_payload_check()'::regprocedure) INTO body;
      body := replace(body, 'NEW.schema_version NOT IN (1,2,3)', 'NEW.schema_version NOT IN (1,2,3,4)');
      body := replace(body, '''task_id'',''operation_type''', '''task_id'',''step_id'',''operation_type''');
      body := replace(body, '+ (CASE WHEN body->''observation'' <> ''null''::jsonb THEN 1 ELSE 0 END);',
        '+ (CASE WHEN body->''observation'' <> ''null''::jsonb THEN 1 ELSE 0 END)
         + (CASE WHEN body->''message'' <> ''null''::jsonb THEN 1 ELSE 0 END)
         + (CASE WHEN body->''task_result'' <> ''null''::jsonb THEN 1 ELSE 0 END);');
      body := replace(body, 'ELSIF body->''query_request'' IS NULL',
        'ELSIF operation.operation_type = ''AGENT_MODEL'' THEN
           IF NEW.schema_version <> 4 OR body->''message'' IS NULL OR body->''message'' = ''null''::jsonb
              OR NEW.execution_id IS NOT NULL OR NEW.observation_id IS NOT NULL
           THEN RAISE EXCEPTION ''invalid agent model artifact''; END IF;
         ELSIF operation.operation_type = ''AGENT_RESULT'' THEN
           IF NEW.schema_version <> 4 OR body#>>''{task_result,task_id}'' IS DISTINCT FROM operation.task_id
              OR NEW.execution_id IS NOT NULL OR NEW.observation_id IS NOT NULL
           THEN RAISE EXCEPTION ''invalid agent task result''; END IF;
         ELSIF body->''query_request'' IS NULL');
      EXECUTE body;
    END $migration$""")
    op.execute("""CREATE OR REPLACE FUNCTION ledger_task_check() RETURNS trigger LANGUAGE plpgsql AS $$
    DECLARE expected jsonb; parent_payload text;
    BEGIN
      SELECT payload INTO parent_payload FROM investigation_plans WHERE plan_id=NEW.plan_id;
      IF parent_payload IS NULL THEN RETURN NEW; END IF;
      expected := parent_payload::jsonb#>'{plan,tasks}'->NEW.ordinal;
      IF expected->>'task_id' IS DISTINCT FROM NEW.task_id
        OR expected->>'agent_name' IS DISTINCT FROM NEW.agent_name
        OR expected->>'capability' IS DISTINCT FROM NEW.capability
      THEN RAISE EXCEPTION 'task differs from accepted plan'; END IF;
      RETURN NEW;
    END $$""")


def downgrade():
    raise RuntimeError("多步骤运行不可自动降为单次工具执行，需先明确记录退役范围")
