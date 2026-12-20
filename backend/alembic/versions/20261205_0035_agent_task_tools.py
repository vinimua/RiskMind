"""保存 Agent Tool 参数，保留不可变历史计划原文。"""
from pathlib import Path
import runpy
from alembic import op

revision = "20261205_0035"
down_revision = "20261201_0034"
branch_labels = depends_on = None


def upgrade():
    op.drop_constraint("ck_ledger_plan", "investigation_plans", type_="check")
    op.create_check_constraint("ck_ledger_plan", "investigation_plans",
        "schema_version IN (1,2,3,4,5,6) AND plan_version > 0")
    op.drop_constraint("ck_planning_schema", "investigation_planning_runs", type_="check")
    op.create_check_constraint("ck_planning_schema", "investigation_planning_runs", "schema_version IN (1,2,3,4,5)")
    replace = runpy.run_path(str(Path(__file__).with_name("20261114_0018_registered_tools.py")))["replace_trigger_body"]
    replace("ledger_task_check", {"IN ('4','5')": "IN ('4','5','6')"})
    replace("ledger_payload_check", {
        "NEW.schema_version NOT IN (1,2,3,4,5)": "NEW.schema_version NOT IN (1,2,3,4,5,6)",
    })
    replace("planning_integrity", {
        "NEW.schema_version NOT IN (1,2,3,4)": "NEW.schema_version NOT IN (1,2,3,4,5)",
        "NEW.candidate::jsonb->>'schema_version' IS DISTINCT FROM '4'":
            "(NEW.candidate::jsonb->>'schema_version') NOT IN ('4','5')",
    })


def downgrade():
    raise RuntimeError("Agent Tool 正式计划不可自动删除或降级")
