"""调查主 Agent 负责规划与解释；任务工具循环由所选子 Agent 执行。"""

import json
from pathlib import Path

from openai import OpenAI
from pydantic import ValidationError
from risk_platform.core.observability import observation, record_usage
from risk_platform.core.case_reference import CASE_REFERENCE_RULE

from risk_platform.agents.prompts import (
    INITIAL_PLANNING_SYSTEM_PROMPT,
    OBSERVATION_SYSTEM_PROMPT,
    build_initial_planning_context,
)
from risk_platform.workflow.contracts import (
    InitialPlanningInput,
    InvestigationPlan,
    InvestigationTask,
    SkillMaterialRef,
)


PLANNING_WINDOW = 32768
PLANNING_OUTPUT = 4096
PLANNING_SAFETY = 1024
PLANNING_INPUT = PLANNING_WINDOW - PLANNING_OUTPUT - PLANNING_SAFETY
PLANNING_DIALOGUE = 8000
PLANNING_MARGIN = 512


def planning_instructions(skill_catalogue):
    """从本轮目录生成系统规则与读取工具声明，供请求和恢复指纹共用。"""
    from langchain_core.utils.function_calling import convert_to_openai_tool
    from risk_platform.agents.skills import read_skill, read_execution_result, PLANNING_SKILL_PROMPT

    task_rules = (
        "调用调查任务工具提出候选计划，正式接受后才执行。"
        "继续既有工作时填写目录中的 resume_agent_id，不能编造实例身份。"
        "带 user_authorized_continuation 的实例必须选择并续接，此授权不代替工具审批。"
        "不能自动重提用户取消的任务或换执行者绕过停止决定。"
        "同批仅包含任务工具或仅读取工具，依赖前序结果的任务放在后续轮次。")
    catalogue = [
        {"name": item["name"], "description": item["description"]} for item in skill_catalogue]
    system = INITIAL_PLANNING_SYSTEM_PROMPT + "\n" + task_rules
    declarations = []
    if catalogue:
        system += PLANNING_SKILL_PROMPT + "\navailable_skills=" + json.dumps(catalogue, ensure_ascii=False)
        reader = convert_to_openai_tool(read_skill)
        reader["function"]["parameters"]["properties"]["name"]["enum"] = [item["name"] for item in catalogue]
        declarations.append(reader)
    else:
        system += "\n本轮没有可用调查方法，任务 skill_refs 填空数组。"
    declarations.append(convert_to_openai_tool(read_execution_result))
    return system, declarations


def initial_planning_request(planning_input, *, previous_observations=(),
                             previous_tasks=(), observation_sources=None, remaining_task_budget=None, round_cache=None, skill_catalogue=(), skill_messages=(), agent_catalogue,
                             resumable_agents=(), case_reference=None):
    """规划预算预检与实际模型调用使用同一份输入组装。"""
    from risk_platform.execution.tools import TOOL_DEFINITIONS
    supported = {d.capability for d in TOOL_DEFINITIONS.values()}
    if not set(planning_input.available_capabilities) & supported:
        raise ValueError(
            "初始计划没有可用的已注册工具能力"
        )

    context_payload = json.loads(build_initial_planning_context(planning_input))
    if case_reference is not None:
        context_payload["case_reference"] = case_reference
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

    from langchain_core.utils.function_calling import convert_to_openai_tool
    context_payload["resumable_agents"] = [{k: item[k] for k in
        ("agent_id", "agent_name", "objective", "status", "user_authorized_continuation") if k in item}
        for item in resumable_agents]
    system, declarations = planning_instructions(skill_catalogue)
    messages = [
        {"role": "system", "content": system
         + ("\n" + CASE_REFERENCE_RULE if case_reference is not None else "")},
        {"role": "user", "content": json.dumps(context_payload, ensure_ascii=False)},
        *skill_messages,
    ]
    from risk_platform.agents.task_tools import TASK_TOOLS
    names = {d["name"] for d in agent_catalogue} | {d["agent_name"] for d in resumable_agents}
    declarations.extend(convert_to_openai_tool(TASK_TOOLS[name]) for name in sorted(names & TASK_TOOLS.keys()))
    if previous_observations:
        fit_planning_history(messages, declarations, context_payload, observation_sources or {}, round_cache)
    return messages, declarations


def fit_planning_history(messages, declarations, payload, observation_sources, round_cache):
    """仅编辑本次请求副本，按来源保留全部发现。"""
    from risk_platform.core.token_budget import request_tokens, ContextBudgetExceeded

    observations = payload["observations"]
    tasks = payload["previous_tasks"]
    hard = PLANNING_INPUT - PLANNING_MARGIN

    from risk_platform.memory.investigation_memory import compact_round
    messages[1]["content"] = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    size = request_tokens(messages[:2], declarations)
    # 按正式计划所属轮次分组。执行记录可能被续接任务复用，不能靠 execution_id 猜轮次。
    for old in list(observations[:-1]):
        if size <= hard - PLANNING_DIALOGUE:
            break
        oid = old["observation_id"]
        group = [t for t in tasks if t.get("observation_id") == oid]
        if not group:
            continue
        # 仅在同一个模型请求的预检和发送之间复用，不能跨重规划、权限变更或恢复。
        source = observation_sources.get(oid)
        record = round_cache.get(source) if round_cache is not None else None
        if record is None:
            record = compact_round(old, group, source)
            if round_cache is not None:
                round_cache[source] = record
        view = dict(payload)
        view["observations"] = [o for o in observations if o["observation_id"] != oid]
        view["previous_tasks"] = [t for t in tasks if t.get("observation_id") != oid]
        view["historical_memory"] = [*payload.get("historical_memory", ()), record]
        trial = messages[:2]
        trial[1] = dict(trial[1], content=json.dumps(view, ensure_ascii=False, separators=(",", ":")))
        cost = request_tokens(trial, declarations)
        if cost < size:
            payload = view
            observations, tasks = view["observations"], view["previous_tasks"]
            messages[1] = trial[1]
            size = cost
    if size >= hard:
        raise ContextBudgetExceeded("无法完整保留调查发现、来源和未解决问题，停止规划")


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
            tool_names=TOOL_DEFINITIONS,
            model_names={model})
        from risk_platform.agents.task_tools import TASK_TOOLS
        if self.definitions.keys() - TASK_TOOLS.keys():
            raise ValueError("部署子 Agent 缺少注册的任务工具")

    def observe_round(self, plan, results, *, planning_input=None, previous_observations=(), available_capabilities=(), skill_materials=(), agent_results=(), case_reference=None):
        """只解释本轮真实结果；系统会再次校验所有引用，不赋予当前根因结论资格。"""
        from risk_platform.workflow.observation import (
            ObservationDraft, ObservationResponseError, build_observation_input, project_tool_results,
        )
        from risk_platform.core.token_budget import request_tokens, check_request_budget

        payload = build_observation_input(plan, results, planning_input=planning_input,
            previous_observations=previous_observations, available_capabilities=available_capabilities)
        payload["agent_results"] = [r.model_dump(mode="json") if hasattr(r, "model_dump") else r for r in agent_results]
        payload["method_materials_not_case_evidence"] = list(skill_materials)
        if case_reference is not None:
            payload["case_reference"] = case_reference
        messages = [{"role":"system", "content":OBSERVATION_SYSTEM_PROMPT
                     + ("\n" + CASE_REFERENCE_RULE if case_reference is not None else "")},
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
                max_tokens=16384,
            )
            record_usage(response)
        choice = response.choices[0]
        content = choice.message.content
        usage = getattr(response, "usage", None)
        finish = choice.finish_reason
        response_shape = dict(
            finish_reason=finish if finish in (None, "stop", "length", "content_filter", "tool_calls", "function_call") else "other",
            content_chars=len(content or ""), output_tokens=getattr(usage, "completion_tokens", None),
            reasoning_tokens=getattr(getattr(usage, "completion_tokens_details", None), "reasoning_tokens", None),
        )
        if finish != "stop" or not content:
            raise ObservationResponseError("incomplete_response", response_shape)
        try:
            draft = ObservationDraft.model_validate_json(content)
        except ValidationError as error:
            issues = [{"type": item["type"], "path": item["loc"][:-1] if item["type"] == "extra_forbidden" else item["loc"]}
                      for item in error.errors(include_input=False, include_context=False, include_url=False)[:10]]
            reason = "invalid_json" if issues[0]["type"] == "json_invalid" else "invalid_schema"
            raise ObservationResponseError(reason, response_shape, issues=issues) from None
        shown = {item["execution_id"]: {c["reference_id"] for c in item.get("items", [])}
                 for item in payload["executions"]}
        for finding in draft.findings:
            for source in finding.sources:
                reference = source.reference if hasattr(source, "reference") else {"reference_id": source.context_id}
                reference_id = reference.get("reference_id") or reference.get("context_id")
                if reference_id not in shown.get(source.execution_id, set()):
                    raise ObservationResponseError("reference_not_presented", response_shape)
        return draft

    def initial_plan(
        self,
        planning_input: InitialPlanningInput,
        *, previous_observations=(), previous_tasks=(), observation_sources=None, remaining_task_budget=None, round_cache=None,
        skill_catalogue=(), skill_messages=(), agent_catalogue, resumable_agents=(), case_reference=None,
    ) -> dict:
        """使用当前已注册且可用的能力生成候选调查任务。"""

        from risk_platform.core.token_budget import check_request_budget
        messages, declarations = initial_planning_request(planning_input,
            previous_observations=previous_observations, previous_tasks=previous_tasks, observation_sources=observation_sources,
            round_cache=round_cache,
            remaining_task_budget=remaining_task_budget, skill_catalogue=skill_catalogue, skill_messages=skill_messages,
            agent_catalogue=agent_catalogue, resumable_agents=resumable_agents, case_reference=case_reference)
        check_request_budget(dict(messages=messages, tools=declarations), input_limit=PLANNING_INPUT,
                             context_window=PLANNING_WINDOW, output_tokens=PLANNING_OUTPUT, safety_tokens=PLANNING_SAFETY)
        with observation("investigation-planning", model=self.model, request=True):
            response = self.client.chat.completions.create(
                model=self.model,
                messages=messages,
                tools=declarations,
                max_tokens=PLANNING_OUTPUT,
            )
            record_usage(response)
        choice = response.choices[0]
        if choice.finish_reason == "tool_calls":
            message = choice.message.model_dump(include={"role", "content", "tool_calls"}, exclude_none=True)
            if not message.get("tool_calls"):
                raise ValueError("Planning tool response is empty")
            return message
        raise ValueError("规划必须返回完整的原生工具调用，不能返回文本计划")

    def plan_from_tool_calls(self, message, planning_input, *, agent_catalogue,
                             resumable_agents=(), remaining_task_budget=None):
        """校验任务调用并关联正式定义，此处不执行工具。"""
        from risk_platform.agents.task_tools import TASK_TOOLS
        calls = message["tool_calls"]
        if remaining_task_budget is not None and len(calls) > remaining_task_budget:
            raise ValueError("候选任务超过剩余预算")
        selected = []
        for call in calls:
            if call.get("type") != "function" or call["function"]["name"] not in TASK_TOOLS:
                raise ValueError("候选任务不能混入材料读取或未知工具")
            name = call["function"]["name"]
            selected.append((name, TASK_TOOLS[name].args_schema.model_validate_json(call["function"]["arguments"])))
        continuations = {item["agent_id"]: item for item in resumable_agents}
        for name, task in selected:
            if task.resume_agent_id is not None and (task.resume_agent_id not in continuations or
                    continuations[task.resume_agent_id]["agent_name"] != name):
                raise ValueError("候选选择了未提供或类型不一致的子 Agent 实例")
        from risk_platform.agents.subagents import AgentDefinition
        definitions = {d["name"]: AgentDefinition.model_validate(d) for d in agent_catalogue}
        if any(task.resume_agent_id is None and name not in definitions for name, task in selected):
            raise ValueError("候选计划选择了未提供的子 Agent")
        return InvestigationPlan(
            goal=planning_input.user_query.query if planning_input.user_query else planning_input.monitoring_alert.symptom,
            tasks=[
                InvestigationTask(
                    **({"agent_id": task.resume_agent_id, "resume_from": continuations[task.resume_agent_id]["result_id"]}
                       if task.resume_agent_id else {}),
                    objective=task.objective,
                    agent_name=name,
                    agent_arguments=task.model_dump(mode="json"),
                    agent_definition=(continuations[task.resume_agent_id]["agent_definition"] if task.resume_agent_id
                                      else definitions[name]),
                    agent_materials=(tuple(continuations[task.resume_agent_id]["agent_materials"]) if task.resume_agent_id
                                     else ()),
                    expected_result=task.expected_result,
                    skill_refs=tuple(SkillMaterialRef.model_validate(ref) for ref in task.skill_refs),
                )
                for name, task in selected
            ],
        )
