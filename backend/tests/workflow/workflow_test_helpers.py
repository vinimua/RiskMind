"""只供业务单元测试的阶段替身，不是生产调查入口。"""

from risk_platform.workflow import nodes
from risk_platform.workflow.runtime import InvestigationAction, check_runtime
from risk_platform.execution.tools import ToolCall


async def run_phase(produce, **_):
    async def model_step(index, digest, generate):
        return await generate()
    return await produce(model_step, None)


def tool_call(arguments):
    return ToolCall("knowledge_search", arguments)


def runtime_for(source, execution, *, authorize=lambda *_: True):
    from test_runtime import make_runtime
    return make_runtime(source, execution, authorize_knowledge=authorize, allow_unscoped=True)


def state(count=2):
    """当前任务契约的单元测试输入；正式执行与恢复使用 PostgreSQL 测试。"""
    from risk_platform.agents.subagents import AgentDefinition
    from risk_platform.workflow.contracts import InitialPlanningInput, InvestigationPlan, InvestigationTask
    definition = AgentDefinition(name="knowledge",description="知识调查",tools=("knowledge_search",),model="inherit",
        max_model_calls=5,max_tool_calls=4,max_tokens=20000,timeout_seconds=30,system_prompt="仅调查指定任务")
    return {"planning_input":InitialPlanningInput(user_query={"query":"调查","model_id":"M"},
                available_capabilities=["KNOWLEDGE_RETRIEVAL"]),
        "investigation_plan":InvestigationPlan(goal="调查背景",tasks=[InvestigationTask(task_id=f"T{i}",
            objective=f"调查目标{i}",expected_result="有来源的知识",agent_name="knowledge",agent_definition=definition) for i in range(count)]),
        "agent_results":[],"task_execution_results":[]}


def context():
    from risk_platform.execution.contracts import KnowledgeExecutionContext
    return KnowledgeExecutionContext(actor_id="trusted",index_profile="baseline-v1",scope={"model_id":"M"},max_top_k=5)
