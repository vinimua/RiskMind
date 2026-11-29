# 子 Agent 如何恢复工作：Claude Code 机制、RiskMind 实现与开发教训

核对日期：2026-11-29。本文依据当前工作区代码与 Claude Code 官方文档编写。代码尚未提交，行号可能随修改变化，因此源码链接主要指向文件和函数名。

本文中的“踩坑”包括设计错误、重复处理和恢复边界问题；同时列出涉及的关键类，便于结合代码阅读。代码块分别标明实际节选或解释性示例。

## 1. 先区分三件不同的事

| 行为 | 要解决的问题 | RiskMind 当前做法 |
|---|---|---|
| 中断恢复 | 同一个正式任务尚未可靠结束，进程退出了 | 恢复原阶段，复用已提交结果；未知外部调用按恢复策略处理 |
| 继续工作 | 旧任务已经提交 COMPLETED 或 PARTIAL，现在有后续要求 | 接受新任务，沿用 agent_id，通过 resume_from 关联旧结果 |
| 长期记忆 | 新任务希望使用以往积累的经验和偏好 | 与执行历史分开；本次没有实现按子 Agent 类型积累长期记忆 |

一个具体例子：

```text
T1：调查模型 M 的异常
实例 A1：读取指标定义 → 查询总体 PSI → 提交 PARTIAL，结果 R1

T2：继续调查异常客群
仍用 A1，resume_from=R1
恢复可使用的历史 → 新查询客群指标 → 提交新的结果 R2
```

T2 不是修改 T1。T1 的计划、执行结果和状态保持原样。续接也不等于任务依赖：一个任务依赖另一个任务的结果，不一定需要继承同一个 Agent 的完整历史。

## 2. Claude Code 官方确认了什么

这里描述产品公开行为，不声称获得了 Claude Code 内部源码。

普通调用产生新实例；继续旧实例使用 `SendMessage` 定位 ID 或名称，并延续历史。达到 `maxTurns` 后可返回部分结果再继续。用户取消的实例不能由 Claude 自动复活；父级消息也不能代替用户审批。上述接口不要求启用 Agent Teams。[官方恢复说明](https://code.claude.com/docs/en/sub-agents#resume-subagents)

子 Agent 的 JSONL 历史独立保存；恢复原会话后可继续访问，受清理期限限制。父会话压缩不改写子 Agent 历史；子 Agent 自己也能自动压缩。名称可能因重启或重新绑定失效，稳定 ID 更适合精确定位。[官方历史与压缩说明](https://code.claude.com/docs/en/sub-agents#resume-subagents)

文档给出的历史路径为 `~/.claude/projects/{project}/{sessionId}/subagents/agent-{agentId}.jsonl`。普通调用创建身份，向旧 ID 发消息继续同一身份；实际加载、调度和文件写入的内部类没有在本文核验。父级收到结果不等于自动获得子级全部历史。

```text
父级委派 → 新实例 A1 → 自己的历史 → 返回结果
                   ↑
            发消息继续 A1
```

这个结构是对文档行为的概括，不是官方内部函数调用图。

CC 的 Agent 循环由模型选择下一步、工具执行实际动作组成；恢复记录不意味着还原外部数据库或文件系统。分析恢复设计时，应分别考虑对话状态和外部环境。[官方工作机制](https://code.claude.com/docs/en/how-claude-code-works)

长期记忆与 Transcript 不是一件事。CC 的自动记忆保存经过整理的知识；它不同于恢复一段具体执行历史。不能用一份经验笔记代替此前工具记录。[官方记忆说明](https://code.claude.com/docs/en/memory)

## 3. 我们借鉴了什么，又保留了什么

RiskMind 借鉴“稳定身份、独立历史、可以继续、上下文可压缩”的思路，但继续指令经过正式计划接受，而非新增任意消息入口。

```mermaid
flowchart TD
    U[用户后续要求或 Observation 缺口] --> P[Plan 选择执行者与可续接实例]
    P --> V[校验并正式接受新任务]
    V --> E[task_execution → execute_task]
    E --> H[授权历史与加载摘要边界]
    H --> M[模型与工具循环]
    M --> R[新任务结果]
    R --> O[Observation]
```

这是调查业务链的简化图，不是完整 LangGraph 拓扑。没有为了 Resume 增加第二套流程编排器、实例服务或子 Agent 图。

| 维度 | RiskMind 的具体选择 |
|---|---|
| 继续指令从哪里来 | 新一轮正式接受的任务 |
| 历史保存在哪里 | PostgreSQL 阶段账本 |
| 稳定实例如何表示 | 任务关联中的 agent_id |
| 历次工作如何串联 | resume_from 指向前一次正式结果 ID |
| 并发分叉如何限制 | 接受事务锁、最新结果检查、数据库唯一约束 |
| 高风险操作 | 继续走原审批链，续接指令不授予批准权限 |
| 当前范围 | 顺序执行与跨任务续接，没有任意 SendMessage 或嵌套委派 |

## 4. 关键字段和类分别负责什么

| 名称 | 含义与权威来源 |
|---|---|
| AgentDefinition | 执行者模板：说明、工具、模型、预算、系统提示词；从可信部署目录加载 |
| agent_name | 模板名称，例如 metric-investigator |
| agent_id | 稳定实例身份；新实例由程序生成，续接沿用原值 |
| task_id | 某一次正式任务的身份，续接任务使用新值 |
| resume_agent_id | 模型草案字段，只能选择服务端目录提供的实例 |
| resume_from | 程序解析后的精确前序结果 ID，不是模板名或实例 ID |
| InvestigationTask | 当前正式任务需要保存的目标、执行者定义、方法材料和续接关联 |
| AcceptedPlan | 数据库正式接受的计划；不能把模型草案直接当作它 |
| AgentOperationInput | 某个模型、工具、上下文或结果阶段的稳定业务输入 |
| AgentArtifact | 阶段产物容器；当前 v5，message、execution、context 等只能出现一种 |
| AgentResult | 一次任务的状态、发现、缺口、来源和消耗 |
| RunExecutionContext | 原有运行身份、恢复策略和 guard；不等于子 Agent 的长期记忆 |

当前没有额外的 `AgentInstance` 数据表。稳定身份通过正式任务与前序结果的关联表达。也不能把工作流的 `run_id` 直接解释为 CC 的某次子 Agent Run：两者粒度不同，一个调查运行可以包含多个任务。

源码：[定义与执行](../backend/src/risk_platform/agents/subagents.py)、[任务契约](../backend/src/risk_platform/workflow/contracts.py)、[阶段输入](../backend/src/risk_platform/workflow/persistence/business_inputs.py)、[产物契约](../backend/src/risk_platform/workflow/persistence/recovery_contracts.py)。

## 5. 从模型选择到正式接受

### 5.1 目录提供选择，不提供全部历史正文

`resumable_agents()` 查询当前案件中已结束且没有后续任务的实例，只把 COMPLETED、PARTIAL 放进候选目录。它直接读取当前正式结果对应的任务，不为生成目录遍历整条历史。

规划输入的实际投影节选：

```python
context_payload["resumable_agents"] = [
    {k: item[k] for k in ("agent_id", "agent_name", "objective", "status")}
    for item in resumable_agents
]
```

模型知道“有哪些可以继续的执行者、以前做了什么、什么状态”，不需要先读每个实例所有工具日志。

### 5.2 模型选择实例，程序解析精确来源

以下为解释性示例，不是完整任务 Schema：

```json
{
  "agent_name": "metric-investigator",
  "resume_agent_id": "agent-A1",
  "objective": "继续调查异常客群"
}
```

`InvestigationAgent.initial_plan()` 用服务端目录把 A1 转为精确的前序 `result_id`，并继承目录固定的定义和方法材料：

```python
{"agent_id": task.resume_agent_id,
 "resume_from": continuations[task.resume_agent_id]["result_id"]}
```

模型不负责填写凭证、批准事实或任意新实例身份。来源不在目录、类型不匹配时明确拒绝。

### 5.3 正式接受阻止分叉

`_accept_candidate()` 完成历史授权，并在最终接受事务中重新核对固定目录。`ledger.accept_plan()` 再调用 `validate_resume()`。

实际校验逻辑的核心是：

```python
await ledger._lock(session, "agent:" + task.agent_id)
chain = await history_chain(session, task.resume_from,
    investigation_id=investigation_id)
previous, _, _, _ = chain[-1]
```

随后检查实例与定义一致、前序结果没有后继、实例全部已接受任务恰好构成这条链。最后一项避免从过期结果继续，或在实例已有执行中任务时再启动另一个任务。

```text
允许：R1 → T2 → R2 → T3

拒绝：R1 → T2
      R1 → T3     同一个前序结果产生两个后继
```

事务锁协调接受过程，`resume_from` 的唯一约束再保护数据库不变量。普通“先查状态，再插入”不足以防止并发分叉。相同已接受计划重复提交仍应返回原记录。

源码：[规划接受](../backend/src/risk_platform/workflow/planning.py)、[账本接受](../backend/src/risk_platform/workflow/persistence/repository.py)、[续接校验](../backend/src/risk_platform/workflow/subagent_history.py)、[0030 迁移](../backend/alembic/versions/20261128_0030_subagent_resume.py)。

## 6. execute_task 如何恢复上下文

当前真实入口节选：

```python
history, historical, inherited_model = await load_authorized_history(
    sessions, task, runtime=runtime)
model_name = inherited_model
async with sessions() as session:
    context = await latest_context(session, history)
    historical_messages, shown = await history_messages(
        session, history, context=context)
```

三个返回值不要混淆：

- `history`：已核验的任务、正式计划、任务结果和工具步骤记录。
- `historical`：授权续接链上的完整工具执行结果，供确定性校验和补读使用。
- `historical_messages`：这次准备发给模型的消息副本，不等于全部持久化事实。

因此，“只查询未覆盖历史”具体指跳过已被摘要覆盖的旧模型消息正文。当前权限检查仍会读取需要核验的历史工具记录，不能宣称恢复时完全不读被压缩区域的任何数据。

### 6.1 授权与模型消息组装分开

`load_authorized_history()` 的顺序是：

```text
短事务：本地授权、正式关联、工具来源检查
  → 事务外：需要时调用远端 authorize_reuse
  → 短事务：等待后重新检查本地权限
  → 返回可使用的记录
```

没有远端等待时直接返回，不额外重复整个过程。授权阶段查询工具执行来源，不生成 HumanMessage、AIMessage 或工具正文 JSON。

### 6.2 先找边界，再读剩余模型步骤

`latest_context()` 沿最近任务向前查找已提交的有效摘要。边界示例：

```json
{
  "kind": "compact",
  "summary": "已确认总体异常，尚需调查分组……",
  "through": {"task_id": "T1", "step": 2},
  "tokens": 420,
  "elapsed": 1.2
}
```

这表示 T1 的第 2 组交互及之前已经被摘要覆盖，不是“删除前两条消息”。`history_messages()` 跳过更早任务，并排除该任务已覆盖的 `model-i`、`read-i` 查询。

### 6.3 历史请求与结果成对提供

历史消息在逻辑上是：

```text
HumanMessage：旧任务是什么
AIMessage：当时请求调用哪个工具、参数是什么
ToolMessage：当时可靠保存的结果是什么
AIMessage：当时最终返回什么
```

两个角色不是重复：一个表示请求，一个表示返回。历史读取只构造消息，不调用旧工具。预算结束时最后一条尚未执行的工具请求不会被当成新任务的待执行命令。

## 7. 这次压缩改动到底加在哪里

### 7.1 固定材料与可压缩交互分开

`execute_task()` 将系统规则、当前任务、方法材料保存在 `fixed`，把历史及后续模型工具交互保存在 `dialogue`。实际消息组装是：

```python
messages = [fixed[0], *dialogue, fixed[1]]
```

压缩只处理 `dialogue`，不会把当前任务和方法正文一起交给摘要替换。方法正文仍按 `(name, resource, digest)` 去重；当前任务用 `method_refs` 明确指定采用哪些版本。

### 7.2 两种预算分开计算

实际代码：

```python
remaining = definition.max_tokens - tokens
input_limit = min(24000, remaining - output_limit)
```

`24000` 是当前单次输入上限；`definition.max_tokens` 是整项任务累计额度。压缩可以缩短输入，但不会把累计消耗清零。当前任务本身放不下时结束为 PARTIAL，而不是删掉任务要求。

### 7.3 先移出旧正文，不调用模型

`project_context()` 复用 `project_read_messages()`：较早、携带真实 execution_id 的正文可以被省略，最近一组读取保留。省略后留下执行定位及通过 `read_execution_result` 补读的说明。

完整结果仍在账本中。省略说明不能让模型误以为没有查询结果，更不能指示它重新执行可能有副作用的业务工具。

### 7.4 仍超限才生成摘要

`compression_prefix()` 在完整交互之间切分：返回旧区间 `prefix`、保留区间 `tail` 和精确 `boundary`。它还限制摘要模型自身的输入大小，避免将一个已经超长的请求原样交给另一个模型。

`summarize_context()` 复用聊天的 `SUMMARY_PROMPT`、`ConversationSummaryDraft` 和预算检查；只传入选中的旧消息，不传完整可信 Runtime。

摘要必须完整、结构合法、长度合规且有压缩收益。已知无效响应保存失败原因及用量，不推进边界。网络断开等未知外部结果仍受原阶段恢复策略约束。

源码：[上下文投影和摘要](../backend/src/risk_platform/workflow/subagent_context.py)、[公共预算处理](../backend/src/risk_platform/core/token_budget.py)。

## 8. 为什么摘要要先落库

实际调用节选：

```python
context = await phase_execution.context_phase(
    lambda: compact(prefix, tail, boundary),
    sessions=sessions, call=call, task=task,
    step_id=f"compact-{index}-{compactions}",
    model_name=model_name, prompt_digest=protocol,
    execution_refs=[r.execution_id for r in historical + results],
)
```

只有可靠返回后才替换模型输入：

```python
dialogue = [summary_message(context), *tail]
```

`context_phase()` 构造 `AGENT_CONTEXT` 操作和 `AgentArtifact(context=...)`，随后调用原有 `_phase()`。没有新增表，也没有另做一套事务执行器。

```text
事务一：鉴权、运行权检查、查已选产物
事务二：提交本次 STARTED
事务外：真正调用摘要模型或读取材料
事务三：重新检查权限与运行权，提交产物并固定选择
返回后：切换内存中的摘要与边界
```

如果在事务三提交后、内存切换前退出，恢复会读到同一个阶段产物，不需要重新摘要。若外部模型调用结束但结果尚未可靠提交，则不能凭猜测声称成功。

源码：[阶段执行](../backend/src/risk_platform/workflow/phase_execution.py)。

## 9. 补读是查询记录，不是重跑工具

`execute_task()` 将已有 `read_execution_result` 工具声明加入绑定。模型提出补读后，程序先验证参数，再从当前任务及授权续接链的结果集合中定位：

```python
read_request = ExecutionReadRequest.model_validate(selected["args"])
result = next(r for r in historical + results
    if r.execution_id == read_request.execution_id)
```

即使模型知道另一个案件的执行 ID，也不能通过这个范围查到它。随后进行必要的远端授权与本地结果授权，用 `result_page()` 按完整结果项分页。补读产物先通过 `context_phase()` 提交，再包装成与请求 ID 配对的 ToolMessage。

补读占用工具次数和时间额度；它的正文在后续模型请求中占用输入 token。代码中读取产物的 `tokens=0` 表示这次程序读记录没有调用模型，不表示正文不消耗上下文空间。

`visible_sources()` 从实际保留的 ToolMessage 正文重新得到可引用项：

```python
shown = {"E1": {"P1", "P2"}}
```

模型只收到 P1、P2，就不能引用未展示的 P3。摘要提到某个来源 ID 只提供定位线索，不恢复该来源的正文引用权。

## 10. 中断恢复和新任务续接的不同路径

| 场景 | 处理 |
|---|---|
| 模型响应已提交，工具尚未执行 | 复用模型响应；是否执行该工具仍走当前正式步骤与权限检查 |
| 工具结果已提交，任务结果尚未提交 | 复用正式工具结果，不重跑业务工具 |
| 工具外部执行结果未知 | 进入原 UNCERTAIN 核实或显式恢复策略 |
| 任务已提交 PARTIAL，出现新要求 | 接受新任务，延续 agent_id，关联旧结果 |
| 等待审批 | 恢复原动作审批流程，不能用新任务指引替代批准 |
| 用户已取消案件委派 | 当前实现拒绝自动续接；没有独立子 Agent 取消后重启 API |

旧结果证明的是旧时间点的查询。读取历史定义可以避免无意义重复，但指标查询仍需校验定义版本、模型和统计窗口；需要最新事实时必须发起新查询。

新任务使用自己的步骤身份和额度，例如：

```text
A1 / T1 / model-0、tool-0、result
A1 / T2 / model-0、read-0、tool-1、result
```

步骤序号在新任务中重新开始，不会覆盖 T1。

## 11. 服务端仍报输入超长怎么办

当前只识别明确的 `BadRequestError.code == "context_length_exceeded"`。它允许对当前模型调用做一次更紧凑的组装和重试，不重跑已执行工具；整项任务最多两次摘要。

补救摘要先保存为 `overflow-i`。成功响应的元数据只保存 `agent_context_step` 定位，不复制摘要及用量。`model_phase()` 从同一已提交产物返回上下文，成功与已知超限都由调用方统一记账，并按保存的边界切换视图；不再使用 `overflow_accounted` 或由执行器自行联表补齐状态。

没有可压缩完整交互、摘要无效或补救后仍超限时，保存明确的预算失败原因并返回 PARTIAL。它与外部执行情况未知的 UNCERTAIN 不同。任务结果保存前再发生中断时，还要恢复此前摘要的实际消耗，不能因为重启漏算预算。

## 12. 实际踩过的坑

### 12.1 授权检查顺手重建全部历史

旧逻辑只想确认“能否读取”，却同时生成消息、投影正文、序列化 JSON，最后把返回值丢弃。后来只搬走消息生成，仍加载了不需要的旧模型响应，并没有真正缩小查询。

现在授权只读取正式关联和需要校验的工具来源；模型步骤留到执行入口。跨事务、远端等待后的重新鉴权保留，同一连续步骤无必要的重复处理删除。

### 12.2 为生成目录遍历整条链

目录只需要当前结果对应的任务，却通过 `history_chain()` 加载了全部前序。链越长，规划前的查询越多。

现在目录直接查询当前正式结果与任务；选中后才进行完整链校验。不能把“给模型提供选项”和“正式接受某个选项”当成同一工作量。

### 12.3 同一个结论发给模型两遍

旧逻辑先加入原最终回答，再追加内容相同的 AgentResult。分别存储两者有意义，不等于两者都要完整发给模型。

现在有最终模型回答时保留该回答；系统因预算结束、没有最终回答时，才补充正式任务结果。如果摘要刚好覆盖末次模型步骤，只查询该步骤是否为最终回答这一布尔值，不重新加载正文，也不再把已覆盖结论追加回来。原始账本不删除。

### 12.4 方法正文去重了，却没说明本次用哪一版

合并历史和当前方法正文后，如果同时出现 v1、v2，单靠“正文只出现一次”仍不能表达任务采用关系。

现在各任务提供自己的 `method_refs`，正文按资源和 digest 去重。v1、v2 只是讲解用的名字，真实内容身份由 digest 表示。

### 12.5 投影正文一次，为引用校验再投影一次

一处生成模型工具消息，另一处为了得到引用 ID，重复运行 `project_tool_results()`。两处规则后来可能不一致。

现在历史正文和初始引用范围来自同一次投影；压缩后再从实际保留消息计算引用范围，不重新投影原始结果。这里重新解析消息是因为实际视图已经变化，不是重复做结果选择。

### 12.6 历史定义恢复了，工具却把它过滤掉

执行器传入了历史与当前结果，指标工具仍只接受当前 task_id 的定义，导致子 Agent 不得不重读。

现在允许使用经过续接链授权的历史口径，同时保留精确版本、模型和窗口校验。历史可用不代表历史数据自动变成当前事实。

### 12.7 只测“没有调用消息生成函数”

这样的测试能证明没生成消息，却不能证明没查询旧模型正文。后来增加数据库加载观察，检查被覆盖的模型结果行是否真的没有被加载。

测试要对应实际不变量：权限查询读了什么、模型实际看见什么、哪些来源允许引用，而不只禁止调用某个函数名。

### 12.8 隔离 schema 不等于隔离所有数据库锁

本次曾并发运行两个 PostgreSQL 测试进程。虽然各自使用不同 schema，但案件锁使用数据库级 advisory lock，同名案件可能互相阻塞。

问题在测试资源安排，不应因此放宽生产锁。相关数据库验收改为顺序执行；更强的测试隔离可以使用不同数据库或不同正式身份。

这些问题共同说明：应沿“查询 → 授权 → 投影 → 发送 → 引用 → 恢复”检查完整生命周期，不能只逐个函数证明局部可运行。

## 13. 验收入口与当前限制

| 测试文件 | 主要核对内容 |
|---|---|
| [test_subagent_resume_postgres.py](../backend/tests/workflow/test_subagent_resume_postgres.py) | 两类执行者续接、拒绝非法来源、并发分叉、历史口径复用、方法版本 |
| [test_subagent_history.py](../backend/tests/agents/test_subagent_history.py) | 回答不重复、一次投影产生消息与引用范围、远端等待后撤权 |
| [test_subagent_context.py](../backend/tests/agents/test_subagent_context.py) | 旧正文投影、配对边界、无效摘要不推进边界 |
| [test_subagent_context_postgres.py](../backend/tests/workflow/test_subagent_context_postgres.py) | 摘要提交后中断、继承摘要时不读覆盖模型正文、补读不重跑、超限补救及用量恢复 |
| [test_subagent_execution_postgres.py](../backend/tests/workflow/test_subagent_execution_postgres.py) | 原多步工具执行与中断恢复 |

已有定向单元与隔离 PostgreSQL 验证，不代表真实模型的摘要准确性、任务选择质量或外部 MCP 稳定性已经全部验收。本文整理阶段只核对源码和文档，不重新运行业务测试。

当前没有实现子 Agent 并行调度、任意运行中通信、嵌套 Agent 或按子 Agent 类型积累长期记忆。压缩保留结构与来源约束，也不能保证自然语言摘要完全无损。

## 14. 迁移与代码阅读顺序

0030 增加稳定实例和前序结果关联；[0031](../backend/alembic/versions/20261129_0031_subagent_context.py) 扩展现有阶段账本的上下文产物。当前共享 AgentArtifact 是 v5，历史数据库原文保留，但新读取器不恢复旧 v4 产物；影响不应只理解为新增摘要记录。上线前应检查仍需恢复的旧运行，不能把“不加兼容代码”等同于“历史运行不受影响”。迁移尚未在开发库应用。

建议按这个顺序阅读源码：

1. `agents/investigation.py:initial_planning_request()`、`initial_plan()`：模型看到哪些选项，如何解析为精确来源。
2. `workflow/subagent_history.py:validate_resume()`：什么实例允许继续，如何防分叉。
3. `agents/subagents.py:execute_task()`：正常执行主线、恢复历史与预算处理。
4. `workflow/subagent_history.py:latest_context()`、`history_messages()`：哪些历史实际发给模型。
5. `workflow/subagent_context.py`：投影、切分、摘要与引用范围。
6. `workflow/phase_execution.py:context_phase()`、`_phase()`：提交前后中断时发生什么。

阅读时始终把两个问题分开：数据库保存了哪些不可变事实，这一次模型实际看到了哪些内容。
