# ChatAgent 委派调查与后台回报：实现审阅说明

> 历史实现记录。当前启动与认证方式见 [README](../README.md#多用户-web-工作台)。

本次把确认接口中的同步调查改成后台委派。ChatAgent 仍负责用户对话，原 InvestigationRunner 和 LangGraph 仍负责调查。本次没有实现调查内部的多个子 Agent 并行。

## 参考 Claude Code 的哪些部分

[Claude Code 官方子 Agent 文档](https://code.claude.com/docs/en/sub-agents)描述了：主会话根据任务委派，子 Agent 使用自己的上下文、系统提示词和工具范围，完成后返回结果，从而隔离大量执行材料。

RiskMind 借鉴这个职责划分：聊天上下文不接收调查的全部搜索日志，调查结果通过正式材料回到原会话。这里的执行单元是已有调查工作流，并非复制 Claude Code 的子 Agent 运行时。下述数据库投递、租约、审批和事务机制均是本项目实现，不能归为 Claude Code 官方内部设计。

## 正常调用链

```text
POST /chat/messages
  → ChatAgent.decide：提出 start_investigation
  → 保存建议，等待用户确认

POST /chat/turns/{turn_id}/confirmation
  → confirm_entry：保存确认事实
  → execute_entry：检查聊天和案件权限
  → 创建稳定案件身份
  → 同一事务：领取入口动作、登记委派、保存“调查已接受”回答
  → 返回原会话和案件 ID

Celery Beat 每 5 秒扫描 PostgreSQL
  → 队列只发送 delegation_id
  → process_delegation：重新组合客户端与授权依赖
  → delegation.process：原子领取，启动续租
  → EntryServices._run_case
  → InvestigationRunner.ainvoke
  → 原来的调查主图

正式调查结束
  → 从选定的正式 ResultRow 提取 Observation、执行状态与来源 ID
  → 固定材料，工作转到 REPORT
  → 下一次投递调用 ChatAgent.explain_delegation
  → 同一事务：追加独立助手回报、工作转到 DONE
  → 原会话轮询读取
```

本次没有新增业务图节点。主图仍是仓库已有的 `prepare_plan → task_execution → observation`，继续调查时回到规划；仓库已有的 Skill 读取回边也未在本次重构。

接受动作的 SUCCEEDED 表示“后台工作已登记”，不表示调查已完成。案件仍可能 OPEN；正式 Observation 也不等于根因已经确认。

## 从哪里审阅

| 文件 | 主要审阅内容 |
|---|---|
| `backend/src/risk_platform/entrypoints.py` | `execute_entry` 的接受事务；`delegation_material` 的正式材料；回报读取、取消及追问授权 |
| `backend/src/risk_platform/conversations/delegation.py` | 两张表、领取、续租、运行和回报分离、失效工作者拒绝提交 |
| `backend/src/risk_platform/jobs/celery_app.py` | 队列只有 ID；扫描器补偿丢失投递，不保存案件状态 |
| `backend/src/risk_platform/conversations/agent.py` | `explain_delegation` 不绑定动作工具；追问可补读正式结果 |
| `backend/src/risk_platform/workflow/run_guard.py` | 后台领取检查接入现有运行护栏；取消只在步骤边界生效 |
| `backend/alembic/versions/20261126_0027_delegations.py` | 外键、唯一约束、固定材料与不可变回报 |
| `backend/tests/workflow/test_delegation_postgres.py` | 真实 PostgreSQL 和原 Runner 的行为验收 |

没有另建父 Agent 管理器、Recovery Graph 或第二套工具执行入口。执行和回报是投递工作不同阶段，不负责决定案件下一步任务。

## 数据归属

`chat_delegations` 关联已保存的入口决定，不重复保存用户、会话和案件身份。它管理投递阶段、领取代次、期限、取消请求、解释尝试和固定交付材料。案件计划、工具产物、推进和审批仍在原账本。

`chat_delegation_reports` 保存独立助手消息，关联委派与材料摘要。数据库禁止修改或删除；重复投递 DONE 工作不再生成回报。一次委派对应一次固定交付；本次不增加对已完成案件启动新调查版本的协议。

案件创建使用稳定身份及原有登记事务。若创建后接受事务失败，案件可能已存在，但后台工作和成功回答都不生效；重发原确认可核对并复用案件，不生成另一案件。没有旧同步调查的聊天兼容分支。

## 领取与恢复

- 数据库使用短事务领取并递增 generation；只有期限内、代次一致的工作者可以提交。
- 总并发默认 4，由 PostgreSQL 领取事务约束，不依赖某台 Celery 的进程数。
- 默认租约 60 秒，每 20 秒续租。使用数据库时间，减少主机时钟差异。
- 队列可能重复投递；领取及原 Runner 案件锁共同约束执行。队列不可用时，已接受工作保留在 PostgreSQL，恢复后扫描补投。
- 进程在 Runner 已提交、交付材料未保存时退出：租约过期后重新进入原 Runner，复用正式检查点及产物。
- 账本存在尚无正式结果的 STARTED／UNCERTAIN 尝试，或受控动作尚未核实：进入 WAITING_VERIFICATION，不因 Celery 重投就扩大 RecoveryPolicy。
- 明确没有未核实执行的临时连接故障：最多尝试 3 次，两次自动重试分别等待 30、60 秒；权限、参数或程序错误记录 FAILED，通过原恢复接口显式恢复。
- 解释失败只重试解释，最多 3 次；权限、材料校验失败直接停止。达到上限后 REPORT_FAILED，用户可手动重试解释。
- 报告与 DONE 原子提交；提交失败不会留下“工作完成但没有消息”的状态。

原审批中断返回 WAITING_APPROVAL，释放领取。批准／核实通过 `on_decision` 事务回调与委派唤醒同时提交；RUN 期间先到的唤醒也会保存，工作者提交暂停时不会覆盖它。该回调只做当前事务内的数据库协调，不调用外部服务。告警等没有会话委派关联的原入口仍使用原 Runner。

0028 迁移新增 `resume_requested` 和 `run_attempts`，分别表示待消费的唤醒请求及调查工作尝试次数，不改写原材料。生产后台只接受新的“会话工厂＋阶段依赖工厂”执行契约，没有旧参数回退。

后台先领取，再通过同一个 `local_services` 组合入口按阶段准备资源。REPORT 不初始化 Runner、检查点存储、Embedding 或 Milvus；当前数据权限需要指标 MCP 时仍连接该服务。远端授权在领取行锁事务之外进行，返回后用短事务核验当前领取权和本地权限再提交。

## 取消与权限

取消接口只针对指定委派，检查原请求者、聊天发送权限和案件执行权限。取消标记不强杀模型或外部操作，不调用 Celery revoke。新阶段、审批草稿生成和跨轮推进前检查取消；已完成外部操作的结果仍可提交。

已经正式完成的检查点保持完成，即使交付材料保存前收到取消，也不会被改写为 CANCELLED。取消不表示回滚，审批中的动作也不会被伪装成已经执行或已经撤销。

回报生成前、保存前、展示时以及追问补读时，分别核验当前会话和案件权限、工具结果访问范围；指标结果还重新检查远端访问。历史材料不能授予当前权限。

自动回报只生成文字，不绑定启动、批准、发布等动作工具。需要新调查时仍经原建议和确认机制。

## 追问与上下文

客户端追问携带当前回报的 `investigation_id`。服务器只加载同一用户、同一会话、同一案件的固定回报。模型需要细节时可调用 `read_investigation_result`，但只能读取该回报的正式来源 ID。工具执行结果复用既有 `result_page()` 按完整项分页，受剩余预算限制；没有静默截断。

案件回报独立保存，案件追问回答也标注案件归属；两者均不进入普通会话摘要。普通消息不自动携带所有案件正文，也不从长期偏好猜测目标案件。

## 启动与页面

在已配置本地开发环境、Redis 和原调查依赖的前提下，先安装 worker 依赖并显式执行迁移：

```powershell
python -m pip install -e './backend[worker,database,recovery]'
# 在 backend 目录、已配置 RISK_DATABASE_URL 的终端执行
python -m alembic upgrade head
```

API 与工作者使用相同的授权、数据库和工具配置；队列消息不携带 Token。可选参数：

| 配置 | 默认值 |
|---|---|
| `RISK_REDIS_URL` | `redis://localhost:6379/0` |
| `RISK_DELEGATION_CONCURRENCY` | `4` |
| `RISK_DELEGATION_LEASE_SECONDS` | `60`，至少 3 |

分别运行工作者和扫描器；Windows 本地开发使用 solo 池：

```powershell
python -m celery -A risk_platform.jobs.celery_app:celery_app worker --pool=solo --loglevel=INFO
python -m celery -A risk_platform.jobs.celery_app:celery_app beat --loglevel=INFO
```

打开 API 的 `/delegation-review`。页面可以发送建议、确认、轮询回报、取消后续工作及发送案件追问；Token 不写入浏览器持久存储。断网重发原请求应沿用原 request_id；页面“发送消息”表示新消息，创建新的 request_id。

## 验证边界

验收重点是接受原子性、重复确认、并发领取、旧代次拒绝提交、续租、审批恢复、取消后保留事实、调查完成后进程退出的复用、解释重试及案件上下文隔离。模型使用显式替身，数据库使用 UUID 隔离 schema。

本次最终核心定向命令覆盖 `test_delegation.py`、`test_delegation_postgres.py`、`test_entry_actions_postgres.py`、`test_entrypoints.py`：28 项通过。另一次审批、恢复拓扑和不可变结果选择补测 3 项通过。扩展回归发现两个原有恢复测试仍使用旧拓扑或旧协议指纹，已更新测试准备后通过；没有为它们增加生产兼容逻辑。启动脚本的两个既有测试仍因仓库缺少 `scripts/serve_local.py`、`scripts/smoke_chat_http.py` 失败，本次未补写无关脚本。

2026-11-27 六项修复后的验证：委派与模型边界 17 项通过，资源组合 11 项通过，核实恢复时钟测试 2 项通过。新增覆盖批准先于暂停、初始化失败的有限重试、未提交规划不盲重试、重复投递不初始化资源、远端授权期间续租。扩展回归发现核实恢复混用主机与数据库时钟，已改为同一数据库时钟，并用主机落后一天的测试验证；原业务结果和审批材料均未改写。两个缺失脚本测试仍排除，未宣称全量测试通过。

尚未进行真实模型、Redis 与独立 Celery 进程的整套联网联调；数据库迁移未应用到开发库。大规模结果超过解释预算时明确生成失败，不伪造摘要。本次也未实现多用户生产身份提供方、调查内部并行子 Agent、自动补偿回滚或 SSE/WebSocket。
