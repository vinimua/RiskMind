"""当前主图测试共用的客户端、案件与检索替身。"""
import json
from pathlib import Path
from contextlib import asynccontextmanager
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
from langchain_core.messages import AIMessage
from risk_platform.execution import knowledge
from risk_platform.execution.contracts import KnowledgeExecutionContext
from risk_platform.workflow.knowledge_tool import KnowledgeSearchTool
from risk_platform.workflow.checkpoints import postgres_checkpointer
from risk_platform.workflow import runner as runner_module
from risk_platform.workflow.access import load_runtime_context
from risk_platform.workflow.runtime import InvestigationAction
from risk_platform.workflow.contracts import InitialPlanningInput, InvestigationTask, InvestigationPlan, UserQuery
from risk_platform.workflow.persistence import repository as ledger
from risk_platform.workflow.persistence.contracts import AcceptedPlan, InvestigationRecord, RoundRecord
from risk_platform.agents.subagents import AgentDefinition
from risk_platform.agents.skills import SkillDirectory
from risk_platform.knowledge.contracts import KnowledgeHit, KnowledgeSourceRef
from risk_platform.knowledge.context_resolution import ContextResolutionResult
from risk_platform.knowledge.retrieval import DenseChildRetrievalResult, RetrievedKnowledgeHit
from risk_platform.knowledge.serving_contracts import KnowledgeContext, RetrievalRouteSnapshot
from risk_platform.workflow.observation import ObservationDraft

class ProcessLost(BaseException):
    pass

class Agent:
    model = "test-model"
    skill_directory = SkillDirectory(Path(__file__).parents[2]/"src/risk_platform/agents/skill_library")
    def __init__(self):
        self.events = []
        self.definition = AgentDefinition(name="knowledge", description="查历史", tools=("knowledge_search",),
            model="inherit", max_model_calls=4, max_tool_calls=3, max_tokens=20000,
            timeout_seconds=60, system_prompt="调查指定任务")
        self.definitions = {"knowledge":self.definition}
        self.tool_model = KnowledgeModel()
    def initial_plan(self, *_args, **_options):
        raise AssertionError("恢复不得重新规划")
    async def observe_round(self, *_args, **_options):
        self.events.append("observation")
        return ObservationDraft(findings=(), unresolved_questions=(), action="STOP", stop_reason="完成")

class KnowledgeModel:
    def bind(self, **options): return self
    def bind_tools(self, tools, **options): return self
    async def ainvoke(self, messages, **options):
        if any(m.type == "tool" for m in messages):
            return AIMessage(content="", tool_calls=[dict(id="submit", name="submit_task_result", args=dict(status="COMPLETED", findings=[], unresolved_questions=[], stop_reason="完成"))], response_metadata={"finish_reason":"tool_calls"})
        return AIMessage(content="", tool_calls=[dict(id="read", name="knowledge_search", args={"query":"Query task", "top_k":1})], response_metadata={"finish_reason":"tool_calls"})

@asynccontextmanager
async def resources(url, agent, *, setup=False, task_concurrency=2, round_token_budget=100000):
    engine = create_async_engine(url)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with postgres_checkpointer(url, setup=setup) as saver:
            runner = runner_module.InvestigationRunner(agent, session_factory=sessions, checkpointer=saver,
                task_concurrency=task_concurrency, round_token_budget=round_token_budget)
            yield sessions, saver, runner
    finally:
        await engine.dispose()


async def seed(sessions, count=2, suffix="", *, definition=None):
    async with sessions.begin() as session:
        source = InitialPlanningInput(user_query=UserQuery(query="指标为何下降？", model_id="M"),
                                      available_capabilities=["KNOWLEDGE_RETRIEVAL"])
        await ledger.register_investigation(session, InvestigationRecord(investigation_id="I"+suffix, created_by="A", planning_input=source))
        await ledger.register_round(session, RoundRecord(investigation_id="I"+suffix, round_id="R"+suffix, round_number=1))
        await ledger.accept_plan(session, AcceptedPlan(schema_version=5, investigation_id="I"+suffix, round_id="R"+suffix, plan_id="P"+suffix, plan_version=1,
            plan=InvestigationPlan(goal="调查历史背景", tasks=[InvestigationTask(task_id=f"T{i}", objective="查历史",
                agent_name="knowledge", agent_definition=definition or Agent().definition, expected_result="线索") for i in range(count)])))


async def context(sessions, actor="A", permission=lambda *_: True, timeout=30, suffix=""):
    async with sessions() as session:
        return await load_runtime_context(session, investigation_id="I"+suffix, round_id="R"+suffix,
            actor_id=actor, timeout_seconds=timeout,
            tools=(KnowledgeSearchTool(KnowledgeExecutionContext(actor_id=actor, index_profile="parent-child-v1", scope={"model_id": "M"}, timeout_seconds=timeout), lambda *_: True, session_factory=sessions),),
            authorize_resource=permission,
            action=InvestigationAction.READ if actor == "reader" else InvestigationAction.CONTINUE)


def retrieval(monkeypatch, agent, *, case_text=None):
    route = {"collection": "physical-v1"}
    async def search(request, **_):
        task = request.query.split()[-1]
        agent.events.append("search:" + task)
        hit = KnowledgeHit(source=KnowledgeSourceRef(document_id="D-"+task, document_version="v1", chunk_id="C-"+task),
            document_type="INCIDENT_REPORT", model_id="M", title="历史报告", section_path="原因",
            content=case_text or "历史案例", rank=1)
        return DenseChildRetrievalResult(snapshot=RetrievalRouteSnapshot(index_profile="parent-child-v1",
            collection=route["collection"], route_version=1), hits=(RetrievedKnowledgeHit(hit=hit, score=.8),))
    async def resolve(result, **_):
        return ContextResolutionResult(snapshot=result.snapshot, contexts=tuple(KnowledgeContext(context_id="P-"+row.hit.source.chunk_id,
            content=case_text or "历史案例说明需要核查当前数据", supporting_hits=(row.hit,)) for row in result.hits))
    monkeypatch.setattr(knowledge, "retrieve_dense_children", search)
    monkeypatch.setattr(knowledge, "resolve_knowledge_contexts", resolve)
    return route
