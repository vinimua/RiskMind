"""子 Agent 压缩及补读复用阶段账本。"""
from pathlib import Path
import runpy
from alembic import op

revision = "20261129_0031"
down_revision = "20261128_0030"
branch_labels = depends_on = None


def upgrade():
    op.drop_constraint("ck_ledger_operation_type", "investigation_operations", type_="check")
    op.create_check_constraint("ck_ledger_operation_type", "investigation_operations",
        "(operation_type = 'OBSERVATION' AND task_id IS NULL) OR "
        "(operation_type IN ('QUERY_FORMULATION','KNOWLEDGE_EXECUTION','TOOL_EXECUTION','AGENT_CONTEXT','AGENT_MODEL','AGENT_RESULT') AND task_id IS NOT NULL)")
    op.drop_constraint("ck_ledger_result", "investigation_results", type_="check")
    op.create_check_constraint("ck_ledger_result", "investigation_results",
        "schema_version IN (1,2,3,4,5) AND NOT (execution_id IS NOT NULL AND observation_id IS NOT NULL)")
    replace = runpy.run_path(str(Path(__file__).with_name("20261114_0018_registered_tools.py")))["replace_trigger_body"]
    replace("ledger_payload_check", {
        "NEW.schema_version NOT IN (1,2,3,4)": "NEW.schema_version NOT IN (1,2,3,4,5)",
        "NEW.schema_version <> 4": "NEW.schema_version <> 5",
        "+ (CASE WHEN body->'message' <> 'null'::jsonb THEN 1 ELSE 0 END)":
        "+ (CASE WHEN body->'context' IS NOT NULL AND body->'context' <> 'null'::jsonb THEN 1 ELSE 0 END) + (CASE WHEN body->'message' <> 'null'::jsonb THEN 1 ELSE 0 END)",
        "ELSIF operation.operation_type = 'AGENT_MODEL' THEN":
        "ELSIF operation.operation_type = 'AGENT_CONTEXT' THEN "
        "IF NEW.schema_version <> 5 OR body->'context' IS NULL OR body->'context' = 'null'::jsonb "
        "OR NEW.execution_id IS NOT NULL OR NEW.observation_id IS NOT NULL "
        "THEN RAISE EXCEPTION 'invalid agent context artifact'; END IF; "
        "ELSIF operation.operation_type = 'AGENT_MODEL' THEN",
    })


def downgrade():
    raise RuntimeError("已引用的上下文边界不能自动删除")
