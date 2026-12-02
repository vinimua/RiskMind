"""调查主 Agent 负责规划与解释；任务工具循环由所选子 Agent 执行。"""

import json
from pathlib import Path

from openai import OpenAI
from pydantic import BaseModel, ConfigDict, Field
from risk_platform.core.observability import observation, record_usage

from risk_platform.agents.prompts import (
    INITIAL_PLANNING_SYSTEM_PROMPT,
    OBSERVATION_SYSTEM_PROMPT,
    build_initial_planning_context,
)
from risk_platform.workflow.contracts import (
    CapabilityType,
    InitialPlanningInput,
    InvestigationPlan,
    InvestigationTask,
    SkillMaterialRef,
)


class _InitialTaskDraft(BaseModel):
    model_config = ConfigDict(extra="forbid")

    objective: str
    expected_result: str
    agent_name: str
    resume_agent_id: str | None = None
    skill_refs: tuple[SkillMaterialRef, ...] = ()


class _InitialPlanDraft(BaseModel):
    model_config = ConfigDict(extra="forbid")

    goal: str
    tasks: list[_InitialTaskDraft] = Field(min_length=1)


def initial_planning_request(planning_input, *, memory_context=None, previous_observations=(),
                             previous_tasks=(), remaining_task_budget=None, skill_catalogue=(), skill_messages=(), agent_catalogue,
                             resumable_agents=()):
    """规划预算预检与实际模型调用使用同一份输入组装。"""
    from risk_platform.execution.tools import TOOL_DEFINITIONS
    supported = {d.capability for d in TOOL_DEFINITIONS.values()}
    if not set(planning_input.available_capabilities) & supported:
        raise ValueError(
            "初始计划没有可用的已注册工具能力"
        )

    context_payload = json.loads(build_initial_planning_context(planning_input))
    context_payload["available_capabilities"] = [c.value for c in planning_input.available_capabilities if c in supported]
    # 保留各份 Observation 来源；单个 Agent 的 STOP 不是全局停止。
    if previous_observations:
        from risk_platform.workflow.observation import RoundObservation
        observations = [RoundObservation.model_validate_json(o.model_dump_json()) for o in previous_observations]
        if len({o.observation_id for o in observations}) != len(observations):
            raise ValueError("规划来源 Observation 不能重复")
        if remaining_task_budget is None or type(remaining_task_budget) is not int or remaining_task_budget <= 0:
            raise ValueError("后续规划必须提供正整数任务预算")
        context_payload["observations"] = [o.model_dump(mode="json") for o in observations]
        context_payload["previous_tasks"] = list(previous_tasks)
        context_payload["remaining_task_budget"] = remaining_task_budget

    if memory_context is not None:
        from risk_platform.memory.context import model_context
        context_payload["historical_memory"] = model_context(memory_context)
    from langchain_core.utils.function_calling import convert_to_openai_tool
    from risk_platform.agents.skills import read_skill, read_execution_result, PLANNING_SKILL_PROMPT
    context_payload["available_agents"] = [{"name": d["name"], "description": d["description"]} for d in agent_catalogue]
    context_payload["resumable_agents"] = [{k: item[k] for k in
        ("agent_id", "agent_name", "objective", "status", "user_authorized_continuation") if k in item}
        for item in resumable_agents]
    context_payload["task_output_rule"] = "每个任务必须填写 agent_name，选择 available_agents 中的执行者；不要输出 capability 或 agent_definition。"
    context_payload["task_output_rule"] += "继续既有工作时填写目录中的 resume_agent_id；独立任务留空，不能自行编造实例身份。"
    context_payload["task_output_rule"] += "带 user_authorized_continuation 的实例是用户明确要求继续的任务，必须选择它并按该要求规划；此授权不代替工具审批。"
    context_payload["task_output_rule"] += "用户取消的任务不能自动重提或换执行者绕过停止决定；只有新的明确继续要求才能续接。"
    context_payload["available_skills"] = [
        {"name": item["name"], "description": item["description"]} for item in skill_catalogue]
    messages = [
        {"role": "system", "content": INITIAL_PLANNING_SYSTEM_PROMPT + PLANNING_SKILL_PROMPT},
        {"role": "user", "content": json.dumps(context_payload, ensure_ascii=False)},
        *skill_messages,
    ]
    declarations = [convert_to_openai_tool(t) for t in (read_skill, read_execution_result)]
    return messages, declarations


class InvestigationAgent:
    def __init__(self, client: OpenAI, model: str, *, tool_model, skill_directory=None):
        from risk_platform.agents.skills import SkillDirectory
        self.client = client
        self.model = model
        self.tool_model = tool_model
        from risk_platform.agents.subagents import load_definitions
        from risk_platform.execution.tools import TOOL_DEFINITIONS
        self.skill_directory = skill_directory if skill_directory is not None else SkillDirectory(Path(__file__).with_name("skill_library"))
        self.definitions = load_definitions(Path(__file__).with_name("definitions"),
            tool_names=TOOL_DEFINITIONS, skill_names={s["name"] for s in self.skill_directory.snapshot()},
            model_names={model})

    def observe_round(self, plan, results, *, planning_input=None, previous_observations=(), available_capabilities=(), skill_materials=(), agent_results=()):
        """只解释本轮真实结果；系统会再次校验所有引用，不赋予当前根因结论资格。"""
        from risk_platform.workflow.observation import ObservationDraft, build_observation_input, project_tool_results
        from risk_platform.core.token_budget import request_tokens, check_request_budget

        payload = build_observation_input(plan, results, planning_input=planning_input,
            previous_observations=previous_observations, available_capabilities=available_capabilities)
        payload["agent_results"] = [r.model_dump(mode="json") if hasattr(r, "model_dump") else r for r in agent_results]
        payload["method_materials_not_case_evidence"] = list(skill_materials)
        messages = [{"role":"system", "content":OBSERVATION_SYSTEM_PROMPT},
                    {"role":"user", "content":json.dumps(payload, ensure_ascii=False)}]
        excess = request_tokens(messages) - 24000
        if excess > 0:
            # 保留任务、方法和历史约束，只缩减完整结果项；状态与省略信息不可删除。
            payload["executions"] = project_tool_results(results, max_tokens=max(1, 8192-excess-128))
            messages[1]["content"] = json.dumps(payload, ensure_ascii=False)
        check_request_budget(dict(messages=messages, tools=[]), input_limit=24000,
                             context_window=32768, output_tokens=4096, safety_tokens=1024)
        with observation("knowledge-observation", model=self.model, request=True):
            response = self.client.chat.completions.create(
                model=self.model,
                messages=messages,
                response_format={"type": "json_object"},
                max_tokens=4096,
            )
            record_usage(response)
        choice = response.choices[0]
        if choice.finish_reason != "stop" or not choice.message.content:
            raise ValueError("本轮解释未完整返回")
        draft = ObservationDraft.model_validate_json(choice.message.content)
        shown = {item["execution_id"]: {c["reference_id"] for c in item.get("items", [])}
                 for item in payload["executions"]}
        for finding in draft.findings:
            for source in finding.sources:
                reference = source.reference if hasattr(source, "reference") else {"reference_id": source.context_id}
                reference_id = reference.get("reference_id") or reference.get("context_id")
                if reference_id not in shown.get(source.execution_id, set()):
                    raise ValueError("模型引用了未提供的工具结果项")
        return draft

    def initial_plan(
        self,
        planning_input: InitialPlanningInput,
        *, memory_context=None, previous_observations=(), previous_tasks=(), remaining_task_budget=None,
        skill_catalogue=(), skill_messages=(), agent_catalogue, resumable_agents=(),
    ) -> InvestigationPlan | dict:
        """使用当前已注册且可用的能力生成候选调查任务。"""

        from risk_platform.core.token_budget import check_request_budget
        messages, declarations = initial_planning_request(planning_input, memory_context=memory_context,
            previous_observations=previous_observations, previous_tasks=previous_tasks,
            remaining_task_budget=remaining_task_budget, skill_catalogue=skill_catalogue, skill_messages=skill_messages,
            agent_catalogue=agent_catalogue, resumable_agents=resumable_agents)
        check_request_budget(dict(messages=messages, tools=declarations), input_limit=24000,
                             context_window=32768, output_tokens=4096, safety_tokens=1024)
        with observation("investigation-planning", model=self.model, request=True):
            response = self.client.chat.completions.create(
                model=self.model,
                messages=messages,
                tools=declarations,
                response_format={"type": "json_object"},
                max_tokens=4096,
            )
            record_usage(response)
        choice = response.choices[0]
        if choice.finish_reason == "tool_calls":
            message = choice.message.model_dump(include={"role", "content", "tool_calls"}, exclude_none=True)
            if not message.get("tool_calls"):
                raise ValueError("Planning tool response is empty")
            return message
        if choice.finish_reason != "stop":
            raise ValueError("初始计划未完整返回，不能接受截断或中止的草案")
        content = choice.message.content
        if not content:
            raise ValueError("初始计划生成失败,模型没有返回任何内容")

        draft = _InitialPlanDraft.model_validate_json(content)
        continuations = {item["agent_id"]: item for item in resumable_agents}
        for task in draft.tasks:
            if task.resume_agent_id is not None and (task.resume_agent_id not in continuations or
                    continuations[task.resume_agent_id]["agent_name"] != task.agent_name):
                raise ValueError("候选选择了未提供或类型不一致的子 Agent 实例")
        if remaining_task_budget is not None and len(draft.tasks) > remaining_task_budget:
            raise ValueError("候选任务超过剩余预算")
        from risk_platform.agents.subagents import AgentDefinition
        definitions = {d["name"]: AgentDefinition.model_validate(d) for d in agent_catalogue}
        if any(task.resume_agent_id is None and task.agent_name not in definitions for task in draft.tasks):
            raise ValueError("候选计划选择了未提供的子 Agent")
        from risk_platform.agents.skills import SkillReadRequest
        methods = {}
        for name, definition in definitions.items():
            if name not in {t.agent_name for t in draft.tasks if t.resume_agent_id is None}:
                continue
            materials = []
            for skill in definition.skills:
                material = self.skill_directory.read(skill_catalogue, SkillReadRequest(name=skill), max_tokens=12000)
                if "error" in material or material.get("has_more") or material.get("next_paragraph") is not None:
                    raise ValueError("子 Agent 必需 Skill 未完整加载")
                materials.append(material)
            methods[name] = tuple(materials)
        return InvestigationPlan(
            goal=draft.goal,
            tasks=[
                InvestigationTask(
                    **({"agent_id": task.resume_agent_id, "resume_from": continuations[task.resume_agent_id]["result_id"]}
                       if task.resume_agent_id else {}),
                    objective=task.objective,
                    agent_name=task.agent_name,
                    agent_definition=(continuations[task.resume_agent_id]["agent_definition"] if task.resume_agent_id
                                      else definitions[task.agent_name]),
                    agent_materials=(tuple(continuations[task.resume_agent_id]["agent_materials"]) if task.resume_agent_id
                                     else methods[task.agent_name]),
                    expected_result=task.expected_result,
                    skill_refs=task.skill_refs,
                )
                for task in draft.tasks
            ],
        )

    def compact_planning(self, messages, *, timeout_seconds):
        """只总结已经完成的旧读取交互；来源和正式材料仍由规划账本保存。"""
        from risk_platform.conversations.agent import SUMMARY_PROMPT
        from risk_platform.conversations.contracts import ConversationSummaryDraft
        from risk_platform.core.token_budget import check_request_budget, estimate_tokens, ContextBudgetExceeded
        request = [{"role":"system", "content":SUMMARY_PROMPT},
                   {"role":"user", "content":json.dumps(messages, ensure_ascii=False)}]
        check_request_budget(request, input_limit=24000, context_window=32768,
                             output_tokens=2048, safety_tokens=1024)
        with observation("planning-compaction", model=self.model, request=True):
            response = self.client.chat.completions.create(model=self.model, messages=request,
                response_format={"type":"json_object"}, max_tokens=2048, timeout=timeout_seconds)
            record_usage(response)
        choice = response.choices[0]
        if choice.finish_reason != "stop" or choice.message.tool_calls:
            raise ValueError("规划摘要未完整返回")
        summary = ConversationSummaryDraft.model_validate_json(choice.message.content).summary
        if estimate_tokens(summary) > 2048:
            raise ContextBudgetExceeded("规划摘要超过预算")
        return summary

# 模型填写：
#     调查目标、任务目标、能力、预期结果

# 程序填写：
#     task_id、初始状态
