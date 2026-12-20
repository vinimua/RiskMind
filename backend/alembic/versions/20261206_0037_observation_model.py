from pathlib import Path
import runpy
from alembic import op

revision = "20261206_0037"
down_revision = "20261205_0036"
branch_labels = depends_on = None


def upgrade():
    op.drop_constraint("ck_ledger_operation_type", "investigation_operations", type_="check")
    op.create_check_constraint("ck_ledger_operation_type", "investigation_operations",
        "(operation_type IN ('OBSERVATION','OBSERVATION_MODEL') AND task_id IS NULL) OR "
        "(operation_type IN ('QUERY_FORMULATION','KNOWLEDGE_EXECUTION','TOOL_EXECUTION','AGENT_CONTEXT','AGENT_MODEL','AGENT_RESULT') AND task_id IS NOT NULL)")
    replace = runpy.run_path(str(Path(__file__).with_name("20261114_0018_registered_tools.py")))["replace_trigger_body"]
    replace("ledger_payload_check", {
        "ELSIF operation.operation_type = 'AGENT_MODEL' THEN":
        "ELSIF operation.operation_type IN ('AGENT_MODEL','OBSERVATION_MODEL') THEN",
    })


def downgrade():
    raise RuntimeError("Observation model history must be retained")
