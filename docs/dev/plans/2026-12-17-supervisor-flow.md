# CubePlex 主智能体自主调度实施计划

2026-12-17 · 基线 `fced3e881` · 设计交付，下面的实现和测试均待执行

**目标**　用户通过一次自然语言请求完成真实的多智能体协作，在聊天、画布、业务 API 和历史回放中看到一致、获授权的过程与成果。

**架构**　以根任务记录业务状态和版本，执行进程按回执与依赖完成有界步骤。数据库事务保存业务变化、公开事件和下一步派发。Web 与业务 API 共享授权投影，重连和回放不触发业务操作。

**技术栈**　FastAPI、SQLModel、Alembic、PostgreSQL、CubeLoop、Celery、Redis、对象存储、TypeScript、React、Next.js、Zustand、Vitest、Playwright。

[产品设计](../specs/2026-12-17-supervisor-flow-design.md) · [数据模型、状态、API 和 SSE](../specs/2026-12-17-supervisor-flow-contracts-design.md) · [验收矩阵](#acceptance) · [决策追踪](#coverage)

## 1. 交付顺序

先交付设计，随后按下表拆分关注点。每个单元独立提交检查，不在新协议未贯通时开放自主模式。单元可以分支并行，实施前先固定上游字段和返回样例。表中箭头表示代码依赖。

```mermaid
flowchart LR
    A1 --> A2
    A1 --> A3
    A2 --> A4
    A3 --> A4
    A4 --> A5
    A4 --> A6
    A4 --> A7
    A2 --> A8
    A5 --> A8
    A6 --> A8
    A3 --> A9
    A4 --> A9
    A6 --> A9
    A7 --> A9
    A8 --> A10
    A9 --> A10
    A10 --> A11
```

| 里程碑 | 交付范围 | 判定条件 |
|---|---|---|
| M1　A1–A4 | 版本、事件、调度和根交付 | 通过 API 跑通原生执行智能体的两步真实数据依赖，旧模式行为不变 |
| M2　A5–A7 | 外部协议、恢复、审批和用量 | 外部任务可追溯，写入不会因超时重发，授权及费用缺口可解释 |
| M3　A8–A10 | 真实试运行、聊天、画布及回放 | 普通用户与管理员完整流程均可操作，Web/API 一致，刷新和回放不重复执行 |
| M4　A11 | 升级、回退、真实业务验收 | E01–E18、完整业务场景、双语文档及升级证据均有明确结论 |

## 2. 开发单元

后端模块相对 `backend/cubeplex/`，后端测试相对 `backend/tests/`，前端模块相对 `frontend/packages/`。同一列表内未带路径的文件沿用上一项目录。下文标「新增」的文件是实施建议。所有业务表使用短公共 ID、带时区时间、作用域索引与权限仓库。每个单元先写能暴露错误的用例，再改实现并验证。

### A1　持久状态与兼容迁移

- **文件**　新增 `models/supervisor_execution.py` 定义根执行、步骤和试运行表。修改 `models/__init__.py`、`models/public_id.py`、`models/agent_role.py`、`models/agent_task.py`、`models/execution_attempt.py`、`models/conversation_event.py`、`models/external_operation.py`、`models/billing.py` 和 `services/execution_cleanup.py`，登记扩展字段、约束和清理顺序。
- **契约**　按技术契约第 3 节建表。根任务唯一、计划步骤按根及修订去重、已发操作不能覆盖、实际调用标识唯一。会话事件添加按根查询索引，旧行允许缺少新字段。
- **核心逻辑**　历史正式配置和在途尝试缺模式时始终按旧语义读取。仅新建入口填自主默认值。先引入可共存结构，禁止批量伪造历史事件。使用 `uv run alembic revision --autogenerate -m "add supervisor execution history"` 生成迁移，不手写或修改迁移。核对生成结果，不足时修正模型后重新生成。
- **验证**　扩展 `e2e/test_agent_upgrade.py`、`e2e/test_migration.py`。从空库和已含旧草稿、历史、有效令牌及在途工作的隔离库升级，确认引用、版本、终态、授权无变化。验证删除目标会话不误删其他用户记录。覆盖 E17。

### A2　版本绑定和权限边界（依赖 A1）

- **文件**　`services/agent_profiles.py`、`agent_binding.py`、`agent_distribution.py`、`profile_distribution.py`、`conversation_execution.py`、`repositories/agent_access.py`、`api/routes/v1/superagents.py`。
- **契约**　新增根配置绑定解析服务。输入实际主体、空间、助手、选定主模型和可选测试绑定，返回主版本、可见候选版本、模型与资源引用。草稿条件写入、恢复和发布按技术契约第 2 节。
- **核心逻辑**　区分首次新建、旧配置读取、历史恢复与私有复制。编辑并发检查在保存和发布事务内完成。按根固定本地版本，授权及外部目标实时重查。主模型不得替换工作空间原生预设链。未发布试运行绑定不能进入普通调用方的可选列表。
- **验证**　`e2e/test_superagents.py`、`e2e/test_agent_distribution.py`、`e2e/test_worker_admission.py`。同根两次调用之间发布 Worker V2，第二次仍用 V1，新根采用 V2。验证组织直选、空间预设混用、撤权、目标变更、跨空间 ID、旧版本恢复和发布冲突。覆盖 E11、E12、E15、E17。

### A3　持久事件与授权读取（依赖 A1）

- **文件**　`streams/conversation_events.py`、`streams/conversation_view.py`、`api/schemas/orchestration.py`、`api/routes/v1/tasks.py`、`api/routes/v1/conversations.py`，新增 `services/orchestration/timeline.py`。
- **契约**　为现有事务追加接口补充根、步骤、历史时间、格式版本和来源键。实现 `execution`、`timeline`、`replay` 读取及一致游标。共享授权与脱敏逻辑，更新任务详情、图和引导快照响应模型。
- **核心逻辑**　按提交序号读取，固定分页上界。历史按时点投影，不能直接用最新结果。授权过滤作用于节点、边、字段、成果引用和附件。事件载荷先经白名单处理。不能因缺少实例 ID 公开整个会话事件。
- **验证**　`e2e/test_conversation_events.py`、`test_agent_api_contracts.py` 和新增 `e2e/test_supervisor_timeline.py`。写入超过 100 条投递和跨页节点事件，验证并发提交、重连、去重、序号间隙、失权、历史缺失、删除和未来数据不提前出现。覆盖 E09、E14–E17。

### A4　自主决策、依赖和最终交付（依赖 A2、A3）

- **文件**　新增 `services/orchestration/supervisor.py`、`repositories/supervisor_execution.py`。修改 `workers/collaboration.py`、`workers/step.py`、`services/orchestration/` 下的 `delegation.py`、`dependencies.py`、`inbox.py`、`wake.py`、`tasks.py` 和 `results.py`。
- **契约**　主智能体提交结构化决策，包含公开摘要、计划修订、步骤键、候选、目标、来源、依赖和必要性。执行层产生启动、回执、调整及结束事件。新增 `POST R/inputs` 及 `POST R/resume`，技术状态投影沿用原枚举。
- **核心逻辑**　区分自主决策与只读自动汇总。实现一步一事务、消息水位、300 毫秒内合并、无模型的依赖释放、根级并发预留和重试去重。中间主尝试不发布根成果。最终答复只提交一次，技术终态不得早于业务收尾。补充沿用目标，实质修改建立修订。独立目标按需分实例。
- **验证**　新增 `unit/test_supervisor_plan.py` 和 `e2e/test_supervisor_execution.py`，扩展 `e2e/test_supervisor_model_protocol.py`、`test_supervisor_delivery.py`、`test_orchestration.py`。验证并行双回执、收尾竞态、重复委派、改目标、同一 Worker 多次、过期回执、只读越权拦截。超过 15 次决策和 30 次累计委派仍可执行，单 Worker 第 9 次与深度第 4 层被阻止。覆盖 E01–E05、E08、E16、E18。

### A5　输入映射、文件与真实协议进度（依赖 A4）

- **文件**　`services/agent_adapters/` 下的 `wire.py`、`registry.py`、`execution.py`、`dify.py`、`a2a.py`、`hermes.py`、`confirmation.py`，`services/orchestration/evidence.py`、`files.py`、`results.py`，`workers/context.py` 和 `workers/files.py`。新增 `services/orchestration/inputs.py`。
- **契约**　通过来源引用表达字段，按任务修订解析原值。能力描述覆盖输入定义、文件类型和上限、会话复用、查询、取消与进度。适配器只输出已校验的公开进度及最终成果，绝不直接转发供应商原始事件。
- **核心逻辑**　支持远端表单发现与差异、缺参补录、文本表达、附件版本选择、导出审计及接收方校验。扩展当前仅支持特定 A2A 文本附件的路径，按每种实际协议分别验证。区分 Dify 工作流和消息终态，处理跨帧思考标签、替换消息及重复节点。A2A 校验任务、上下文和分片，Hermes 按 Run 关联状态。采用直接或综合交付，结果校验缺失标为未知。
- **验证**　`unit/test_dify.py`、`test_agent_adapters.py`、`test_a2a_adapter.py`、`test_hermes.py`，`e2e/test_external_agents.py`、`test_managed_files.py`。覆盖布尔假、数字零、缺参、非法转交、同名文件更新、超大附件、无附件能力、流中断、会话串用和真实节点顺序。覆盖 E01、E03、E04、E07、E13。

### A6　审批、停止、计时与故障恢复（依赖 A4）

- **文件**　`repositories/execution_attempt.py`、`services/execution_dispatch.py`、`worker_approval.py`、`conversation_execution.py`、`orchestration/tasks.py`、`agent_adapters/execution.py`、`api/routes/v1/tasks.py`，新增 `services/orchestration/reconciliation.py` 和根计时逻辑。默认值在 `backend/config.yaml` 与 `config.py`。
- **契约**　执行、排队、等待、核实分别计时。审批继续使用已有问题版本，外部核实使用独立命令。补全 `/cancel` 和 `/stop-all` 覆盖范围。重启后以数据库中的租约、代次、待派发记录和未决操作为准。
- **核心逻辑**　发送前保存外部操作身份。只在明确未执行的临时错误下自动重试一次。未确认操作只读查询，五分钟转人工。停止时阻止后续领取、回执唤醒和审批恢复。计时扣除纯等待，活动区间按并集累计。处理排队超时、跨队列并发、重复审批及重启时钟。
- **验证**　`e2e/test_execution_dispatch.py`、`test_agent_worker_recovery.py`、`test_conversation_execution_control.py`、`test_external_agents.py`。在领取前、远端已收到但本地未保存、成交后确认丢失、两次审批同时返回等位置制造故障。通过可控时间验证 15 分钟、30 分钟、24 小时、5 分钟各自边界。覆盖 E02、E05、E06、E08、E10、E15、E18。

### A7　模型上下文和用量归集（依赖 A4）

- **文件**　`workers/step.py`、`workers/context.py`、`workers/model.py`、`middleware/cost.py`、`repositories/billing.py`、`services/usage.py`，以及执行详情的授权投影。
- **契约**　按实际调用键记录根、步骤、尝试、模型、Token、缓存、估算费用、精度和测试来源。聚合响应中未知值为空，按币种分列。只有具备用量明细权限时返回详细字段。
- **核心逻辑**　保持缓存前缀和工具顺序稳定，动态目标、回执摘要及引用追加至可变上下文。模型按需回读前再次授权。重试和压缩的真实消耗单列，重复回执不重复入账。
- **验证**　`integration/llm/test_worker_model.py`、`e2e/memory/test_prompt_cache.py` 及新增 `e2e/test_supervisor_usage.py`。覆盖前缀稳定、长结果按需读取、模型回退、未知用量、已知零费用、试运行与生产隔离。计入 E11、E16。

### A8　隔离试运行和编辑画布（依赖 A2、A5、A6）

- **文件**　后端 `api/routes/v1/superagents.py`、`services/agent_profiles.py`、`services/agent_binding.py`、`services/conversation_sharing.py` 和会话列表、检索、历史入口，新增 `services/supervisor_trials.py`。前端 `web/components/agents/AgentCenter.tsx`、`ProfileEditor.tsx`、`web/lib/api/agents.ts`，新增 `SupervisorCanvas.tsx`、`TrialPanel.tsx`。保留 `web/app/admin/agents/` 与 `web/app/(app)/w/[wsId]/agents/` 独立页面。
- **契约**　管理端草稿条件保存、试运行创建、读取与续聊、版本发布及恢复。公共画布组件接收节点、关系、选中项、布局和交互回调。编辑器才传修改关系的回调，实时和历史界面只读。建议采用可控的 React Flow 画布与等价列表。如需新增依赖，用 `pnpm add`，不直接修改依赖清单。
- **核心逻辑**　试运行使用专属绑定及独立会话，每次有风险的操作先确认。编辑侧自动保存、冲突保留、移除候选、重排、恢复、日志与节点联动。测试上下文重置不影响历史。试跑结果不控制发布资格。
- **验证**　`e2e/test_superagents.py`、`test_agent_distribution.py`、`test_conversation_sharing.py` 和 `web/__tests__/e2e/agent-center.spec.ts`。组织草稿未分发也能在本人有权空间试跑，其他成员不能读取。未测试、测试失败仍可发布合法草稿，依赖失效或过期草稿不可发布。覆盖 E06、E11–E13、E15。

### A9　聊天过程卡与实时状态（依赖 A3、A4、A6、A7）

- **文件**　`core/src/api/runStreams.ts`、`conversationReplay.ts`、`core/src/stores/messageStore.ts`、`panelStore.ts`、`core/src/lib/autoOpenPreview.ts`，新增按根归并的状态模块。`web/app/(app)/w/[wsId]/conversations/[id]/page.tsx`、`web/components/chat/MessageList.tsx`、`ExecutionTasks.tsx`、`ExecutionResults.tsx`、`web/components/layout/InputBar.tsx`、`AppShell.tsx`，新增 `SupervisorExecutionCard.tsx` 和 `AgentExecutionTimeline.tsx`。
- **契约**　按会话和根组织回复，以事件标识去重，步骤内按尝试细分。历史分页与直播游标分离。普通会话保持原流。新增过程卡事件操作显式带目标、当前修订和待答问题。
- **核心逻辑**　移除固定大面板。保留审批、缺参、追问、取消及成果查看入口。支持并行卡片、手动折叠、异常摘要、恢复后继续、上翻不抢滚动、附件返回及窄屏。动态文案同步更新 `web/messages/en.json` 和 `zh.json`。
- **验证**　`core/__tests__/api/conversationReplay.test.ts`、`web/__tests__/components/ExecutionTasks.test.tsx` 及新增 `web/__tests__/e2e/supervisor-flow.spec.ts`。断线与切换会话交错时不重复交付、不串卡片。等待审批期间第二目标能完成。覆盖 E05、E06、E09、E15、E16、E18。

### A10　共享关系图、回放播放器与业务 API 示例（依赖 A8、A9）

- **文件**　新增 `web/components/chat/AgentExecutionGraph.tsx`、`AgentExecutionReplay.tsx`，复用画布、时间线与共享面板外壳。后端 `api/templates/api-clients.html`、`api-results.html` 与 OpenAPI 示例同步更新。
- **契约**　图按候选、实际委派、显式依赖和通信分类。播放器的输入为固定事件上界与指定时点的授权投影。播放控制只能触发读取和本地状态变更。
- **核心逻辑**　事件与节点双向定位，状态文字和图标配合短动效。切换文件后恢复选择和视口。播放器支持逐步、拖动、倍速和长等待跳过。旧历史提示缺口。示例按根业务终态读取成果，保留旧客户端判定回归。
- **验证**　扩展 `e2e/test_agent_api_contracts.py`、`e2e/test_conversation_sharing.py`、`web/__tests__/e2e/supervisor-flow.spec.ts`。同一时点实时与回放一致。失权清空缓存。回放零模型、零外发、零业务写入。覆盖 E09、E13–E17。

### A11　集成、升级与验收（依赖 A1–A10）

- **文件**　现有 `backend/tests/e2e/`、`frontend/packages/web/__tests__/e2e/` 与双语产品文档。按影响范围更新 `admin/models.md`、`guides/conversations/basics.md`、`model-selection.md`、`attachments.md`、`deployment/backend-config.md`。英文根为 `docs/site/docs/`，中文根为 `docs/site/i18n/zh-Hans/docusaurus-plugin-content-docs/current/`，同一相对路径、限制、示例和截图要求成对交付。各单元随行为修改文档，A11 汇总核查。
- **上线顺序**　隔离库演练迁移和回退，先兼容读和旧模式执行，再启用支持新协议的调度器、执行进程、API 和 Web。旧任务排空，验证新任务后开放自主配置。停止新准入即可隔离新增工作，未决外部操作保留新版本核实通道。不要清库、替换密钥或用降级破坏新数据。
- **证据**　登记代码版本、配置版本、受控业务输入、实际结果、授权身份、脱敏事件与截图、外部请求次数、重启时点、通过或阻塞原因。产品界面和日志均不出现凭据、内部提示或原始私密思考。

<a id="acceptance"></a>
## 3. 验收矩阵

下列均为待执行的验收要求。后端 E2E 使用真实应用和隔离基础设施，协议解析用单元测试覆盖。浏览器只验证后端无法观察的交互与跨页面行为。真实供应商与模型验收单独记录，不能以协议替身或截图数量代替。

| 编号 | 场景和可观察断言 | 主要验证层 |
|---|---|---|
| E01 | 随机生成本次凭证。B 收到 A 返回的原值，C 收到 A、B 两份结果。请求中没指定 Worker | 后端 E2E、真实外部服务 |
| E02 | 两个独立任务的执行时间区间真实重叠，必要依赖齐备前不启动下游。原生与外部并发合计不超过 4 | 后端 E2E |
| E03 | 将验真改为疑似重复。计划新增查档，未确认前不核准。普通样例不调用查档 | 真实模型、浏览器 |
| E04 | 重投同一步、技术重试、新证据重算三种操作分别复用原委派、增加尝试、创建新委派。无双写 | 后端 E2E、核心状态 |
| E05 | 缺住宿城市时补充仅恢复目标 A。改目标后旧回执不再驱动已取消步骤，旧问题不可重复答复 | 后端 E2E、浏览器 |
| E06 | 审批前、拒绝后和过期后外部写入均为零。对隔离的授权测试动作确认两次，实际只执行一次 | 后端 E2E、浏览器 |
| E07 | 下游读取原文件指定版本，后续同名覆盖不改变该版本。越权、超限和不支持的格式不发原件 | 后端 E2E、协议实测 |
| E08 | 只读失败可改派，关键失败阻塞相关下游，无关分支继续。部分交付明确缺口，实质失败不显示成功 | 后端 E2E、浏览器 |
| E09 | 流中断、页面刷新、加载旧记录和切换会话后，恢复相同根进度和审批，无重复委派或第二份答复 | 浏览器、真实 SSE |
| E10 | 分别重启 API、Redis、派发器和执行进程。未领取的任务安全恢复，外部已接收但丢回应的操作仅核实 | 隔离故障演练 |
| E11 | 草稿试运行不污染正式历史和记忆。未测试或失败不阻止合法发布。过期编辑不覆盖新版。恢复后须重新发布 | 后端 E2E、浏览器 |
| E12 | 运行期间切换主模型、发布主版本和候选新版本。在途任务和重试保持原绑定，新根采用新设置 | 后端 E2E |
| E13 | 对照实际接收和回执记录，逐事件核对节点、方向、重复次数、并行状态和任务依赖，远端无进度时不编造 | 浏览器、外部记录 |
| E14 | 超过 100 条投递后按页回放。跳转首尾、倒退、倍速和跳过等待均无新业务调用，早期画面无未来结果 | 后端 E2E、浏览器 |
| E15 | 中途撤权后，后续读取、执行和回放受限。已打开的缓存被清除。普通分享、跨空间 ID 和其他用户不可绕过 | 后端 E2E、浏览器 |
| E16 | 新旧示例在两次决策空档都不提前返回，最终业务答复与 Web 一致。缺失价格显示未知，重投不重复计量 | API、浏览器 |
| E17 | 旧数据升级后旧模式仍只读，老任务按原语义结束，缺失历史明确标注。回退演练无失权、重复或数据丢失 | 隔离升级演练 |
| E18 | A 等待审批时 B 能完成。停止 A 不影响 B，停止全部后同代次的自动跟进、迟到回执均不能续跑 | 后端 E2E、浏览器 |

**综合实测**　使用产品设计第 1 节的报销请求。保留编辑草稿、实际试运行、发布、分发、成员聊天、三次派发、结果、刷新和回放的脱敏证据。验收按服务分别记录原生、Dify 三种应用、Hermes 和 A2A 的能力与结果。此前 A2A 只有回显成功。普通问答、带业务凭证的多步协作和断线恢复都必须另验。若没有具备验真、核算和通知能力的真实测试端点，记录缺失能力，不能把算术题或回显标为该场景通过。

## 4. 验证与发布边界

1. 开发从已分配的工作树环境读取端口、数据库和 Redis 前缀。隔离测试库须已迁移，S3 用例需可用的 rustfs。不得复用交接记录里的真实会话密钥或重置验收库。
2. 在 `backend/` 按单元运行相关测试，例如 `uv run pytest tests/e2e/test_supervisor_delivery.py tests/e2e/test_orchestration.py --no-cov`。涉及应用、数据库或迁移的用例放在 `tests/e2e/`。真实模型标记 `@pytest.mark.real_llm`，单独在具备授权和凭据的环境执行。
3. 在 `frontend/` 先执行 `pnpm --filter @cubeplex/core build`，再按变更运行 `pnpm --filter @cubeplex/core test conversationReplay`、`pnpm --filter web test ExecutionTasks`、`pnpm test:e2e --grep-invert @real-llm supervisor-flow` 和 `node scripts/check-i18n-keys.mjs`。真实模型浏览器用例标记 `@real-llm`。输出写入工作树忽略的 `tmp/` 日志并检查摘要。
4. 交付前核查双语文档、类型、迁移单头、真实业务证据和代码差异。按项目预推送钩子执行相应全量检查，不提前重复运行。切流和外部发布需另有授权。不能将设计检查记入 E01–E18 的通过记录。

<a id="coverage"></a>
## 5. 决策追踪

| 已确认问题 | 归属 | 实施单元 | 验收 |
|---|---|---|---|
| Q1、Q2 | 画布语义、旧模式与新默认 | A1、A2、A8 | E11、E13、E17 |
| Q3、Q4 | 并行、追加、重复调用 | A4、A6 | E01–E04 |
| Q5、Q6 | 字段传递与现实操作授权 | A5、A6 | E05–E08、E15 |
| Q7、Q8 | 单答复及按权限分层 | A3、A9、A10 | E09、E15、E18 |
| Q9、Q10 | 真实试运行、Web 和 API | A2、A8、A10 | E11、E16 |
| Q11、Q12 | 动态计划与及时唤醒 | A4 | E01–E03、E16 |
| Q13、Q14 | 限制及失败补救 | A4、A6 | E02、E04、E08、E10 |
| Q15、Q16 | 指令归属、根终态与停止 | A4、A6、A9 | E05、E08、E18 |
| Q17、Q18 | 可选测试与发布生效 | A2、A8 | E11、E12、E17 |
| Q19、Q20、Q21 | 测试空间、写入确认、直接发布 | A2、A6、A8 | E06、E11、E15 |
| Q22、Q23、Q24 | 能力发现、参数及文本转交 | A5 | E01、E05、E07 |
| Q25、Q26 | 文件、远端会话复用与隔离 | A5 | E04、E07、E15、E18 |
| Q27、Q28 | 真实进度与成果交付 | A3、A5、A10 | E01、E13、E14 |
| Q29、Q30、Q31 | 过程卡、分层、折叠 | A9 | E05、E08、E09 |
| Q32、Q33 | 多目标与右侧面板 | A4、A9、A10 | E09、E18 |
| Q34、Q35 | 双视图与动效 | A10 | E13、E14 |
| Q36、Q37 | 编排画布与联动试运行 | A8、A10 | E11、E13 |
| Q38、Q39、Q40 | 回放、候选者与可见性 | A3、A10 | E14、E15、E17 |
| Q41、Q42 | 事件驱动执行与持久记录 | A1、A3、A4 | E01、E09、E10、E14 |
| Q43、Q44、Q45 | 版本固定、上下文与用量 | A2、A7 | E11、E12、E16 |
| Q46、Q47、Q48、Q49 | 恢复、核实、去重与时钟 | A4、A6 | E04、E06、E08、E10、E18 |
| Q50、Q51 | 客户端和升级兼容 | A1、A3、A9–A11 | E16、E17 |
| Q52 | 完整真实业务验收 | A11 | E01–E18 |
