"""任务执行与结果解释；正式图根据已接受推进决定回到计划准备节点。"""

import asyncio

from openai import APITimeoutError, APIConnectionError, APIStatusError
from pydantic import ValidationError
from risk_platform.core.token_budget import ContextBudgetExceeded

from risk_platform.agents.investigation import InvestigationAgent
from risk_platform.execution.contracts import TaskExecutionResult
from risk_platform.execution.tools import tool_definition
from risk_platform.workflow.runtime import InvestigationRuntimeContext, InvestigationAction, check_runtime
from risk_platform.workflow.contracts import InitialPlanningInput, InvestigationPlan, TaskStatus
from risk_platform.workflow.state import InvestigationState
from risk_platform.workflow.observation import (
    complete_observation, inconclusive_observation, summarize_executions,
    validate_round_inputs,
)



def _business_model(model, value):
    return model.model_validate_json(value.model_dump_json()) if hasattr(value, "model_dump_json") else model.model_validate(value)


async def task_execution(state, *, investigation_agent, call, sessions):
    """所有正式任务按已选执行者执行；不保留单次工具直通路径。"""
    from risk_platform.agents.subagents import execute_task
    plan = _business_model(InvestigationPlan, state["investigation_plan"])
    source = _business_model(InitialPlanningInput, state["planning_input"])
    results, outcomes, tasks = [], [], []
    for task in plan.tasks:
        outcome, executed = await execute_task(task, source, goal=plan.goal,
            agent=investigation_agent, call=call, sessions=sessions)
        outcomes.append(outcome)
        known = {r.execution_id for r in results}
        results.extend(r for r in executed if r.execution_id not in known)
        status = {"COMPLETED": TaskStatus.COMPLETED, "PARTIAL": TaskStatus.PARTIAL, "FAILED": TaskStatus.FAILED}[outcome.status]
        tasks.append(task.model_copy(update={"status": status}))
    return {"investigation_plan": plan.model_copy(update={"tasks": tasks}),
            "task_execution_results": results, "agent_results": outcomes}


async def observation(state: InvestigationState, *, investigation_agent: InvestigationAgent,
                      runtime_context: InvestigationRuntimeContext, observation_phase, previous_observations=(), skill_materials=()) -> dict[str, object]:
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
    async def explain():
        return await _interpret_observation(
            plan, results, planning_input=planning_input,
            investigation_agent=investigation_agent, timeout_seconds=runtime_context.timeout_seconds,
            previous_observations=previous_observations,
            skill_materials=skill_materials, agent_results=state["agent_results"],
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
    plan, results, *, planning_input, investigation_agent: InvestigationAgent,
    timeout_seconds, previous_observations=(), available_capabilities=(), skill_materials=(), agent_results=(),
):
    """解释已校验的本轮结果并验证引用；材料不足或模型失败时返回不确定。"""
    summaries, _ = summarize_executions(results)
    if not any(item.outcome in ("RESULT_AVAILABLE",) for item in summaries):
        return inconclusive_observation(
            results, "NO_KNOWLEDGE_AVAILABLE", "本轮没有可用于解释的知识，未调用解释模型",
        )
    try:
        async with asyncio.timeout(timeout_seconds):
#             同时提供：
# - 本轮计划和结果。
# - 原始调查背景。
# - 历史 Observation。
# - 当前绑定工具对应的可用能力。
            draft = await asyncio.to_thread(
                investigation_agent.observe_round, plan.model_copy(deep=True),
                [result.model_copy(deep=True) for result in results],
                planning_input=planning_input.model_copy(deep=True),
                previous_observations=previous_observations, agent_results=agent_results,
                available_capabilities=available_capabilities,
                **({"skill_materials": skill_materials} if skill_materials else {}),
            )
            # 完成正式 Observation 的构造和来源校验。
        output = complete_observation(results, draft)
    except ContextBudgetExceeded:
        output = inconclusive_observation(results, "OBSERVATION_INPUT_BUDGET_EXCEEDED", "工具结果超出解释输入预算，未形成结论")
    except (TimeoutError, APITimeoutError):
        output = inconclusive_observation(results, "OBSERVATION_TIMEOUT", "本轮知识解释超时")
    except (ValidationError, ValueError):
        output = inconclusive_observation(results, "OBSERVATION_INVALID", "本轮知识解释结构或来源引用不合法")
    except (APIConnectionError, APIStatusError):
        output = inconclusive_observation(results, "OBSERVATION_DEPENDENCY_FAILURE", "知识解释服务未能完成请求")
    except Exception:
        output = inconclusive_observation(results, "OBSERVATION_FAILED", "本轮知识解释未能完成")
    return output
