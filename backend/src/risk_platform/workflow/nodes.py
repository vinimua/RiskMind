"""任务执行与结果解释；正式图根据已接受推进决定回到计划准备节点。"""

import asyncio
import logging
from risk_platform.workflow.run_guard import RecoveryBlockedError
from risk_platform.workflow.persistence.repository import LedgerConflictError, LedgerIntegrityError

from openai import APITimeoutError, APIConnectionError, APIStatusError
from risk_platform.core.token_budget import ContextBudgetExceeded

from risk_platform.agents.investigation import InvestigationAgent
from risk_platform.execution.contracts import TaskExecutionResult
from risk_platform.execution.tools import tool_definition
from risk_platform.workflow.runtime import InvestigationRuntimeContext, InvestigationAction, check_runtime
from risk_platform.workflow.contracts import InitialPlanningInput, InvestigationPlan, TaskStatus
from risk_platform.workflow.state import InvestigationState
from risk_platform.workflow.observation import (
    ObservationIntegrityError, ObservationResponseError, complete_observation, inconclusive_observation, summarize_executions,
    validate_round_inputs,
)

logger = logging.getLogger(__name__)


def _business_model(model, value):
    return model.model_validate_json(value.model_dump_json()) if hasattr(value, "model_dump_json") else model.model_validate(value)


async def task_execution(state, *, investigation_agent, call, sessions):
    """独立任务有界并行；等待释放名额，主图统一暂停，终态按计划顺序汇总。"""
    from risk_platform.agents.subagents import execute_task
    from langgraph.types import interrupt
    from sqlalchemy import select
    from risk_platform.workflow.persistence import repository as ledger
    from risk_platform.workflow.persistence.models import AcceptedPlanRow, ControlledActionRow, TaskControlRow
    from risk_platform.workflow.persistence.contracts import AcceptedPlan
    from risk_platform.workflow.task_control import (
        completed_task, cancelled_outcome, require_active, TaskCancelled, TaskWaiting,
    )
    plan = _business_model(InvestigationPlan, state["investigation_plan"])
    source = _business_model(InitialPlanningInput, state["planning_input"])
    async with sessions() as session:
        accepted = ledger._read(await session.get(AcceptedPlanRow, call.execution.identity.plan_id), AcceptedPlan)
    semaphore = asyncio.Semaphore(accepted.task_concurrency)

    async def run(task):
        async with semaphore:
            await call.execution.guard.before_step()
            completed = await completed_task(sessions, call, task)
            if completed is not None:
                return completed
            try:
                async with sessions.begin() as session:
                    # 未核实的外部写入仍须走原工具恢复路径，取消不能把它变成未执行。
                    unknown = await session.scalar(select(ControlledActionRow.action_id).where(
                        ControlledActionRow.plan_id == accepted.plan_id, ControlledActionRow.task_id == task.task_id,
                        ControlledActionRow.status.in_(("EXECUTING", "UNCERTAIN"))))
                    if unknown is None:
                        await require_active(session, accepted.plan_id, task.task_id)
                dependencies = dict(task=task, planning_input=source, goal=plan.goal,
                    agent=investigation_agent, call=call, sessions=sessions, budget=accepted.subagent_budget)
                if task.agent_arguments is None:
                    # v5 正式任务未保存工具参数，继续同一执行器及原固定输入。
                    return await execute_task(**dependencies)
                from risk_platform.agents.task_tools import TASK_TOOLS
                return await TASK_TOOLS[task.agent_name].ainvoke(task.agent_arguments,
                    config={"configurable": dependencies})
            except TaskCancelled:
                return await cancelled_outcome(sessions, call, task, model_name=investigation_agent.model
                    if task.agent_definition.model == "inherit" else task.agent_definition.model)

    async def collect(task):
        try:
            return await run(task)
        except TaskWaiting as waiting:
            return waiting
        except asyncio.CancelledError:
            raise
        except BaseException as error:
            if call.execution.guard.failure is None:
                call.execution.guard.failure = error
            return error

    # interrupt 的恢复值不是批准。每次重放先从账本收拢所有分支，再决定是否仍需暂停。
    branches = await asyncio.gather(*(collect(task) for task in plan.tasks))
    errors = [item for item in branches if isinstance(item, BaseException) and not isinstance(item, TaskWaiting)]
    if errors:
        raise call.execution.guard.failure
    waiting = [item.value for item in branches if isinstance(item, TaskWaiting)]
    async with sessions() as session:
        stopped = list(await session.scalars(select(TaskControlRow.task_id).where(
            TaskControlRow.plan_id == accepted.plan_id, TaskControlRow.kind == "CANCEL"))) if waiting else []
    while waiting:
        interrupt(dict(status="WAITING_VERIFICATION" if any(w["status"] == "WAITING_VERIFICATION" for w in waiting)
            else "WAITING_APPROVAL", pending_actions=[w["pending_action"] for w in waiting], cancelled_tasks=stopped))
    results, outcomes, tasks = [], [], []
    for task, (outcome, executed) in zip(plan.tasks, branches, strict=True):
        outcomes.append(outcome)
        known = {r.execution_id for r in results}
        results.extend(r for r in executed if r.execution_id not in known)
        status = TaskStatus(outcome.status)
        tasks.append(task.model_copy(update={"status": status}))
    return {"investigation_plan": plan.model_copy(update={"tasks": tasks}),
            "task_execution_results": results, "agent_results": outcomes}


async def observation(state: InvestigationState, *, investigation_agent: InvestigationAgent,
                      runtime_context: InvestigationRuntimeContext, observation_phase, previous_observations=(), previous_tasks=(),
                      observation_sources=None, skill_materials=()) -> dict[str, object]:
    """统一 Observation 阶段入口，分离解释逻辑与持久化机制。"""
    planning_input = _business_model(InitialPlanningInput, state["planning_input"])
    check_runtime(runtime_context, InvestigationAction.CONTINUE, planning_input)
    plan = _business_model(InvestigationPlan, state["investigation_plan"])
    results = [_business_model(TaskExecutionResult, row) for row in state["task_execution_results"]]
    # 进入模型或持久化阶段前核验完整输入，不保存损坏的业务事实。
    plan, results = validate_round_inputs(plan, results, agent_results=state["agent_results"])
# | 材料 | 内容 |
# |---|---|
# | 原始调查背景 | credit-v3 的 PSI 出现异常，需要调查 |
# | 第一轮 Observation | 查到近期规则发生变更，但尚不清楚适用版本 |
# | 第二轮 Observation | 查到适用版本，但尚未确认异常时段是否已生效 |
    async def explain(model_step, read_prior):
        return await _interpret_observation(
            plan, results, model_step=model_step, planning_input=planning_input, read_prior=read_prior,
            previous_tasks=previous_tasks, observation_sources=observation_sources,
            investigation_agent=investigation_agent, timeout_seconds=runtime_context.timeout_seconds,
            previous_observations=previous_observations,
            skill_materials=skill_materials, agent_results=state["agent_results"],
            investigation_id=runtime_context.investigation.investigation_id, round_id=runtime_context.round.round_id,
            available_capabilities=tuple(capability for capability in planning_input.available_capabilities
                if any(tool_definition(binding.name).capability == capability for binding in runtime_context.tools)),
        )
    if not callable(observation_phase):
        raise TypeError("必须显式提供阶段执行器")
    output = await observation_phase(explain, results=results, agent_results=state["agent_results"])
    # 这是供图更新 State 的字段，但图还会接着调用 advance_round()。
    return {"observation": output}

# graph.py：传入函数并预填依赖
#     ↓
# nodes.observation()：调用它
#     ↓
# phase_execution.observation_phase()：执行或复用解释
#     ↓
# _phase()：负责账本和事务

# | 函数 | 知道什么 |
# |---|---|
# | `explain()` | 怎样解释本轮结果 |
# | `observation_phase()` | 解释阶段需要登记哪些输入、保存什么产物 |
# | `_phase()` | 怎样查历史、登记尝试、提交结果和恢复 |

# observation() 已核验计划与结果；解释函数只消费已解析数据。
#     ↓
# 判断有没有可用于解释的材料
#     ├─ 没有 → 生成 INCONCLUSIVE
#     └─ 有 → 调用模型解释，再校验来源
#                   └─ 超时、非法输出等 → 生成 INCONCLUSIVE

async def _interpret_observation(
    plan, results, *, model_step, read_prior, previous_tasks, observation_sources, planning_input, investigation_agent: InvestigationAgent,
    timeout_seconds, previous_observations=(), available_capabilities=(), skill_materials=(), agent_results=(),
    investigation_id=None, round_id=None,
):
    """解释已校验的本轮结果并验证引用；材料不足或模型失败时返回不确定。"""
    from risk_platform.core.case_reference import resolve_case_reference
    query = planning_input.user_query
    reference = resolve_case_reference(query.query, investigation_id=investigation_id) if query else None
    summaries, _ = summarize_executions(results)
    if not any(item.outcome in ("RESULT_AVAILABLE",) for item in summaries):
        from risk_platform.execution.agent_contracts import AgentResult
        statuses = "、".join(f"{value.task_id}={value.status}"
            for value in (AgentResult.model_validate(item) for item in agent_results))
        return inconclusive_observation(
            results, "NO_KNOWLEDGE_AVAILABLE", "本轮没有可用于解释的知识，未调用解释模型" +
            ("；正式任务状态：" + statuses if statuses else ""),
        )
    validation_stage = "model_response"
    try:
        async with asyncio.timeout(timeout_seconds):
#             同时提供：
# - 本轮计划和结果。
# - 原始调查背景。
# - 历史 Observation。
# - 当前绑定工具对应的可用能力。
            loaded = {}

            async def load_evidence(execution_id):
                result = await read_prior(execution_id)
                loaded[execution_id] = result
                return result.model_copy(deep=True)

            draft = await investigation_agent.observe_round(
                plan.model_copy(deep=True),
                [result.model_copy(deep=True) for result in results], model_step=model_step,
                read_prior=load_evidence, previous_tasks=previous_tasks, observation_sources=observation_sources,
                planning_input=planning_input.model_copy(deep=True),
                previous_observations=previous_observations, agent_results=agent_results,
                available_capabilities=available_capabilities,
                **({"case_reference": reference} if reference is not None else {}),
                **({"skill_materials": skill_materials} if skill_materials else {}),
            )
            # 完成正式 Observation 的构造和来源校验。
        validation_stage = "formal_observation"
        output = complete_observation(results, draft, historical_results=loaded.values())
    except ContextBudgetExceeded:
        output = inconclusive_observation(results, "OBSERVATION_INPUT_BUDGET_EXCEEDED", "工具结果超出解释输入预算，未形成结论")
    except (TimeoutError, APITimeoutError):
        output = inconclusive_observation(results, "OBSERVATION_TIMEOUT", "本轮知识解释超时")
    except (RecoveryBlockedError, LedgerConflictError, LedgerIntegrityError):
        raise
    except ValueError as error:
        diagnostic = {"reason": type(error).__name__}
        if isinstance(error, ObservationResponseError):
            diagnostic = error.diagnostic
        elif isinstance(error, ObservationIntegrityError):
            diagnostic = {"reason": error.reason}
        logger.warning("observation_validation_failed investigation=%s round=%s stage=%s diagnostic=%s",
                       investigation_id, round_id, validation_stage, diagnostic)
        output = inconclusive_observation(results, "OBSERVATION_INVALID", "本轮知识解释结构或来源引用不合法")
    except (APIConnectionError, APIStatusError):
        output = inconclusive_observation(results, "OBSERVATION_DEPENDENCY_FAILURE", "知识解释服务未能完成请求")
    except RuntimeError:
        output = inconclusive_observation(results, "OBSERVATION_FAILED", "本轮知识解释未能完成")
    return output
