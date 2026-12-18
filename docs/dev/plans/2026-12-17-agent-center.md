# CubePlex 智能体中心实施计划

2026-12-17 · 分支 `feat/2026-12-15-multi-agent-orchestration` · 基线 `269f7237a` · 第 1–40 问已确认，以下均为待实施工作

**目标**　在无公网的团队内网中，从首次打开系统、创建组织和 Owner，到接入模型、分发助手、自动委派，再到其他开发人员通过 API 取回结果，全程可通过产品页面和随系统部署的文档完成。

**架构**　组织持有可分发的定义和授权范围，工作空间持有私有定义、本地限制与执行数据。主智能体按 Profile 选择资源，任务固定版本和模型，实际调用仍复核当下授权。PostgreSQL 是配置与执行状态的依据，API、调度器与执行进程共同读取，消息队列只传递执行标识。

**技术栈**　FastAPI、SQLModel、Alembic、PostgreSQL、Vault、Redis、Celery、CubeLoop、OpenSandbox、对象存储、Next.js、React、@cubeplex/core、Docker Compose、Helm。

**阅读顺序**　[智能体中心设计](../specs/2026-12-17-agent-center-design.md) → [组织级分发设计](../specs/2026-12-17-organization-agent-distribution-design.md) → 本计划。复用[已建的多智能体执行机制](2026-12-15-multi-agent-orchestration.md)。[离线部署稿](../specs/2026-12-17-offline-team-design.md)中的命令行接入、YAML 外部绑定、工作空间白名单和重启流程由本计划取代。工程命名与接口是实施建议，产品行为以最新确认的决定为准。

## 交付顺序

| 阶段 | 工作单元 | 依赖 | 可现场演示的结果 |
|---|---|---|---|
| 1 系统初始化 | 1A–1C | 独立开始 | 首次访问成为 Owner，员工注册进入公共空间，也有独立 Personal |
| 2 组织资源管理 | 2A–2D | 1A 的组织、空间及权限契约 | 组织配置资源，分发到指定或所有空间，空间只能缩小权限或另建副本 |
| 3 智能体中心 | 3A–3C | 2A–2D，会话发送联调依赖 4A–4C | 管理员配置并发布助手，成员在首页选择助手、模型和执行对象 |
| 4 运行时编排 | 4A–4D | 2A–2D，可与 3 并行 | 一条消息触发真实远端委派，支持追踪、恢复、撤权和直接点名 |
| 5 开发者文档 | 5A–5B | 5A 可先做，5B 等待 4 的 API 稳定 | 断开公网后，从内网文档复制示例即可拿到任务结果 |
| 6 默认部署与升级 | 6A–6C | 6A 从 1A 开始，6B–6C 汇合全线 | 空机安装无需额外启用 Worker，旧库升级保留授权边界与历史 |

每个编号是一项独立评审的改动。先做 1A 和 6A 的初始化密钥交接，再做 1B、1C。优先打通「一个内网模型、一个助手、一个 Dify Worker、一个公共空间成员」，再铺开所有适配器、跨空间和故障场景。3C 与 4 的对话入口一起验收后才交付用户。不得向旧 Worker 派发新格式任务。

### 交付中不能改变的边界

- 多智能体默认开放。保留普通对话，用户无需输入 URL 参数。单租户默认开放注册，生产首次初始化需一次性密钥。多租户引导与已有身份认证策略保持原行为。
- 「公共工作空间」只对成员开放。仅分发到这个空间，与发布到组织内所有当前和未来工作空间是两种选择。共享智能体不共享对话、任务、文件、远端会话或个人授权。
- 一位 Supervisor 一份 Profile。一段对话绑定一个 SuperAgent。允许选择任意已启用且兼容的模型，不加空间或 Profile 模型白名单，不要求创建预设。不增加 SuperAgent 专属记忆、知识审核或新的模型接入页面。
- 外部连接、认证、映射、分发和状态全部通过页面维护、存入数据库，密钥加密。运行中生效，无 YAML 回退，无重启步骤。仅测试连通性，禁止通过注册、检查、预览或发布触发远端业务运行。数据库、队列和系统信任根等基础设施由部署负责。
- 后端路径相对 `backend/cubeplex/`，前端路径相对 `frontend/packages/`。新增文件和表为建议名称。下文 `A` 表示 `/api/v1/admin`，`W` 表示 `/api/v1/ws/{workspace_id}`。两侧独立路由、页面和授权，复用服务与表单组件。所有工作空间资源同时校验组织、工作空间和成员身份。

## 1. 系统初始化与公共工作空间

### 1A　首次安装只能产生一位 Owner

- **落点**　`api/routes/v1/system.py`、`api/schemas/system.py`、`auth/singleton_org.py`、`auth/users.py`、拟增 `services/initial_setup.py` 和初始化状态表。对照[历史迁移](../../../backend/alembic/versions/7bb73b55aa6a_initial_postgres_schema.py)和[认证规则](../../../backend/docs/auth.md)。
- **契约**　`GET /api/v1/system/info` 增加 `setup_state`（`required / ready / recovery / not_applicable`）和是否要求密钥，不返回用户、组织清单或密钥。`POST /api/v1/system/setup` 收组织名、标识、工作空间名、姓名、邮箱、密码、必要的密钥和验证凭证。返回工作空间 ID 并建立登录会话。确认密码在页面校验。已完成或并发失败返回 409。
- **状态识别**　全空库和只有未使用的迁移占位组织、空间及系统目录的新库进入向导。核对固定 ID、关联关系、成员、业务数据和历史完成标记，不能只检查名称或 Owner 数量。确认是占位数据时复用并改名，禁止删除真实组织。旧版已注册但待引导的本人可登录续办。存量缺少 Owner 的组织进入运维恢复路径，保留合法用户登录和管理能力，禁止公开认领。多租户跳过此向导。
- **原子提交**　复用现有密码策略、限流、CSRF 和邮箱验证要求。生产密钥仅保存摘要，验证失败不消费。用数据库事务锁复查状态，账户、组织、Owner、公共空间、工作空间管理员、默认设置、密钥消费与完成标记一次提交。绕开会提前提交的用户创建与仓储写路径，事务内的仓储写入只做 flush。MCP 自动启用与预装技能不得提前提交，失败后按组织幂等补齐，避免重置已修改的安装策略。提交成功后签发会话，失败可用刚创建的账号正常登录。拦截绕过向导的注册、SSO 首次建号、旧引导和直接建空间入口。
- **验收**　扩展 `tests/e2e/test_single_tenant_register.py`、`test_onboarding.py`，新增 `test_initial_setup.py`。用真实迁移产生的库、清空业务数据的库和旧库副本分别验证。两个请求同时提交只有一位 Owner，写到一半失败不留用户或消耗密钥，重放密钥无效。测试夹具不能预先删掉要测的占位行。

### 1B　公共空间、注册策略与跳转

- **落点**　`models/organization.py`、`models/workspace.py`、`repositories/membership.py`、`api/routes/v1/{auth,onboarding,org_invites,workspaces}.py`、`sso/identity.py`、`auth/external_login.py`。Web 修改 `web/proxy.ts`、`web/app/page.tsx`、登录、注册、OTP 和邀请完成路径，新增 `web/app/(setup)/setup/page.tsx`。同步 `core/src/api/{system,auth,onboarding}.ts` 和 `core/src/hooks/useDeploymentMode.ts`。
- **契约**　以稳定 ID 标识每个组织唯一公共空间，禁止按名称匹配。新装将向导中命名的首个空间设为公共空间并采用 `per_user`。组织设置支持 `open / invite_only / closed`，仅组织管理员可改，后端统一执行。注册完成返回目标空间 ID。初始化页直接复用现有组织标识、密码和字段校验。已完成访问 `/setup` 回到正常首页或登录。
- **成员与路由**　普通新用户获得组织 Member、公共空间 Member 和个人空间 Admin，重复提交不重复建空间。发起初始化的 Owner 保持公共空间 Admin。显式邀请、已授权的站内深链优先，其次本人上次可访问的空间，首次默认公共空间。注册、登录、OTP 和 SSO 回调共用同一规则，不能依赖成员列表顺序。记录按账号和组织隔离。无效、已归档或失权目标按顺序回退，禁止外部跳转和旧 Cookie 死循环。邀请加入已有组织时仍保留被授予的角色。不能用登录自动恢复已撤销的成员资格。
- **验收**　`test_register_bootstrap.py`、`test_invite_onboarding.py` 及 `web/__tests__/e2e/{auth-flow,workspace-switch}.spec.ts` 覆盖注册后首次落点、二次登录、验证码开关、邀请、权限变化、重复回调和三种注册策略。清理旧登录态后重复访问不出现第二次初始化。

### 1C　全员空间的隐私与写权限

- **落点**　`api/routes/v1/{ws_members,ws_settings,ws_mcp,ws_skills,ws_sandbox_env,ws_agents,ws_topics}.py`、`sandbox/scope.py`、`web/components/workspace-settings/` 和 `core/src/api/members.ts`。
- **规则**　公共沙箱按用户隔离，主智能体及专业实例继续使用各自执行目录。私聊、文件和产物按参与者或明确分享授权读取。公共成员可看姓名、头像、角色，邮箱只向有对应管理权限的人返回。检查成员列表、候选人、搜索、邀请、消息参与者及导出，防止通过个人空间管理员的候选列表枚举全组织邮箱。前端允许邮箱缺省，不用邮箱代替空姓名。
- **写入**　公共智能体、提示词、MCP、Skills 和公共环境变量仅由本空间管理员管理。保留个人 OAuth、个人变量及个人偏好。用户不能借 Personal 管理员身份修改公共空间。公共空间正在作为默认加入目标时阻止直接删除或归档，先完成组织级替换。
- **验收**　新增 `tests/e2e/test_public_workspace_access.py`。使用两位员工、一位空间管理员和一位外组织用户，覆盖页面及直接 API 写入、成员邮箱、共享链接、旧目录、终端与上传隔离，并验证个人授权仍有效。

## 2. 组织资源、分发与连接

### 2A　定义归属、版本和执行空间

- **落点**　`models/{agent_role,agent_config,conversation,agent_task,external_operation,public_id}.py`、`repositories/agent_role.py`、拟增组织智能体仓储和分发服务，检查 `services/execution_cleanup.py`。
- **建议数据结构**　保留工作空间级 `agent_definitions / agent_revisions / agent_policies` 及实例版本外键。新增组织级定义和不可变版本，分别记录类型、草稿、发布指针和版本号。分发记录用组织内的稳定定义 ID、`all / selected`、目标空间集合和策略修订号。工作空间有效角色以本地稳定 ID 关联来源，唯一键为组织、空间、组织定义。受管版本映射到组织版本，私有定义不关联组织来源。单独保存本地启停及成员限制。授权状态使用明确的全员、指定成员、拒绝全部三种语义，避免把空交集解释为所有人。
- **解析**　`all` 按组织内的工作空间动态计算，自动覆盖未来的个人和团队空间，`selected` 仅看目标集合。资源目录和使用前均校验来源。首次使用或版本更新时幂等建立受管角色及版本映射。旧映射不能继续授予已撤销的使用权。每次发布只更新组织源，避免按空间手工复制。私有复制产生独立草稿与新 ID，不复制密钥、个人授权、分发范围或历史。
- **验收**　新增 `tests/e2e/test_agent_distribution.py`。组织 A 的两个空间可使用同一组织版本，各自执行实例不同。另一组织不能通过伪造 ID 取得资源。并发首次使用只生成一份映射。删除一个空间不删除组织源，不影响其他空间和已有审计。

### 2B　外部连接与只读检查

- **落点**　`services/agent_adapters/{registry,execution,wire,dify,hermes,a2a}.py`、`services/{credential,orchestration/tls}.py`，新增组织与工作空间各自的连接路由、表及仓储。复用 `models/credential.py` 的 `value_revision`。
- **契约**　`A/external-agents` 与 `W/external-agents` 各自提供创建、读取、修改、启停、引用查询、删除和 `POST /{id}/check`。保存类型、地址、认证引用、超时、能力说明、输入映射、授权、启用状态及修订。检查结果含时间、所检查的修订、可达性、实际确认的能力和脱敏错误。修改目标后原检查结果失效。凭据只写入对应作用域的加密存储，禁止普通请求传入任意 Vault ID。
- **协议**　Dify Workflow、Chatflow、Agent 用 `/info` 匹配模式，按需读取 `/parameters`。Hermes 访问独立 Runs 服务的 `/v1/capabilities`，A2A 检查 Agent Card 和匹配的接口地址。检查与派发遵守相同的内网规则与身份验证，检查函数不能进入派发路径。HTTP 限可信内网，提示明文风险。HTTPS 验证证书和主机名，私有 CA 若需配置则随现有连接表单管理、限定在该连接。拒绝重定向、未授权地址和解析后跳转到禁止目标，不能把工作空间证书变成全局信任。
- **验收**　扩展 `test_external_agents.py`、`test_multi_agent_tls.py` 和各适配器用例。验证错误密钥、错误模式、证书不受信、禁止地址、密钥脱敏、只读探测和表单变更后立即生效。真实服务核对业务运行计数变化为零，不能用连接成功代替正式派发验证。

### 2C　Profile 与分发依赖

- **落点**　`api/routes/v1/ws_agents.py`、拟增 `admin_agents.py`、组织及工作空间 SuperAgent 路由、`services/agent_capabilities.py`、`mcp/effective.py`、`skills/service.py` 和分发服务。
- **契约**　`A/superagents` 与 `W/superagents` 支持列表、详情、草稿、隔离预览、发布和历史恢复。原生 Worker 复用角色服务。Profile 保存名称、头像、说明、提示词、默认模型引用、兼容的生成参数、Worker、工具、Skill 版本、变量引用及成员策略。外部角色只需远端绑定、能力和策略。管理员可设空间默认助手。普通列表不下发管理草稿、提示词、连接细节或密钥。
- **两步分发**　组织侧 `POST /{id}/distribution/preview` 接收目标与期望版本，按空间列出已满足、可一并分发、需个人授权和不可满足的依赖。`PUT /{id}/distribution` 携带确认的资源 ID 和修订，事务内复查目标与依赖，变化返回 409 并重新预览。显式确认后才补授 Worker、MCP、Skills。遇到空间私有依赖不可提升其范围或按同名替换。发布新版新增依赖、未来空间自动加入也遵守已批准的范围，缺必需资源时标明不可用及修复入口。
- **限制与复制**　空间管理侧提供停用、收窄成员范围和复制为私有草稿。对自动委派、直接点名和 API 取相同权限交集。空间停用不会被组织更新抹掉。组织撤销一项分发不应连带删除其他助手仍需的资源。恢复或复制后必须重新校验依赖和凭据。
- **验收**　`test_agent_roles.py` 及分发测试覆盖缺一个 Worker 时确认补齐、拒绝补齐、并发修改、个人 OAuth 缺失、同名工具、未来新增 Personal、分发后停用和私有副本独立发布。验证组织级更新自动生效且不更改副本。

### 2D　模型直选和独立环境

- **落点**　`llm/{snapshot,resolver,request_parameters}.py`、`workers/model.py`、`services/sandbox_env.py`、`sandbox/manager.py`、`workers/instance_sandbox.py`、`api/routes/v1/{admin_providers,model_presets}.py`。复用组织管理端 `web/app/admin/models/`。
- **模型**　`GET W/superagent-models` 只返回可用提供商和模型的稳定 ID、展示名、能力及参数限制。组织编辑器通过独立组织读接口获得相同安全字段。支持内网 vLLM、SGLang 的 OpenAI 兼容 `/v1/chat/completions`，以实际流式和工具能力判断兼容性。Profile 可设温度、最大输出 Token、推理模式。不支持的值在前后端同时限制。按提供商与模型 ID 解析，不能靠名称、旧预设键或拼接超长标识。普通会话的预设和回退链保持原逻辑。
- **环境**　增加按配置定义归属的变量和授权引用，允许同名变量跨 Profile 独立存在。按实例绑定版本解析明确选中的本地变量和有效工作空间引用。同名时优先显式 Profile 值。密钥沿用 Vault 和受限注入，不给模型明文。隔离 Supervisor、原生 Worker 和外部服务。委派不转交整套环境。轮换和撤权时让后续操作重新解析并使旧注入失效。
- **验收**　`test_workspace_model_presets_e2e.py`、`test_worker_model_protocol.py`、`test_instance_sandbox.py` 验证无预设、同名模型、密钥轮换、不同 Profile 同名变量及撤权。使用真实内网模型时记录服务版本、模型标识、模板、工具解析器和能力实测结果。

## 3. 智能体中心和会话页面

### 3A　组织与工作空间管理页

- **落点**　`web/components/{admin/AdminSubNav,layout/Sidebar,workspace-settings/AgentsPanel}.tsx`、`web/lib/api/agents.ts`。新增 `web/app/admin/agents/` 和 `web/app/(app)/w/[wsId]/agents/` 下独立列表、详情与编辑路由。共用列表、编辑器和依赖确认组件。按[产品界面规范](../../../frontend/design.md)沿用现有布局、主题和中英文消息。
- **流程**　组织端管理公共定义、版本、分发范围和影响空间。空间端区分组织来源、私有草稿和实际可用状态。支持默认项、版本对比所需的修订说明、发布和恢复草稿。组织来源的定义只读，可停用、收窄、复制。成员仅见获准资源。模型管理入口按组织权限跳转现有模型服务商页或显示可用模型。
- **验收**　在两个角色下执行同一发布与复制流程。普通成员不能保存共享设置，管理员恢复草稿不改变线上版本，切换空间后缓存不能复用上一空间的授权。

### 3B　接入表单、资源选择和分发确认

- **落点**　拟增 `web/components/agents/` 下的 Worker 表单、Profile 编辑器、分发对话框和依赖清单。复用 MCP、Skills、环境变量与模型能力组件。连接列表展示最近检查结果、引用关系及启用状态。
- **流程**　选择 Native、Dify、Hermes 或 A2A 后按类型显示字段。Dify Workflow 展示字段、必填、类型、长度和枚举映射。Hermes 清楚区分远端 Profile 和 CubePlex Profile。只提供「测试连接」。保存后可在两个助手中引用，编辑地址或凭据前展示受影响的任务和引用，删除冲突引导解除引用。
- **验收**　用同一连接支持两个助手，重复检查不产生远端任务。分发时补齐缺项、拒绝未确认授权、确认过期后重新预览。复制到另一空间后看不到旧密钥。验证错误状态、键盘操作与中英文提示。

### 3C　首页与对话

- **落点**　`web/app/(app)/w/[wsId]/page.tsx`、同目录 `conversations/[id]/page.tsx`、`web/components/{chat/AgentPicker,chat/ModelPicker,layout/InputBar}.tsx`、`core/src/api/{conversations,runStreams}.ts` 和会话状态仓库。
- **流程**　侧边栏提供 SuperAgents、智能体中心和开发者文档。首页保留普通对话并提供可用助手选择。无助手时管理员可创建，普通成员看到明确说明。新建草稿和首条附件也绑定所选助手。换助手另开对话，历史会话按服务端绑定恢复。主智能体模式显示模型选择器，@ 仅列获准 Worker，标识外部执行目标。点名 Worker 时不修改主智能体模型。
- **验收**　扩展 `web/__tests__/components/WorkspaceHomePage.test.tsx`，新增 `web/__tests__/e2e/agent-center.spec.ts`。从首页无查询参数完成首条消息、附件、模型切换、指定 Worker、刷新恢复与权限变化。一个空间切换模型不改变其他空间或其他成员的对话。

## 4. 运行时编排

### 4A　绑定助手、版本与本次模型

- **落点**　`api/routes/v1/conversations.py`、`api/schemas/orchestration.py`、`services/{agent_binding,conversation_execution}.py`、`models/{conversation,agent_task,execution_attempt}.py`、`workers/{step,model}.py`。
- **契约**　`POST W/conversations?multi_agent=true&superagent_id=…` 校验已发布助手并返回绑定 ID。未指定时只使用有权限的默认助手，缺少时明确提示选择。`POST W/conversations/{id}/messages` 保留 `client_message_id`、正文和附件，增加可选模型引用、指定 Worker 和结构化输入。返回会话、任务、执行尝试标识，后续复用当前快照与 SSE。普通对话不得夹带多智能体目标。
- **受理**　对话锁内按操作者和消息去重键确定唯一请求。显式目标、模型及输入参与指纹，重发同一请求返回原绑定，不受新发布影响，冲突返回 409。保存对话与助手关系、对话内每位用户最近模型选择、任务的 Profile 版本、有效模型 ID 和参数。子任务不改写会话模型。新目标用最新发布版，恢复、唤醒、重试沿用原任务版本与模型并复核权限。发布后需要新实例时按对话、操作者、角色和修订绑定，传递已授权的上下文。
- **模型通路**　将直选模型解析成单项执行链。检查无预设时首轮、压缩与汇总路径，不让内部压缩预设缺失阻塞用户选定的兼容模型。外部执行在本地模型解析之前分流。禁止通过同名服务商重建、旧 ID 或已禁用模型悄然改投。为普通会话保留既有预设合同。
- **验收**　`test_worker_admission.py`、`test_supervisor_model_protocol.py`、`test_instance_context.py` 验证两个成员分别选模、首轮无预设、重发与改参冲突、同会话发布新版本、重试、切换助手和单智能体回归。

### 4B　自动委派和直接点名

- **落点**　`workers/{collaboration,step,role_tools}.py`、`services/orchestration/{delegation,tasks,dependencies}.py`、`services/agent_adapters/{registry,execution}.py`、`api/routes/v1/{tasks,a2a}.py`。
- **发现与授权**　先按组织、当前空间、可用分发、空间限制、已固定的 Profile、实时启用、操作者和任务授权过滤，再分页返回 ID、名称、能力说明和输入约束。普通调用方不可自选 URL、密钥或执行通道。角色描述及远端内容仅作为数据处理。对既有委派、外部接口、直接消息、API Key、重试、A2A 和实际外发共用权限判定。
- **调度**　原生角色进入 agent 队列。外部操作登记拆成共用服务，Supervisor 委派时关联活动父任务，用户直接 @ 时可建立独立根任务，不虚构父任务。任务、执行尝试、外部操作、派发意图和事件同事务写入。结果按引用交付，必要时唤醒主智能体汇总。保留依赖、预算、取消与去重检查。 复用现有快照游标、事件去重和 `visibility_changed`，不向普通成员推送原始工具参数或凭据。
- **取消硬编码**　排查 `streams/conversation_view.py`、`services/orchestration/{evidence,inbox,wake}.py`、`services/worker_{approval,control}.py` 及 `agents/actions/capabilities/conversation_history.py` 中固定 `supervisor` 的特殊判断。使用已验证的角色类别和任务绑定。旧身份仅用于原历史记录，不能让用户提交同名字符串获得特权。
- **验收**　`test_orchestration.py`、`test_external_agents.py`、`test_supervisor_delivery.py` 覆盖同一 Worker 的自动派发、直接点名、已有父任务的外部接口和失权后伪造 ID。验证新建根任务、父任务完成后的结果交付、重复投递仅一次有效提交。

### 4C　协议执行与连接变更

- **落点**　`services/agent_adapters/{wire,dify,hermes,a2a,execution}.py`、`models/external_operation.py`、`api/routes/v1/tasks.py` 与任务卡片。复用已有外部操作记录，另外保存目标版本、凭据版本、输入契约版本和状态原因。
- **Dify**　Workflow 支持文本、数字、布尔、枚举的多字段映射。逐字段校验类型、长度、必填和枚举，保留 `false` 和 `0`。不允许构造未知字段。缺信息向用户补问，远端表单变更时阻止不兼容发送。Chatflow 和 Agent 使用对话接口，按已授权的会话绑定续聊。首版不扩展 Workflow 文件输入。
- **Hermes 与 A2A**　通过独立 Hermes Gateway 的 Runs API 绑定目标远端 Profile，按实际网关路由和能力核实目标，禁止把本地 Profile 名称当作已验证的远端选择。校验 run、session、状态与停止结果。A2A 出站按 Agent Card 选择已支持的传输，保留现有附件约束。入站默认关闭，独立存储和检查授权，不能由出站分发自动开启。
- **更新与恢复**　仅修改展示信息时立即刷新。每次请求发送前核对连接目的地、身份、协议、当前授权与 `Credential.value_revision`。未发送且地址或凭据改变时暂停，显示变更摘要，由有权的发起人重新确认，重新校验授权和去重。拟增 `POST W/tasks/{id}/confirm-target`，提交目标修订与消息去重键，过期确认返回 409。对已发送操作保留原始关联。无法安全查询原目标时标为 `unknown` 并人工核对，禁止用新密钥盲目重放。删除有引用的连接返回 409 和有权查看的引用清单。停用立即阻止新调用。取消本地任务不等于远端已确认取消。
- **验收**　`test_dify_worker.py`、`test_hermes_gateway.py`、`test_a2a_loopback.py` 与新增连接轮换用例。覆盖同地址更换应用密钥、无关成员变动、排队时停用、远端断线、结果迟到、不同空间远端会话串用和重复确认。

### 4D　资源隔离、撤权与恢复

- **落点**　`workers/{role_tools,instance_sandbox,step}.py`、`mcp/effective.py`、`sandbox/manager.py`、`services/{execution_dispatch,orchestration/wake}.py`、`streams/conversation_view.py`、`config.py`。
- **权限**　补上当前 Supervisor 工具提前返回和实例环境为空的路径。发布记录稳定资源 ID、Skill 版本、MCP 工具指纹。使用时以实际空间和操作者重查。只按指定策略取凭据，不回退到发布人的 OAuth。自动汇总只读，直接加载与延迟加载工具均受约束。工具顺序稳定，实时授权放在执行层，不将密钥、临时状态或时钟写入提示词前缀。
- **恢复**　移除会话创建、接收消息、外部执行、任务、唤醒和 `recover_inbox` 对部署白名单的依赖。恢复按现存有效的会话和任务有界扫描，保留组织与空间隔离。撤权后停止后续操作和未授权推送，撤掉前端缓存。历史结果仍按实际权限读取。保留审批、取消及审计所需的最低访问能力。
- **验收**　`test_agent_worker_recovery.py`、`test_conversation_events.py`、`test_instance_sandbox.py`、`memory/test_prompt_cache.py`。验证无白名单下恢复待办、撤权中断、旧游标续传、审批与摘要、缓存前缀稳定，以及相同助手在两个空间的沙箱、凭据和消息隔离。

## 5. 内网开发者文档

### 5A　从浏览器直接阅读

- **落点**　`api/docs.py`、`api/templates/{api-guide,api-reference,swagger}.html`、`web/next.config.ts`、侧边栏和智能体中心、`deploy/kubernetes/charts/cubeplex/templates/ingress.yaml`。
- **交付**　新增内网指南阅读入口，复用本地资源与同一 OpenAPI 定义。Web 同源代理覆盖指南、`/docs`、静态资源、OAuth 回调、`/redoc` 及其资源、`/openapi.json`，正确处理部署前缀和缓存。保留 `/docs/offline` 原有下载行为，主入口直接阅读。示例不得包含实际密钥。Swagger 调试标明会调用真实接口，保留鉴权和 CSRF。
- **验收**　`test_api_docs.py` 和浏览器流程在禁用公网、空缓存下通过，验证前缀部署、文档搜索、资源请求、受保护接口拒绝和合法会话调试，不改变 SSE 流式代理。

### 5B　交付一条可复现的开发者调用链

- **内容**　更新同一指南中的中文与英文内容。提供个人 API Key、权限范围、助手与兼容模型查询、创建对话、发送消息、任务树、结果引用、人工审批、取消、重试和错误码。分别给出 Python、JavaScript、cURL 的最小调用示例。另列 Dify 三类接入、字段映射、Hermes Gateway、出站 A2A、只读检查和正式调用的差别。
- **调用顺序**　列出可用助手 → 建立绑定对话 → 用唯一消息键提交 → 读取 `GET W/conversations/{id}/bootstrap` → 用快照游标和 `Last-Event-ID` 接续会话流 → 按根任务追踪子任务并授权读取结果。最先结束的 Supervisor 回合不代表所有工作已完成。
- **验收**　用仅有目标空间权限的开发账号执行三种示例，故意断网一次后续传到最终结果。`test_agent_api_contracts.py` 对齐 OpenAPI 路径、请求体和响应，覆盖过期 Key、错误空间、无分发、重复提交和撤权。

## 6. 默认部署、数据升级和回退

### 6A　标准安装直接可用

- **落点**　`deploy/docker-compose/{compose.yaml,.env.example,scripts/up.sh,scripts/smoke-test.sh}`、`deploy/kubernetes/charts/cubeplex/{values.yaml,templates/workers.yaml,templates/backend-secret.yaml}`、`workers/{celery_app,readiness}.py` 和安装说明。
- **交付**　移除 Compose 对额外 workers profile 的依赖，Helm 标准安装启用派发器、交互与后台池。提供独立 Broker 实例或独立接入凭据，与事件 Redis 分离。校验数据库迁移、存储、队列、镜像、模型网络、沙箱依赖与停止宽限。API 与消费者使用一致的数据库和密钥。安装器通过受控渠道交付首次初始化密钥，重复安装不重开初始化、不重置既有密钥。内网镜像必须包含运行时和文档的本地资源。
- **验收**　从无公网的新安装启动，执行组件健康检查和真实排队任务。关闭 Broker、派发器或 Worker 后界面给出等待或不可用原因，查询和取消仍可用，服务恢复后无重复外发。API 不代跑队列任务。Compose 和 Helm 分别记录渲染、启动与验收结果。

### 6B　增量迁移与切换

1. **先做可重复演练**。只用隔离的新库和脱敏旧库副本。记录版本、迁移头、各组织/工作空间的资源数量、历史任务状态与待处理外部操作。备份数据库、对象存储、沙箱持久卷及密钥恢复材料，实际还原一次。禁止清空开发库、测试以外的库或替用户创建初始账号。
2. **先扩展结构**。按 1A、1B、2A、2B、2D、4A、4C 的依赖逐项登记新表 public ID 和模型，使用 `alembic revision --autogenerate -m "..."` 生成迁移。数据转换放到独立幂等作业，提供只读预检、分批检查点、数量校验、冲突报告和可重跑入口。禁止修改历史迁移或删除原始授权数据。
3. **处理历史组织**。正常存量组织创建全新的公共空间，保留各私有空间，给现有成员补普通成员关系，明确指定公共空间管理员。缺少管理员时走受控恢复。仅需 Admin 时用现有运维命令，Owner 恢复另行核验并审计。历史个人空间无法可靠识别时不按名字猜测归属。更新仓库根目录下的 `backend/scripts/dev/seed_dev_agent.py`、`scripts/worktree-env` 与 `frontend/packages/web/__tests__/e2e/_helpers/auth.ts`，避免自动注册抢占初始化。
4. **迁移助手**。按原工作空间提示词和有效角色权限生成旧多智能体对话使用的默认助手。没有可解析模型时标出待修复，不能擅自外发。保留原任务版本、旧实例、结果、去重键与流游标，普通对话不绑定助手。存量 Worker 一律保持工作空间私有，不自动提升为组织资源。
5. **切换外部连接**。由管理员在页面核对并登记现有服务、角色、授权名单与凭据。核对旧外部绑定空名单表示无人可用，不能映射成全员。新库仅认数据库记录，禁止运行时读旧 YAML 或双写。核对仍在执行的远端操作后再切换。旧目标或凭据无法证明一致时保留原记录并暂停处理。
6. **切换窗口**。暂停新派发，排空旧消费者或登记未决操作，依次完成备份、结构升级、回填校验、统一版本启动、只读核查、试点任务和恢复流量。清除旧入口依赖后再交付。任何业务连接后续修改均无需重启服务。

### 6C　回退与上线证明

- 建立两套演练记录，分别覆盖首次安装和存量升级。禁止在当前用于体验的空白开发库中完成自动注册演练。
- 任一越权、历史丢失、错误目标外发或重复执行都阻止放行。失败时先暂停受理和外发，保留查询、取消与审计，记录未决操作及最后游标。结构兼容且未产生新格式任务时可恢复旧服务版本。否则恢复同一时间点的数据库、对象存储、卷与密钥材料，隔离新旧队列并人工对账，防止回退重新启用已撤销的凭据。
- 验收报告记录镜像与源码版本、迁移头、各角色身份、测试范围、脱敏任务 ID、授权拒绝结果和恢复耗时。缺少真实供应商、内网模型或部署环境时逐项列为未验证，禁止将模拟结果写成联调成功。

## 实施检查单

### 问题与验收对应关系

| 访谈 | 对应工作 | 验收结果 |
|---|---|---|
| Q1–Q3、Q14 | 2A、2C、3A、3C | 一个工作空间提供多个助手与默认项，成员从页面开始对话 |
| Q4–Q6、Q10 | 2B–2D、4B、4D | 复用资源，自动和点名使用同一授权，资源彼此隔离 |
| Q7、Q21 | 5A、5B | 内网直接阅读，第三方程序完成真实对话与结果获取 |
| Q8–Q9、Q11 | 2D、4A、4D | 对话绑定、任务固定版本、变量独立、权限实时生效 |
| Q12、Q15–Q16、Q19、Q24、Q26–Q27 | 2B、3B、4B–4C、6B | 页面接入、连通性检查、数据库动态生效、多参数、轮换与 A2A |
| Q13、Q17 | 2C、4D | 以后一次决定为准，不增加 SuperAgent 记忆体系，现有历史与权限保持 |
| Q18、Q22–Q23、Q34 | 2D、3A、4A | 组织管理，内网模型无需额外预设即可切换，角色模型各自独立 |
| Q20、Q25 | 4D、6A–6C | 无工作空间白名单，标准部署直接可用且可恢复 |
| Q28–Q31、Q36–Q37 | 1A–1C、6A–6B | 单次初始化、开放注册、公共与个人空间、邀请优先和隐私保护 |
| Q32–Q33、Q35、Q38–Q40 | 1C、2A–2C、3A–3B | 组织统一发布、范围收紧、依赖确认、私有复制与未来空间覆盖 |

### 验证方法和代码交付

- 遵守[工作树隔离](../../worktrees.md)和[测试规则](../../testing.md)。每个编号先写能使错误实现失败的用例，再改代码。后端纯逻辑在 `backend/tests/unit/`，跨模块无外部依赖在 `backend/tests/integration/`，任何数据库、迁移、FastAPI、Redis 或对象存储测试均在 `backend/tests/e2e/`。前文 `test_*.py` 默认指该目录，新增文件为计划项。
- 各阶段只跑相关用例。以下为实施时的示例命令，先确认隔离测试数据库、测试服务、浏览器地址与真实用户环境分离。前端 Playwright 不得复用当前人工体验实例，涉及首次初始化的用例使用独立的一次性部署。日志保存在各目录的 `tmp/`，禁止写入密钥。

```powershell
# backend/，选择当前工作单元的测试
uv run pytest tests/e2e/test_single_tenant_register.py tests/e2e/test_onboarding.py --no-cov 2>&1 |
  Tee-Object -FilePath tmp/agent-center-setup.log | Select-Object -Last 5
uv run pytest tests/e2e/test_agent_roles.py tests/e2e/test_external_agents.py -m "not real_llm" --no-cov 2>&1 |
  Tee-Object -FilePath tmp/agent-center-runtime.log | Select-Object -Last 5

# frontend/，先生成 core 的类型和构建产物
pnpm --filter "@cubeplex/core" build 2>&1 |
  Tee-Object -FilePath tmp/agent-center-core.log | Select-Object -Last 5
pnpm --filter web type-check 2>&1 |
  Tee-Object -FilePath tmp/agent-center-types.log | Select-Object -Last 5
pnpm test:e2e auth-flow.spec.ts workspace-switch.spec.ts --grep-invert "@real-llm" 2>&1 |
  Tee-Object -FilePath tmp/agent-center-web.log | Select-Object -Last 5
```

- 浏览器用例验证登录跳转、CSRF、切换空间、同源文档和 SSE 恢复等真实流程。使用真实内部服务，只替换测试目标之外的最外层依赖。真实 LLM 标记 `real_llm` 或 `@real-llm`，按项目夜间测试流程执行。预提交检查改动范围，完整套件和推送前检查按项目既有门禁执行。
- 每个用户可见改动同步改 `docs/site/docs/` 和 `docs/site/i18n/zh-Hans/docusaurus-plugin-content-docs/current/` 的同路径页面。1 对应 `getting-started/{quick-start,workspace-setup}.md`、`admin/{authentication,members}.md`。2–4 对应 `admin/{models,mcp-connectors,skills-management,sandbox}.md`、`guides/conversations/{basics,model-selection,sandboxes}.md`。5–6 对应 `deployment/{backend-config,docker-compose,kubernetes}.md`。智能体中心新增独立指南时同步两种语言及导航。验证命令、限制、链接、界面术语与截图说明等价，缺图双侧留采集说明。
- 第一项开工工作为 1A 的真实迁移空库、旧库与并发创建首位管理员的用例。最终交付需要六阶段业务证据和全部 40 项决定的覆盖记录。计划本身不代表实现或联调已经完成。
