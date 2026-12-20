# 信贷风控模型异常调查与闭环处置系统
## 技术开发框架文档 V1.3

**适用项目：** 信贷风控模型智能监测与自主迭代平台  
**文档定位：** 系统总体框架基线  
**版本：** V1.3
**日期：** 2026-10-13

> **核心原则：先规划、后执行；先观察、后重规划；先证据、后根因；先门禁、后处置。**
>
> 系统采用 **Plan-and-Execute + ReAct-style Replanning** 的调查模式。  
> RAG、事实检索和证据计算只是任务执行能力，不承担工作流编排职责；  
> Policy Gate 负责确定性根因判定；处置阶段采用 **Plan → Gate → Execute → Validate**，不允许自由 ReAct。

# 目录

1. 系统目标
2. 总体设计思想
3. 总体架构
4. Investigation Agent
5. Initial Planning
6. Investigation Task 与 Capability
7. Task Execution
8. Observation 与 Investigation State
9. Replanning
10. Evidence Qualification 与 Evidence Store
11. Policy Gate 与根因判定
12. 处置与验证闭环
13. 知识库设计
14. LangGraph 状态与核心数据对象
15. V1 开发边界与扩展接口

# 1. 系统目标

本系统用于处理信贷风控模型运行过程中的性能异常、数据异常、特征漂移、客群变化、版本异常等问题，形成从异常触发、调查规划、任务执行、观察结果、动态重规划、证据确认、根因判定，到处置、验证、发布、观察和知识沉淀的闭环。

V1 重点建立稳定的系统骨架，而不是一次性实现复杂多 Agent 架构。

系统首先解决：

- 如何把“为什么异常”拆成可执行调查任务；
- 如何调用知识、事实和计算工具完成任务；
- 如何根据工具返回结果动态调整后续调查；
- 如何区分“观察结果”和“可正式用于根因判定的证据”；
- 如何在根因确认后进入受控处置流程；
- 如何为后续子 Agent、专业调查模块和知识图谱预留接口。

# 2. 总体设计思想

调查阶段采用：

```text
Initial Planning
      ↓
Task Execution
      ↓
Observation
      ↓
Investigation State Update
      ↓
Replanning
      ↓
继续调查 / 调查充分
```

其中 `Observation → Replanning` 体现 ReAct 思想：

```text
Reason
  ↓
Act
  ↓
Observe
  ↓
Reason Again
```

但系统不是纯 ReAct，而是：

> **先形成初始计划，再根据执行结果进行有限、受控的 Replanning。**

因此采用：

> **Plan-and-Execute + ReAct-style Replanning**

处置阶段不允许自由 ReAct，而采用：

```text
Root Cause
   ↓
Remediation Plan
   ↓
Policy / Permission / Approval
   ↓
Execute
   ↓
Validate
```

# 3. 总体架构

```text
                 Monitoring / User Request
                         │
                         ▼
                    LangGraph
                         │
                         ▼
                Investigation Agent
                         │
                  Initial Planning
                         │
                         ▼
                 Investigation Plan
                         │
                         ▼
                    Task Execution
                         │
        ┌────────────────┼────────────────┐
        ▼                ▼                ▼
   Knowledge          Fact          Evidence Tools
   Retrieval         Retrieval
        │                │                │
        ▼                ▼                ▼
  KnowledgeHit       FactResult    ComputationResult
        │                │                │
        └────────────────┼────────────────┘
                         ▼
                    Observation
                         │
                         ▼
               Investigation State
                         │
                         ▼
                    Replanning
                         │
                ┌────────┴────────┐
                │                 │
             继续调查          调查充分
                │                 │
                ▼                 ▼
          新一轮 Tasks      Evidence Qualification
                                  │
                                  ▼
                             Evidence Store
                                  │
                                  ▼
                              Policy Gate
                                  │
                    SUPPORTED / REJECTED /
                       INCONCLUSIVE
                                  │
                           SUPPORTED Root Cause
                                  │
                                  ▼
                         Remediation Planning
                                  │
                                  ▼
                  Policy / Permission / Approval
                                  │
                                  ▼
                            Action Executor
                                  │
                                  ▼
                        Independent Validation
                                  │
                                  ▼
                    Release / Observe / Rollback
                                  │
                                  ▼
                            Knowledge Update
```

上图的三类 Capability 表示完整调查循环的执行能力，不表示 Initial Planning 会同时生成
三类任务。第一轮只进入 Knowledge Retrieval；Fact Retrieval 与 Evidence Computation 必须由
取得 Observation 后的 Replanning 规划。

# 4. Investigation Agent

V1 不强制采用多 Agent。

系统只保留一个核心智能角色：

> **Investigation Agent**

其职责为：

- 根据用户请求或监控告警生成第一轮知识检索计划；
- 在获得 Observation 后形成和维护候选 Hypothesis；
- 根据 Investigation State 选择后续调查方向并进行 Replanning；
- 判断是否还需要继续调查；
- 在调查结束时提交给 Policy Gate，而不是自行确认根因。

Initial Planning 与 Replanning 的职责不同：

- Initial Planning 只定义第一轮需要获取哪些历史知识，不产生 Hypothesis；
- Replanning 才能根据已经取得的 Observation 形成 Hypothesis，并规划事实检索或证据计算。

Investigation Agent 不负责：

- 直接计算 KS、PSI；
- 直接访问生产数据库；
- 直接执行 SQL / Shell；
- 直接修改模型、特征或线上配置；
- 自行决定最终 `SUPPORTED`；
- 绕过 Policy Gate。

V1 暂不拆分 Knowledge Agent、Fact Agent、Data Agent、Feature Agent 等子 Agent。

只有当某个能力自身形成独立目标、独立状态和多步规划需求时，才考虑升级为子 Agent。

# 5. Initial Planning

调查开始后，Investigation Agent 首先生成 `InvestigationPlan`。当前输入由
`InitialPlanningInput` 统一承载，来源必须且只能有一个：

```text
InitialPlanningInput
├── user_query?              ─┐
├── monitoring_alert?        ─┴─ XOR
└── available_capabilities[]
```

用户请求的最小结构为：

```text
UserQuery
├── query
├── model_id?
└── time_window?
```

监控告警的最小结构为：

```text
MonitoringAlert
├── alert_id
├── model_id
├── metric
├── symptom
├── window_start
├── window_end
├── current_value
├── reference_value
└── triggered_at
```

Initial Planning 输出的正式业务对象为：

```text
InvestigationPlan
├── goal
└── tasks[]
```

第一轮任务全部为 `KNOWLEDGE_RETRIEVAL`，用于获取形成后续判断所需的历史背景。例如：

```text
Goal:
建立 credit_v3 KS 下降异常的初始调查背景

Tasks:
T1 搜索历史类似 KS 下降案例及调查过程
T2 获取 credit_v3 的模型背景、已知限制和历史问题
```

LLM 输出不得直接反序列化为正式 `InvestigationTask`。Agent 内部使用严格的 Draft Schema：

```text
_InitialPlanDraft
├── goal
└── tasks[]
    ├── objective
    └── expected_result
```

Draft 禁止额外字段。系统将 Draft 转换为正式任务，并负责设置：

```text
task_id = UUID
capability = KNOWLEDGE_RETRIEVAL
status = PENDING
```

因此 Initial Planning 只负责：

> **定义第一轮需要获取什么历史知识。**

不直接给出根因、Hypothesis、事实判断或计算结果。

# 6. Investigation Task 与 Capability

每个调查任务统一表示为：

```text
InvestigationTask
├── task_id
├── objective
├── capability
├── expected_result
└── status
```

其中 Agent 规划 `objective` 与 `expected_result`；`task_id`、`capability` 和 `status`
由系统在 Draft 转正式任务时设置。当前未确认 `candidate_tools`、`depends_on`、`priority`
等字段，不进入当前契约。

V1 任务可选择三类执行能力。

阶段约束：

- Initial Planning 只生成 `KNOWLEDGE_RETRIEVAL`；
- Replanning 在已有 Observation 后，才可以规划 `FACT_RETRIEVAL` 或 `COMPUTATION`；
- Capability 是任务执行语义，不代表独立子 Agent。

## 6.1 Knowledge Retrieval

用于回答：

> 历史上知道什么？

典型场景：

- 搜索历史故障 Case；
- 查找类似异常；
- 获取模型开发背景；
- 获取已知局限；
- 获取历史调查经验。

统一入口：

```text
knowledge_search(query, filters, top_k)
```

输出：

```text
KnowledgeHit[]
```

## 6.2 Fact Retrieval

用于回答：

> 系统已经知道的确定事实是什么？

典型场景：

- 模型版本；
- 模型适用范围；
- 已登记变更；
- 文档明确章节；
- 已持久化的监控结果；
- 发布记录。

典型工具：

```text
get_model_metadata()
get_document_section()
get_change_record()
get_metric_snapshot()
```

原则：

> 已经存在答案 → Retrieve。

## 6.3 Evidence Computation

用于回答：

> 需要基于当前数据重新计算什么，才能验证 Hypothesis？

典型工具：

```text
check_label_maturity()
compute_model_ks()
compute_auc()
compute_feature_psi()
compare_channel_mix()
compute_segment_performance()
check_missing_rate()
check_feature_coverage()
compare_score_distribution()
```

原则：

> 需要基于当前数据推导新的事实 → Compute。

# 7. Task Execution

Investigation Agent 不直接访问底层系统。

Stage 7A 提供 Execution Contracts + Knowledge Tool Adapter：校验候选知识请求、
施加可信范围、检查权限、调用已有 Retrieval/Context Resolution，并返回结构化执行事实。
Stage 7B 已将首轮知识任务顺序接入 LangGraph：Investigation Agent 明确执行 Query
Formulation，将 objective 转成 candidate request 后交给 7A，不直接把目标当作 query。
每个 task_id 对应一条 TaskExecutionResult，写入 State；零命中成功仍映射任务 COMPLETED，
FAILED/REJECTED 映射任务 FAILED，具体原因保留在结构化结果中。
可信 context/authorize 由可信应用按次通过 ainvoke(context=...) 注入，不放入模型可写 State 或永久绑定在图上。
Stage 7C 已接入结构化 Observation 与确定性执行/来源引用校验。
Stage 8A 已实现独立的 PostgreSQL 调查执行账本：稳定身份、canonical digest、不可变计划/结果与尝试历史。
8A / 8B 已 review SEALED，P1=0。8B 实现 per-run 身份/读与继续分权、canonical 调查 scope 绑定及尝试级 actor 审计。
Operation v1 与 Runtime Context 的耦合通过 v2 业务输入及显式兼容投影处理，原摘要与历史不改写。
P2-4/5/9 已解决；保留 P2-10（旧应用写入不兼容 0005）与 P2-11（8C 历史复用权限组合）。
Stage 8C 已新增从 Accepted Plan 开始的首轮恢复入口：PG checkpoint、phase 账本复用、显式恢复策略与代次 fencing，待 review。
Stage 8D-1 将 topology 收敛到 graph.py：prepare_plan → task_execution → observation → replanning。
Stage 8D-2 将任务循环与 Observation 入口收敛到 nodes.py；可信 Runtime 注入 direct 或 ledger phase executor。
Stage 8D-3 将图与持久化入口的调用上下文统一为 InvestigationInvocation，删除裸 Runtime 自动包装。
FirstRoundRecovery.ainvoke 同时支持 Accepted Plan 的首次持久化执行与恢复，无 Fresh/Resume 模式开关；内部 claim 由入口生成。
持久化首次执行与恢复共用 ledger executor；知识任务只能在正式接受计划后执行。
当前正式调查入口仅保留 FirstRoundRecovery.ainvoke，非持久化 graph invocation 和 direct_phase 已删除。
build_investigation_graph 只负责 runner 内部构图，要求数据库会话、checkpointer 与有效 claim。
prepare_plan 在图内加载已有 AcceptedPlan，或调用 Agent 生成候选、确定性校验、持久化候选后正式接受。
新调查调用 runner.ainvoke(context=...) 无需 plan_id；案件与轮次须先入账，规划日志按案件/轮次建立稳定身份。
新增 0007 规划输入/尝试/接受来源表；AcceptedPlan、接受来源与正式 Run 在同一事务提交，旧账本历史不改写。
普通/恢复模式只由每次调用的可信 Runtime 决定；共享 InvestigationState，恢复机制不再创建第二张图。
恢复检查点保持 v2，旧 v1 明确拒绝且需显式迁移。
尚未实现多轮 Replanning、通用 Capability Router/Tool Registry 或恢复 Web API。
以下工具注册流程是后续目标边界，不能视为现阶段已经全部实现。

后续按小步推进：
Stage 8 持久化/恢复/幂等；Stage 9 多轮重规划。7B 前的语义修复已移除
`investigation_complete`：本轮骨架退出使用 `round_complete=True`，案件保持
`investigation_status=OPEN`。7B 的轮次结束也不表示每个任务成功或案件调查完成。
详见 [Stage 7A 执行边界](runbooks/knowledge-execution.md) 与
[Stage 7B 首轮执行](runbooks/first-round-knowledge-execution.md)。
Stage 8A 的 schema、事务与验收见[调查执行账本](runbooks/investigation-ledger.md)。
Stage 8B 的调用、权限和兼容边界见[每次运行的可信上下文](runbooks/investigation-runtime.md)。
Stage 8C 的支持范围、事务与故障验收见[首轮崩溃恢复](runbooks/first-round-recovery.md)。

Task Execution 通过 Tool Registry 执行。

流程：

```text
InvestigationTask
      ↓
Capability Router
      ↓
Tool Registry
      ↓
Schema Validation
      ↓
Permission Check
      ↓
Tool Execute
      ↓
Tool Result
```

Tool 必须声明：

```text
tool_name
capability
input_schema
output_schema
permission_level
timeout
idempotency
audit_tags
```

V1 不允许 Agent 自由拼接 SQL、Shell 或任意代码。

# 8. Observation 与 Investigation State

Task Execution 后的结果不统一直接叫 Evidence。

Stage 7C 的 `observation` 已实现：先确定性检查本轮任务与执行结果一一关联，再由同一个
Investigation Agent 解释真实知识，最后核对 execution/context/Child 来源和原文引句。
始终保持工具原始结果、Observation 与正式 Evidence 三种语义分离。

不同能力输出保持不同语义：

```text
Knowledge Retrieval
→ KnowledgeHit

Fact Retrieval
→ FactResult

Evidence Computation
→ ComputationResult
```

这些结果统一进入：

> **Observation**

Observation 表示：

> **本轮工具执行后系统观察到了什么。**

当前首轮知识 Observation 结构为：

```text
Observation
├── observation_id
├── execution_refs[]
├── execution_summaries[]（系统生成）
├── findings[]（statement / execution_refs / sources / limitation）
├── knowledge_gaps[]
├── next_step_suggestions[]
├── narrative
├── created_at
├── knowledge_scope = HISTORICAL_KNOWLEDGE_ONLY
├── status = SUCCEEDED / INCONCLUSIVE
└── error?
```

来源链为 finding → execution_id → context_id → supporting Child → document_id/version/chunk_id。
模型不提供可信 observation_id、状态、执行摘要或案件结论字段；系统固定历史知识解释边界。
SUCCEEDED 仅表示解释流程与机械校验完成，不代表事实语义已人工确认，更不代表根因 SUPPORTED。
零知识时不调用模型，模型失败/超时/引用非法时明确 INCONCLUSIVE，并丢弃全部模型发现与建议。
引用可核验不等于自然语言蕴含已被证明，解释语义质量需独立评测。
详见 [Stage 7C Structured Observation](runbooks/structured-observation.md)。

当前 V0 已实现的最小 `InvestigationState` 为：

```text
InvestigationState
├── planning_input
├── investigation_plan?
├── task_execution_results?
├── observation?
├── round_complete?
└── investigation_status? = OPEN
```

后续实现 Task Execution、Observation 和 Replanning 时，再依据已经确认的跨节点数据扩展
State；Graph 节点阶段不重复保存为 State 字段。

`round_complete` 只表示当前图轮次结束，不表示案件调查完成或所有任务成功。
Initial Planning 会重置该标记和本轮执行结果；7B 顺序执行知识任务并更新任务状态，
Observation 已实现结构化解释与机械引用校验；Replanning 仍为 placeholder，尚未产生后续计划。
本次图调用进入 END 后案件仍 OPEN，没有新增案件关闭、恢复或多轮执行能力。

# 9. Replanning

Replanning 是本系统使用 ReAct 思想的核心位置。

当前代码中的 `replanning` 仍是结束 V0 骨架的 placeholder。目标流程中，第一次 Replanning
发生在知识检索 Observation 产生之后；Hypothesis 从这里开始形成，而不是由 Initial Planning
预先生成。

它的输入不是单独的 Evidence，而是完整：

> **Investigation State**

包括：

- 当前 Plan；
- 已有 Hypothesis（第一轮 Replanning 前可以为空）；
- KnowledgeHit；
- FactResult；
- ComputationResult；
- 已完成任务；
- 未完成任务；
- Tool Failure；
- 当前成本和轮次。

Replanning 可以：

- 根据 KnowledgeHit 或其他 Observation 形成 Hypothesis；
- 调整已有 Hypothesis 的调查顺序；
- 删除已被否决的方向；
- 增加新的 Hypothesis；
- 追加新的调查任务；
- 判断是否已有足够信息进入 Evidence Qualification；
- 判断是否需要人工接管。

示例：

```text
第一轮 Observation：

历史相似 Case 显示：KS 下降常与标签成熟度、客群迁移和版本变更有关
模型开发报告显示：credit_v3 对 Channel C 的稳定性有限

Replanning：

形成 H1：当前评估样本标签可能未成熟
形成 H2：近期客群结构可能发生变化
形成 H3：模型或特征版本可能发生变化

新增：
T3 检索当前模型与特征版本（FACT_RETRIEVAL）
T4 计算标签成熟状态（COMPUTATION）
T5 比较渠道与客群结构（COMPUTATION）
```

因此 Replanning 回答的是：

> **下一步还应该查什么？**

# 10. Evidence Qualification 与 Evidence Store

Observation 不等于 Evidence。

Evidence Qualification 用于判断：

> **哪些 Observation 可以正式用于支持或否决某个 Hypothesis。**

例如：

```text
KnowledgeHit:
历史 Case 中 Population Shift 曾导致 KS 下降
```

它适合：

```text
生成 / 提升 H3 Population Shift
```

但不能单独确认当前 Root Cause。

而：

```text
ComputationResult:
Channel C 12% → 37%
Channel C KS 0.34 → 0.20
```

可以转换为：

```text
Supporting Evidence
```

统一 Evidence 结构：

```text
EvidenceRecord
├── evidence_id
├── hypothesis_id
├── source_observation_id
├── evidence_type
├── direction
├── strength
├── result
├── source_refs[]
├── dataset_version
├── created_at
└── checksum
```

其中：

```text
direction =
SUPPORT
CONTRADICT
NEUTRAL
```

Evidence Store 只保存正式用于根因判断的结果。

# 11. Policy Gate 与根因判定

Policy Gate 不属于 Agent 可自由选择的 Capability。

它是 LangGraph 中的强制节点。

输入：

```text
Hypothesis
+
Qualified Evidence
+
Policy Rules
```

输出：

```text
SUPPORTED
REJECTED
INCONCLUSIVE
```

示例规则：

```text
IF label_maturity < threshold
THEN INCONCLUSIVE

IF sample_count < min_sample_size
THEN INCONCLUSIVE

IF required_supporting_evidence satisfied
AND no blocking contradiction
THEN SUPPORTED

IF decisive contradiction exists
THEN REJECTED
```

关键原则：

> Agent Reasoning ≠ Business Decision

Investigation Agent 可以认为“某个原因可能性很高”，但是否进入 `SUPPORTED` 必须由 Policy Gate 决定。

# 12. 处置与验证闭环

只有 `SUPPORTED Root Cause` 才能进入处置阶段。

处置阶段不采用自由 ReAct。

流程：

```text
SUPPORTED Root Cause
        ↓
Remediation Planning
        ↓
RemediationPlan
        ↓
Policy Gate
        ↓
Permission Check
        ↓
Human Approval（按风险）
        ↓
Action Executor
        ↓
Independent Validation
        ↓
Release / Observation
        ↓
Promote / Rollback
```

Action Tool 示例：

```text
rerun_etl_job()
backfill_data()
train_candidate_model()
deploy_feature_pipeline()
rollback_release()
start_gray_release()
promote_release()
```

所有状态变更动作必须具备：

```text
action_id
idempotency_key
precondition
permission_level
approval_required
rollback_handle
audit_record
```

# 13. 知识库设计

V1 只保留两类核心文档。

## 13.1 模型开发报告

主要回答：

- 模型是什么；
- 为什么开发；
- 使用什么数据；
- 特征如何构造；
- 模型结构是什么；
- 开发阶段表现如何；
- 适用范围和局限是什么。

## 13.2 模型故障 / 根因调查报告

主要回答：

- 出现过什么异常；
- 调查过哪些 Hypothesis；
- 哪些原因被否决；
- 使用了哪些证据；
- 最终根因是什么；
- 如何处置；
- 验证结果如何；
- 有哪些可复用经验。

V1 检索策略：

```text
Metadata Filter
+
Section-aware Chunking
+
Vector Retrieval
+
Full-text / Exact Lookup
```

暂不将 GraphRAG / Neo4j 作为前置依赖。

## 13.3 文档管理与版本发布（待实施设计）

文档新增/修改保存不可变版本；默认删除为逻辑撤回，历史来源不原地清除。
“已存档”“选中用于后续构建”“各 profile 实际 serving”必须分别表达。
当前 rebuild 仍读取 profile 全部持久化 Child，尚未实现只选择生效文档版本、
自动替代旧版或文档撤回上线，不能把版本共存描述为已具备完整 CRUD 生命周期。

后续用版本化来源 Manifest 统一 rebuild、计数、摘要、验收与激活，并以目录 revision
防止旧候选覆盖新选择；不在已验收集合中直接删除或替换片段。
详见 [文档增删改查与生命周期设计](knowledge-document-lifecycle-design.md)。
该文档是待 review 的实施方案，不表示已新增管理 API、数据库迁移或即时撤权机制。

# 14. LangGraph 状态与核心数据对象

## 14.1 推荐状态

```text
OPEN
  ↓
PLANNING
  ↓
INVESTIGATING
  ↓
REPLANNING
  ├──► INVESTIGATING
  └──► EVIDENCE_QUALIFYING
              ↓
          EVALUATING
      ┌───────┼────────┐
      ▼       ▼        ▼
 SUPPORTED REJECTED INCONCLUSIVE
      │                 │
      ▼                 ▼
REMEDIATION_PLAN    HUMAN_HANDOFF
      ↓
AWAITING_APPROVAL
      ↓
EXECUTING
      ↓
VALIDATING
      ↓
OBSERVING
   ┌────┴────┐
   ▼         ▼
 CLOSED   ROLLED_BACK
```

## 14.2 核心领域对象

```text
InvestigationContext
InvestigationPlan
InvestigationTask
Hypothesis
Observation
EvidenceRecord
PolicyDecision
RemediationPlan
ActionExecution
ValidationResult
KnowledgeDocument
```

这些对象构成系统稳定接口。

具体 Agent、RAG、Tool 和 Rule Engine 均依赖这些数据契约，而不是彼此直接耦合。

# 15. V1 开发边界与扩展接口

V1 优先实现：

1. LangGraph 主状态机；
2. Investigation Agent；
3. Initial Planning；
4. Task Execution；
5. 三类 Capability；
6. Tool Registry；
7. Observation；
8. Investigation State；
9. Replanning；
10. Evidence Qualification；
11. Evidence Store；
12. Policy Gate；
13. RemediationPlan；
14. Action Executor 抽象；
15. Validation 流程；
16. 两类知识文档摄入与 RAG；
17. checkpoint、interrupt、resume、audit。

V1 暂不优先实现：

- 多 Agent 协作框架；
- Knowledge Agent；
- Data Agent；
- Feature Agent；
- Validation Agent；
- GraphRAG / Neo4j；
- Agent 任意 SQL；
- Agent 任意代码执行；
- 无审批高风险生产变更。

# 16. 子 Agent 扩展接口

当前架构不依赖子 Agent，但为未来保留升级路径。

当某个能力满足以下条件时，可升级为 Sub-Agent：

```text
有独立目标
+
有独立状态
+
需要多步规划
+
需要调用多个 Tool
+
需要根据中间结果继续 Replanning
```

例如未来可能出现：

```text
Data Investigation Agent
Feature Investigation Agent
Knowledge Research Agent
Remediation Agent
```

升级后仍必须通过统一：

```text
InvestigationTask
Observation
EvidenceRecord
PolicyDecision
```

与主工作流协作。

因此系统是：

> **Agent-ready，但不是 Multi-Agent-first。**

# 17. 最终架构结论

V1 的核心不是 RAG，也不是多 Agent，而是：

> **Investigation Workflow**

整体逻辑为：

```text
Initial Planning
      ↓
Task Execution
      ↓
Observation
      ↓
Investigation State
      ↓
Replanning
      ↓
Evidence Qualification
      ↓
Policy Gate
      ↓
SUPPORTED Root Cause
      ↓
Remediation Plan
      ↓
Gate
      ↓
Execute
      ↓
Validate
```

其中：

- **RAG** 负责提供历史知识；
- **Fact Retrieval** 负责提供确定事实；
- **Evidence Tools** 负责计算当前调查结果；
- **Observation** 负责承接所有工具输出；
- **Replanning** 负责决定下一步查什么；
- **Evidence Qualification** 负责判断哪些 Observation 可用于根因判定；
- **Policy Gate** 负责确定性确认或否决根因；
- **Action Executor** 负责受控执行处置；
- **Validation** 负责验证修复效果。

这套结构是后续所有 Agent、Tool、Knowledge、Rule 和 Action 模块设计的总体基线。


## 可信执行环境与工具绑定的职责分离

`InvestigationRuntimeContext` 只保存 canonical Investigation/Round、actor_id、资源授权函数、
运行 timeout_seconds 和不可变工具绑定元组。它不依赖 KnowledgeExecutionContext 或知识 profile。
`check_runtime()` 核对当前案件和 READ/CONTINUE 权限；工具绑定自行验证 actor/资源归属。

当前唯一生产工具绑定是 `workflow/knowledge_tool.py::KnowledgeSearchTool`，承载知识专用
scope/index_profile/max_top_k/工具超时、独立知识授权和无模型范围显式许可。
请求仍经过 Query Formulation → KnowledgeSearchToolRequest → 7A execute_knowledge_search；
知识工具绑定不是模型可声明的能力。工具只能由可信应用显式安装，缺少绑定直接失败。
不增加 Factory/动态插件加载/第二套编排器。后续工具需要独立请求、授权、执行适配和测试，
不能仅向元组塞一个名字就获得可执行能力。

首次执行与恢复继续走同一持久化 runner，历史 FirstRoundSpec、业务摘要、Attempt 归因
和数据库 schema 不变。现有首轮 runner 仍只支持知识任务；通用 Runtime 不代表已实现其他工具。
完整设计与接入示例见 可信环境与知识工具。


## 最小原生工具选择接入

知识任务的 Query Formulation 使用单次原生 function calling，在静态白名单中选择 knowledge_search
并生成专用参数。execution/tools.py 保存声明与 handler 映射，实际执行复用 7A。
只接受一次调用，不增加图节点、模型调用次数或自由 ReAct 工具循环；当前只有一个工具。
工具声明和协议参数参与查询调用摘要，旧摘要运行不自动迁移。
详见 工具注册与模型选择。


## 通用任务入口的工具上下文隔离

execute_node/task_execution 只接收 InvestigationRuntimeContext，不预取知识执行配置。
工具列表按注册、任务 capability、本次可信绑定取交集；模型选择后的 ToolCall 保留工具名，
由所选 handler 取得专用上下文和授权。通用资源 _authorize 不再隐式要求知识工具。
现有持久化规格仍明确只支持知识阶段，其他工具名不能写入旧知识载荷。
见 通用任务执行边界。


## 工具运行依赖归属

知识检索的 session_factory、embedding_client、milvus_client 由 KnowledgeSearchTool 按次绑定，
所选知识 handler 自行读取。通用 task_execution/工具分派不透传知识客户端，
graph 和 FirstRoundRecovery 只保留账本用途的 session_factory。
引用不进入模型输入、State、checkpoint 或业务摘要，生命周期由应用管理。
详见 通用任务执行边界。

### Workflow 执行模块职责收敛

正式持久化执行入口命名为 `runner.InvestigationRunner`；图内计划准备在 `planning.py`，阶段入账协议在 `phase_execution.py`，运行占用和 generation 在 `run_guard.py`，检查点对账在 `checkpoints.py`。唯一 topology 仍在 `graph.py`，唯一业务阶段实现在 `nodes.py`。旧 `recovery.FirstRoundRecovery` 仅兼容导出同一个类。此次不改变数据库 schema、稳定身份、摘要或事务边界。详见 执行模块指南。

可信运行环境进一步统一为 `InvestigationInvocation.runtime`：`RunExecutionContext` 不再持有 context，规划、阶段事务与检查点校验显式接收 runtime；内部执行控制只保存规格、策略和 guard，包装层核对案件、轮次及运行身份。数据库与检查点协议不变。

通用运行控制进一步收敛为 `RunSpec + RecoveryPolicy + RunGuard`。知识 scope/profile/top_k 仅由工具绑定提供；旧 FirstRoundSpec 仅作为知识账本兼容格式。规划输入摘要与占用号只在图内 prepare_plan 阶段建立，Runner 不再创建规划日志或携带规划字段。稳定 plan_id 可以预留，但已接受计划仍不可覆盖。

### 运行身份与阶段协议最终分离

当前 `RunExecutionContext` 只包含 `identity / policy / guard`，旧 RunSpec 已移除。阶段模型与协议在对应 Operation 登记；已选历史按原协议复用，未登记的后续阶段可使用新配置，已开始且未提交的阶段不允许静默换协议。0008 迁移支持纯身份运行记录和独立规划输入 v2，v1 历史只读投影、原文与摘要不覆盖。以 执行模块指南 为当前边界说明。

### 旧运行与规划契约移除

已移除旧运行规格类、旧规划规格类及对应 v1 投影逻辑。运行身份与规划输入只支持 v2；遇到 v1 或未知版本明确拒绝，不解析为当前格式。迁移链、数据库历史记录及 Operation / Result 的既有版本协议不变。旧运行/规划数据不再支持自动恢复。


## 案件记忆模块审阅入口

案件记忆由已提交 Observation 确定性派生，单独保存不可变版本；规划与工具请求生成使用按阶段固定的上下文快照。完整设计、事务边界、测试入口和未来聊天/压缩/长期记忆治理边界见 [案件记忆设计](investigation-memory-design.md)。这不代表已实现自动多轮 Replanning、LLM 摘要或长期经验审批。


### 通用记忆与调查适配边界

MemoryItem / ContextEntry / AgentContext 已支持类型化调查和聊天来源；案件读取及持久化仍由专用适配完成。详见 [通用记忆解耦](generic-memory-refactor.md)。聊天存储和 API 尚未实现，跨会话/案件混装须等待明确的关联授权规则。


### 记忆结构简化

当前改为 MemoryScope、MemoryContent、MemoryRecord、AgentContext、ContextSnapshot 五类核心对象。分类正文用列表保存，来源集中到记忆记录，删除逐条 ContextEntry 包装。预算不足整条省略，恢复仍核验来源与原上下文。最新调用链、格式迁移与边界见 [记忆模块审阅指南](investigation-memory-design.md)。


## 告警与聊天应用入口

入口实现、调用链、授权配置和当前限制见 [入口审阅指南](entrypoints-guide.md)。两个调查触发入口共用唯一持久化 Runner；普通聊天不隐式启动调查。

## 调查 Agent 工作记忆与工具正文压缩（当前）

主调查 Agent 和执行子 Agent 分别通过 `planning_progress`、`task_progress` 提交分析和问题变更。组装下一次请求时，从本阶段已提交的模型交互重建 `working_memory`，只展示带来源的 `analyses` 和活跃的 `unresolved_questions`。没有记录时省略该字段。正式提交的任务结果独立校验。

压缩只移出早期可补读的工具正文，保留调用配对、执行状态和补读定位。工作记忆不复制工具数据，也不随补读删减。最新业务结果仍超出硬预算时按完整项分页。历史工具执行结果保留在账本，补读须重新核对权限，正式引用只允许使用当前可见的来源。调查流程不调用聊天摘要。详见[上下文管理](s-2026-11-25-context-memory-compaction.md)。

### Observation 跨任务与跨轮次核实

历史轮次通过 round_index 关联正式观察、任务状态与执行 ID。较早的观察压缩后仍保留执行摘要、调查陈述、未解决问题和异常信息。不同轮次可复用任务编号，因此定位历史任务必须同时提供轮次和任务编号。

历史执行仅限同一案件已接受的先前轮次。补读和正式提交时重新核对来源轮次的访问权与工具结果的读取权限。历史发现仅供定位，引用必须对应当前可见的原始结果项。历史执行不计入本轮新增执行。恢复到后续轮次的执行或观察阶段时，在运行权校验后为该轮绑定新的运行代次。

Observation 仍是一个独立节点。首轮按任务展示状态、发现、问题、停止原因和执行数量，按 findings[].sources 展开本轮已引用的结果项。正式 AgentResult 及全部执行记录保持不变。历史解释、任务陈述、目录和阶段性分析均不能替代本次可见的原始证据。

每次响应只接受一次工具调用。read_execution_result 指定 task_id 查看本轮任务的执行目录，同时指定 round_id 和 task_id 查看历史任务发现。单独指定 execution_id 分页取本轮或历史原始证据。允许同时提交 observation_progress，已校验的分析和活跃问题在下一次请求的 working_memory 中展示。缺少新数据时通过 submit_observation 提交 CONTINUE 及问题，由主图判断是否重规划。最多八次读取及一次最终提交，沿用节点总超时。模型输入上限 24,000 Tokens，输出 4,096，安全余量 1,024。优先移出可补读的旧交互正文，再精简较早的正式观察，必要时移出首轮证据正文。超限、非法引用或超时不产生成功结论。

部署前执行 Alembic 20261206_0037。OBSERVATION_MODEL 逐次保存工具调用响应，恢复时核对请求摘要并从正式结果重建补读页。未提交的外部模型请求仍按不确定尝试策略处理。OBSERVATION 仍为每计划唯一的正式观察。已完成记录无需改写，未完成的旧协议尝试不能与新版协议混用。

## 子 Agent 上下文压缩与补读（2026-11-29 历史方案，已被上述机制替代）

`agents/subagents.py:execute_task()` 在原工具循环内检查输入容量和任务累计额度。先复用 `project_read_messages()` 移出较早、可通过真实执行 ID 补读的工具正文，再通过聊天已有的摘要 Prompt 和返回协议总结较早完整交互；当前任务、方法正文及最近一组工具交互保留。摘要只提供工作线索，不授予证据引用权。

压缩和补读使用现有阶段账本的 `AGENT_CONTEXT` 操作，复用鉴权、运行代次和提交协议，不新增表或图节点。摘要与覆盖边界提交后才进入模型输入。新任务续接时先核验历史权限，再读取最近摘要，按任务及步骤边界查询未覆盖模型消息。`read_execution_result` 仅读取当前任务及授权续接链的不可变结果，按完整结果项分页，不重跑业务工具；允许引用的范围由实际发送的正文计算。

每项任务最多进行两次摘要；摘要和补读占用任务 token、工具调用或时间额度，不能重置预算。明确的 `context_length_exceeded` 仅补救一次；必要材料仍放不下时保存 `PARTIAL`。网络中断仍按原不确定尝试恢复协议处理。阶段产物升级为 v5，迁移 0031 保留历史数据库原文，但新执行器不恢复旧 v4 产物。此处不包括子 Agent 长期记忆、并行执行或运行中消息通信。

摘要切分按实际包装后的请求计算预算；补读同时受单次输入空间与任务累计额度限制。溢出响应只关联上下文步骤 ID，阶段适配层从已提交产物返回摘要和用量，由执行器统一切换视图并记账。分页范围错误单独分类，账本完整性与冲突错误向上传播。已经被摘要覆盖的最终回答不重新追加为任务结果。

复用摘要时，历史摘要耗时与本次实际模型请求耗时分别累计，不能相互抵扣。补读页面只投影一次，再按最终 ToolMessage 加入完整请求后的成本缩小完整结果项；后续页定位同步更新。同一次上下文授权复用已经核验的续接来源，不再次遍历历史链或重查相同结果；跨事务和远端等待后的检查仍重新执行。

## 子 Agent 并发与任务控制（2026-11-30）

现有 `task_execution` 节点按正式计划中的并发度执行独立任务，不增加图节点或调度服务。每项任务使用自己的模型消息和阶段事务；正式结果按计划顺序汇总后进入 Observation。任务失败或额度耗尽形成自己的 FAILED / PARTIAL；基础设施、权限或运行权错误阻止新步骤，等待在途调用结束后向上传播原错误。已批准的写操作在案件内串行执行。

`AcceptedPlan` v5 固定任务并发度与轮次 token 额度。服务端通过 `RISK_TASK_CONCURRENCY`（默认 2，范围 1–8）和 `RISK_ROUND_TOKEN_BUDGET`（默认 100000）配置；所有任务的获配额度之和不得超出轮次额度，不互相借用。已接受计划恢复时继续使用其固定额度，不受部署配置变更影响。

审批等待以任务为单位释放执行名额。其他已接受任务仍可执行；全部分支收拢后，由主图统一暂停，公开返回 `pending_actions` 列表。批准、拒绝、核实与实际执行仍使用原动作账本和运行代次护栏。不会因为队列重新投递或模型消息而获得批准。

任务控制接口：

- `GET /investigations/{case_id}/tasks`：读取正式任务的 PENDING、RUNNING、等待、STOP_REQUESTED 或已提交终态。
- `POST /investigations/{case_id}/plans/{plan_id}/tasks/{task_id}/cancel`：请求正文为 `{"reason":"停止原因"}`。核对发起人和当前继续权限，保存不可变控制事实；不强杀外部请求，保留返回结果，阻止下一步。未执行批准失效；不确定写操作仍须核实，不能假装没有生效。
- 同一路径的 `/continue`：请求正文为 `{"reason":"新的继续要求"}`。仅对已提交 CANCELLED 的任务生效，且原调查及回报须结束。新建正式轮次，经 Plan 再次接受后续接原实例；旧计划、取消结果和批准不变。

控制事实保存在 `investigation_task_controls`，执行状态仍从原阶段账本推导。聊天关联案件的继续授权与新后台委派同事务保存，Celery 只领取工作；新回报单独追加，聊天追问使用最新回报。迁移 0032 新增控制事实及继续委派关联，不增加运行时旧契约回退。旧计划和旧拓扑不能静默升级为当前执行协议。

本期不实现任务依赖图、动态转移额度、执行途中修改目标或自动补偿回滚。独立任务才能放入同轮；依赖前序结果的任务仍在后续正式轮次生成。

模型及摘要请求超时按任务局部失败结算：阶段记录 `AGENT_REQUEST_TIMEOUT`，该任务提交 PARTIAL，其他独立任务继续；恢复复用超时事实，不重复请求。业务工具的未知副作用仍按原核实机制处理。用户重新授权后，规划与轮次推进共同使用按新根轮次计算的剩余任务额度，历史任务只作为调查材料，不重复扣减新额度。

直接执行的只读工具被外层时间限制中止时，保存 `TOOL_REQUEST_TIMEOUT` 工具失败结果，再将当前任务结算为 PARTIAL；受控写工具不使用该结算方式，仍须核实是否生效。模型阶段统一返回响应、已提交上下文和失败原因；发生超时时也先读取已提交的补救摘要，累计其实际消耗后才生成任务结果。


## ChatAgent 本轮工具上下文整理（2026-12-01）

每次模型调用前及读取工具正文前，先计量固定消息、完整工具声明与本轮读取。优先投影可可靠补读的较早正文，保留最近读取配对、当前问题与系统规则；仍超预算时整理旧问答或摘要本轮较早的完整读取配对。工具返回按剩余空间分页，不强制预留固定正文大小。

原始配对仍写入 `chat_read_interactions`。新增 `chat_read_contexts` 仅保存本轮摘要、覆盖到的读取序号和已移出调用标识，按轮次追加不可变版本；整个视图满足预算并提交后才用于模型输入。它不能替代覆盖完整旧问答的会话摘要。重新组装时读取原始配对及已提交边界，不重跑业务工具；现有 STARTED 请求不会因此新增自动重试入口。

被移出的笔记正文携带轮次及读取序号，`read_chat_history` 可回查本轮已保存的笔记快照，保持原版本并检查当前权限；调查结果继续按不可变结果 ID 补读。当前可见的同一读取范围在本轮复用，不重复外部读取。使用本轮摘要时仍核验已覆盖来源的权限，远端等待后重新检查。

旧问答和本轮读取共用每请求最多 8 次摘要、48000 个估算 token 的摘要请求额度，以及原入口总超时。摘要请求按输入加完整输出预留扣减，失败不退还；这属于保守执行预算，实际消耗仍使用供应商 usage。摘要失败、提交失败、无压缩收益或必要输入仍过大时明确失败，不推进未提交边界。

迁移 0033 创建本轮读取视图表，不改变历史问答及原始工具记录；没有新增图节点、Manager 或旧接口回退。此变更不增加 ChatAgent 的供应商超限重试，也不改变子 Agent 的业务恢复语义。
