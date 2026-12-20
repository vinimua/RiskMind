"""调查主 Agent 负责规划与解释；任务工具循环由所选子 Agent 执行。"""

import json
import asyncio
import hashlib
from pathlib import Path

from openai import OpenAI
from pydantic import BaseModel, ConfigDict, Field, model_validator, ValidationError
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


class PlanningSource(BaseModel):
    model_config = ConfigDict(extra="forbid")
    execution_id: str = Field(min_length=1)
    reference_id: str = Field(min_length=1)


class PlanningAnalysis(BaseModel):
    model_config = ConfigDict(extra="forbid")
    statement: str = Field(min_length=1)
    sources: list[PlanningSource] = Field(min_length=1)


class PlanningProgress(BaseModel):
    model_config = ConfigDict(extra="forbid")
    analyses: list[PlanningAnalysis] = Field(default_factory=list)
    resolved_question_ids: list[str] = Field(default_factory=list)
    unresolved_questions: list[str] = Field(default_factory=list)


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
    task_rules += ("\n继续读取时可在任意读取调用的 planning_progress 记录新增规划线索和待核实问题。"
        "analyses 仅引用此前可见的执行结果项 execution_id 和 reference_id。"
        "取得新证据后，继续读取前及时记录分析及来源。旧工具正文可能被移出，资料摘录不证明本案事实。"
        "working_memory 是模型的阶段记录；已解决的问题填写 resolved_question_ids。"
        "笔记不属于正式证据，不替代任务 skill_refs 或授权。需要核实时补读原文。")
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
    from langchain_core.utils.function_calling import convert_to_openai_function
    schema = convert_to_openai_function(PlanningProgress)["parameters"]
    for reader in declarations:
        reader["function"]["parameters"]["properties"]["planning_progress"] = schema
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
    from risk_platform.core.working_memory import project_memory
    messages = project_memory(messages, 1, "planning_progress")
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
    earlier = set()
    original = observations
    for position, old in enumerate(original[:-1]):
        if position:
            earlier.update(e["execution_id"] for e in original[position - 1]["execution_summaries"])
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
            record = compact_round(old, group, source, earlier_ids=earlier)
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


OBSERVATION_INPUT = 24000
OBSERVATION_OUTPUT = 4096
OBSERVATION_READS = 8


class ObservationRead(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    round_id: str | None = Field(default=None, min_length=1)
    task_id: str | None = Field(default=None, min_length=1)
    execution_id: str | None = Field(default=None, min_length=1)
    start_item: int = Field(default=0, ge=0)
    observation_progress: PlanningProgress | None = None

    @model_validator(mode="after")
    def one_target(self):
        if self.round_id and not self.task_id:
            raise ValueError("轮次仅用于定位历史任务")
        if (self.task_id is None) == (self.execution_id is None):
            raise ValueError("指定一个任务或执行编号")
        return self


def source_key(source):
    if hasattr(source, "context_id"):
        return source.execution_id, source.context_id
    return source.execution_id, source.reference.get("reference_id") or source.reference.get("context_id")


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

    async def observe_round(self, plan, results, *, model_step, planning_input=None,
                            previous_tasks=(), observation_sources=None, read_prior=None,
                            previous_observations=(), available_capabilities=(), skill_materials=(),
                            agent_results=(), case_reference=None):
        """本轮仅允许补读正式执行，逐次保存响应，最后交由节点复核。"""
        from risk_platform.execution.agent_contracts import AgentResult
        from risk_platform.workflow.observation import (
            ObservationDraft, ObservationReply, ObservationResponseError, project_tool_results, page_items,
        )
        from risk_platform.core.token_budget import (
            request_tokens, check_request_budget, project_read_messages, ContextBudgetExceeded,
        )
        from risk_platform.core.working_memory import project_memory
        from langchain_core.utils.function_calling import convert_to_openai_function

        outcomes = [AgentResult.model_validate(item) for item in agent_results]
        tasks = {r.task_id: r.execution_refs for r in outcomes}
        cited = {source_key(src) for r in outcomes for f in r.findings for src in f.sources}
        rows = project_tool_results(results, max_tokens=None)
        by_id = {row["execution_id"]: row for row in rows}
        evidence = []
        for row in rows:
            items = [i for i in row["items"] if (row["execution_id"], i["reference_id"]) in cited]
            if items:
                evidence.append(row | dict(items=items, omitted_items=len(row["items"])-len(items)))
        from risk_platform.memory.investigation_memory import round_index
        history = []
        prior_tasks = {(t["round_id"], t["task_id"]): t for t in previous_tasks}
        origins = {}
        for observation_record in previous_observations:
            old = observation_record.model_dump(mode="json")
            group = [t for t in previous_tasks if t["observation_id"] == old["observation_id"]]
            index_fields = round_index(old, group, (observation_sources or {}).get(old["observation_id"]))
            for ref in index_fields["task_refs"]:
                for eid in ref["execution_ids"]:
                    origins.setdefault(eid, index_fields["round_id"])
            history.append(old | index_fields)
        payload = dict(original_input=planning_input.model_dump(mode="json") if planning_input else None,
            previous_observations=history, available_capabilities=list(available_capabilities),
            goal=plan.goal, tasks=[dict(task_id=t.task_id, objective=t.objective,
                expected_result=t.expected_result) for t in plan.tasks],
            agent_results=[r.model_dump(mode="json", include={
                "task_id", "status", "findings", "unresolved_questions", "stop_reason"}) |
                dict(execution_count=len(r.execution_refs)) for r in outcomes],
            executions=evidence, method_materials_not_case_evidence=list(skill_materials))
        if case_reference is not None:
            payload["case_reference"] = case_reference
        tools = [dict(type="function", function=dict(name=name, description=description,
                 parameters=convert_to_openai_function(contract)["parameters"]))
                 for name, description, contract in (
                     ("submit_observation", "提交本轮综合观察和继续或停止建议", ObservationDraft),
                     ("read_execution_result", "按任务查执行目录或按执行编号补读，起点从0开始", ObservationRead))]
        system = dict(role="system", content=OBSERVATION_SYSTEM_PROMPT +
                      ("\n" + CASE_REFERENCE_RULE if case_reference is not None else ""))
        dialogue = []
        for index in range(OBSERVATION_READS + 1):
            enabled = tools if index < OBSERVATION_READS else tools[:1]
            base = [system, dict(role="user", content=json.dumps(payload, ensure_ascii=False))]
            messages = project_memory([*base, *dialogue], 1, "observation_progress")
            messages = project_read_messages(messages, max_tokens=OBSERVATION_INPUT,
                tools=enabled, source_fields={"read_execution_result": ("start_item",)},
                whole_batches=True)
            # 仅调整本次请求的副本。保留最新观察和已提交的工作记忆。
            size = request_tokens(messages, enabled)
            view = json.loads(messages[1]["content"])
            for old in history[:-1]:
                if size <= OBSERVATION_INPUT:
                    break
                record = dict(round_id=old["round_id"], source_id=old["source_id"],
                    task_refs=old["task_refs"], execution_summaries=old["execution_summaries"],
                    knowledge_scope=old["knowledge_scope"],
                    observation_id=old["observation_id"], status=old["status"],
                    action=old["action"], statements=[f["statement"] for f in old["findings"]],
                    unresolved_questions=old["unresolved_questions"], error=old.get("error"),
                    stop_reason=old.get("stop_reason"))
                trial = view | dict(previous_observations=[o for o in view["previous_observations"]
                    if o["observation_id"] != old["observation_id"]],
                    historical_memory=[*view.get("historical_memory", []), record])
                candidate = messages.copy()
                candidate[1] = dict(role="user", content=json.dumps(trial, ensure_ascii=False))
                cost = request_tokens(candidate, enabled)
                if cost < size:
                    messages, size, view = candidate, cost, trial
            # 移出最大正文，来源仍在任务发现中。补读页优先于首轮材料。
            while size > OBSERVATION_INPUT and view["executions"]:
                largest = max(view["executions"], key=lambda e: len(json.dumps(e, ensure_ascii=False)))
                view["executions"].remove(largest)
                messages[1] = dict(role="user", content=json.dumps(view, ensure_ascii=False))
                size = request_tokens(messages, enabled)
            check_request_budget(dict(messages=messages, tools=enabled), input_limit=OBSERVATION_INPUT,
                context_window=32768, output_tokens=OBSERVATION_OUTPUT, safety_tokens=1024)
            shown = list(view["executions"])
            shown.extend(json.loads(m["content"]) for m in messages if m["role"] == "tool")
            visible = {(row["execution_id"], item["reference_id"]) for row in shown
                       if "execution_id" in row for item in row.get("items", [])}
            request = dict(model=self.model, messages=messages, tools=enabled,
                           max_tokens=OBSERVATION_OUTPUT)
            digest = hashlib.sha256(json.dumps(request, sort_keys=True, ensure_ascii=False).encode()).hexdigest()

            async def generate():
                with observation("knowledge-observation", model=self.model, request=True):
                    response = await asyncio.to_thread(self.client.chat.completions.create, **request)
                    record_usage(response)
                choice = response.choices[0]
                return ObservationReply(finish_reason=choice.finish_reason,
                    calls=[c.model_dump(mode="json") for c in getattr(choice.message, "tool_calls", None) or ()],
                    reasoning_content=getattr(choice.message, "reasoning_content", None))

            reply = await model_step(index, digest, generate)
            shape = dict(finish_reason=reply.finish_reason, call_count=len(reply.calls))
            if reply.finish_reason != "tool_calls" or len(reply.calls) != 1:
                raise ObservationResponseError("expected_single_tool_call", shape)
            call = reply.calls[0]
            if call.get("type") != "function" or not call.get("id") or not isinstance(call.get("function"), dict):
                raise ObservationResponseError("invalid_tool_call", shape)
            name = call["function"]["name"]
            raw = call["function"]["arguments"]
            if name == "submit_observation":
                try:
                    draft = ObservationDraft.model_validate_json(raw)
                except ValidationError as error:
                    reason = "invalid_json" if error.errors()[0]["type"] == "json_invalid" else "invalid_schema"
                    raise ObservationResponseError(reason, shape) from None
                if any(source_key(src) not in visible for f in draft.findings for src in f.sources):
                    raise ObservationResponseError("reference_not_presented", shape)
                return draft
            if name != "read_execution_result" or index >= OBSERVATION_READS:
                raise ObservationResponseError("read_limit_or_unknown_tool", shape)
            read = ObservationRead.model_validate_json(raw)
            progress = read.observation_progress
            if progress and any((s.execution_id, s.reference_id) not in visible
                                for f in progress.analyses for s in f.sources):
                raise ObservationResponseError("progress_reference_not_presented", shape)
            if read.round_id is not None:
                task = prior_tasks.get((read.round_id, read.task_id))
                if task is None:
                    raise ObservationResponseError("unknown_historical_task", shape)
                units = task["findings"]
                page = dict(round_id=read.round_id, task_id=read.task_id, items=[], start_item=read.start_item,
                            objective=task["objective"], unresolved_questions=task["unresolved_questions"])
            elif read.task_id is not None:
                if read.task_id not in tasks:
                    raise ObservationResponseError("unknown_task", shape)
                units = [{k: by_id[e][k] for k in ("execution_id", "tool_name", "status", "outcome")} |
                         dict(total_items=len(by_id[e]["items"])) for e in tasks[read.task_id]]
                page = dict(task_id=read.task_id, items=[], start_item=read.start_item)
            else:
                row = by_id.get(read.execution_id)
                if row is None:
                    if read.execution_id not in origins:
                        raise ObservationResponseError("unknown_execution", shape)
                    prior = await read_prior(read.execution_id)
                    row, = project_tool_results([prior], max_tokens=None)
                    row["round_id"] = origins[read.execution_id]
                units = row["items"]
                page = {k:v for k,v in row.items() if k not in ("items","omitted_items","next_page_arguments")}
                page.update(items=[], start_item=read.start_item)
            page = page_items(page, units, start_item=read.start_item, max_tokens=OBSERVATION_INPUT // 3)
            args = read.model_dump_json(exclude={"observation_progress"}, exclude_none=True)
            assistant = dict(role="assistant", tool_calls=[dict(id=call["id"], type="function",
                function=dict(name=name, arguments=args))], content=(
                    json.dumps(dict(observation_progress=progress.model_dump()), ensure_ascii=False)
                    if progress else ""))
            if reply.reasoning_content:
                assistant["reasoning_content"] = reply.reasoning_content
            dialogue.extend([assistant, dict(role="tool", tool_call_id=call["id"],
                                            content=json.dumps(page, ensure_ascii=False))])
        raise ContextBudgetExceeded("Observation 补读预算耗尽")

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
            if call.get("type") != "function" or not call.get("id") or not isinstance(call.get("function"), dict):
                raise ObservationResponseError("invalid_tool_call", shape)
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
