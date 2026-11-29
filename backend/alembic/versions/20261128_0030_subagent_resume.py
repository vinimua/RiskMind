"""子 Agent 稳定身份及单链续接；历史计划不自动升级。"""
from pathlib import Path
import runpy
from alembic import op
import sqlalchemy as sa

revision = "20261128_0030"
down_revision = "20261127_0029"
branch_labels = depends_on = None


def upgrade():
    op.add_column("investigation_plan_tasks", sa.Column("agent_id", sa.String(128)))
    op.add_column("investigation_plan_tasks", sa.Column("resume_from", sa.String(128)))
    op.create_foreign_key("fk_task_resume", "investigation_plan_tasks", "investigation_results", ["resume_from"], ["result_id"])
    op.create_unique_constraint("uq_task_resume", "investigation_plan_tasks", ["resume_from"])
    op.create_unique_constraint("uq_plan_agent", "investigation_plan_tasks", ["plan_id", "agent_id"])
    op.create_index("ix_task_agent", "investigation_plan_tasks", ["agent_id"])
    op.drop_constraint("ck_ledger_plan", "investigation_plans", type_="check")
    op.create_check_constraint("ck_ledger_plan", "investigation_plans", "schema_version IN (1,2,3,4) AND plan_version > 0")
    op.drop_constraint("ck_planning_schema", "investigation_planning_runs", type_="check")
    op.create_check_constraint("ck_planning_schema", "investigation_planning_runs", "schema_version IN (1,2,3,4)")
    replace_trigger = runpy.run_path(str(Path(__file__).with_name("20261114_0018_registered_tools.py")))["replace_trigger_body"]
    replace_trigger("planning_integrity", {
        "NEW.schema_version NOT IN (1,2,3)": "NEW.schema_version NOT IN (1,2,3,4)",
        "NEW.candidate::jsonb->>'schema_version' IS DISTINCT FROM '3'":
        "NEW.candidate::jsonb->>'schema_version' IS DISTINCT FROM '4'",
    })
    replace_trigger("ledger_task_check", {
        "OR expected->>'agent_name' IS DISTINCT FROM NEW.agent_name":
        "OR expected->>'agent_name' IS DISTINCT FROM NEW.agent_name\n"
        " OR expected->>'agent_id' IS DISTINCT FROM NEW.agent_id\n"
        " OR expected->>'resume_from' IS DISTINCT FROM NEW.resume_from\n"
        " OR ((parent_payload::jsonb->>'schema_version')='4' AND NEW.agent_id IS NULL)",
    })


def downgrade():
    raise RuntimeError("续接关联不可自动删除，需先明确运行退役范围")
