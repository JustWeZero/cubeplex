---
sidebar_position: 4
title: 后端配置
---

# 后端配置参考

后端使用 [dynaconf](https://www.dynaconf.com/) 配置：一组 YAML 文件加环境
变量，按固定顺序合并。本页是完整的字段参考。[Docker Compose](./docker-compose.md)
和 [Kubernetes](./kubernetes.md) 指南只覆盖跑起来必须设置的少数几个 key，其余
都链接回这里。

## 配置的分层方式

活动环境由 `ENV_FOR_DYNACONF` 决定（部署镜像把它设为 `production`）。对该
环境，dynaconf 会按以下顺序加载并**深度合并**——后面的来源优先：

| 顺序 | 来源 | 是否提交 | 放什么 |
|---|---|---|---|
| 1 | `config.yaml`（`default:` 块） | 是 | 每个 key 的基础默认值。不要改。 |
| 2 | `config.production.yaml`（`production:` 块） | 是 | 生产专属默认值（如 `cookie_secure: true`）。不要改。 |
| 3 | `config.production.local.yaml` | 否（gitignored） | **你的非密钥覆盖**——URL、模式、调优。 |
| 4 | `config.production.secrets.yaml` | 否（gitignored） | **你的密钥**——密码、API key、JWT/CSRF/vault 材料。 |
| 5 | 环境变量（`CUBEPLEX_…`） | — | 最高优先级，可覆盖任何 key。 |

你只需编写第 3–5 层。`local` 与 `secrets` 的拆分纯粹是组织上的（可见 vs 敏感）
——dynaconf 对两者的合并方式相同。

:::note 环境段包裹
两个操作者文件都以环境名为顶层 key，并设置 `dynaconf_merge: true`，使其值
合并到（而非替换）默认值之上：

```yaml
dynaconf_merge: true
production:
  api:
    public_url: "https://cubeplex.example.com"
  auth:
    cookie_secure: true
```
:::

### 两种部署模式如何呈现这些文件

- **Docker Compose** 直接把 `config.production.local.yaml` 和
  `config.production.secrets.yaml` 挂载进后端容器。你直接编辑文件（见
  [Compose 指南](./docker-compose.md)）。
- **Kubernetes** 帮你渲染：`values.local.yaml` 里的 `backend.configOverrides`
  变成 local（ConfigMap）文件，`backend.secrets` 变成 secrets（Secret）文件。
  你不用手写 YAML——见 [Kubernetes 指南](./kubernetes.md#42-backend-非密钥配置)。

## 环境变量

任何 key 都可以被环境变量覆盖：前缀 `CUBEPLEX_`，嵌套层级用**双下划线** `__`
连接。

| 配置 key | 环境变量 |
|---|---|
| `auth.jwt_secret` | `CUBEPLEX_AUTH__JWT_SECRET` |
| `auth.csrf_secret` | `CUBEPLEX_AUTH__CSRF_SECRET` |
| `redis.url` | `CUBEPLEX_REDIS__URL` |
| `sandbox.domain` | `CUBEPLEX_SANDBOX__DOMAIN` |
| `parsers.docling_serve.base_url` | `CUBEPLEX_PARSERS__DOCLING_SERVE__BASE_URL` |
| `social_login.google.client_id` | `CUBEPLEX_SOCIAL_LOGIN__GOOGLE__CLIENT_ID` |

环境变量优先于所有文件，因此适合放你不想落盘的密钥。

## 生产环境必填

以下为空时安装会直接失败。认证签名密钥若使用已知占位符或少于 32 个字符，
后端也会拒绝启动：

| Key | 用途 |
|---|---|
| `auth.jwt_secret` | 签发会话 JWT。`openssl rand -hex 32`；占位符和少于 32 个字符的值会被拒绝。 |
| `auth.csrf_secret` | CSRF 双提交 cookie。`openssl rand -hex 32`；占位符和少于 32 个字符的值会被拒绝。 |
| `auth.vault_key` | 加密 MCP / 凭证 vault 的 Fernet key。 |
| `database.password` | Postgres 密码（与你的基础设施一致）。 |
| `redis.url` | 包含 Redis 密码。 |
| `objectstore.access_key` / `access_secret` | S3 / rustfs 凭证。 |
| `llm.providers.*` | 至少一个可用 provider——见 [LLM Provider 配置](./overview.md#llm-provider-配置)。 |

`sandbox.enabled` 必须为 `true`（agent 工具执行），且需根据 `sandbox.provider`
额外设置对应配置：

- **`cubepod`（部署默认）：** 必须设置 `sandbox.cubepod.base_url` 和
  `sandbox.cubepod.default_template`（默认为 `cubeplex-ubuntu24-desktop`）。
  `sandbox.cubepod.api_key` 可选（若填写则拒绝占位符）。
- **`opensandbox`：** 必须设置 `sandbox.domain`、`sandbox.image` 和
  `sandbox.api_key`（拒绝占位符）。
- **`local`：** 仅用于本地开发与测试（直接在后端进程所在目录中执行命令，
  无容器隔离）；不需要外部地址或 API key。

要开启 `sandbox.volume.enabled`，请在挂载的 `config.production.local.yaml` 中保留
`dynaconf_merge: true`，在 `production` 下设置 `sandbox: {enabled: true, volume: {enabled: true}}`。
直接设置 `CUBEPLEX_SANDBOX__VOLUME__ENABLED` 可能会覆盖必需的 `sandbox.enabled`，
导致后端无法启动。

---

## 部署与 API

```yaml
deployment:
  mode: single_tenant     # single_tenant | multi_tenant
api:
  host: "0.0.0.0"
  port: 8000
  public_url: "https://cubeplex.example.com"
  transport_shutdown_timeout_seconds: 10
public_base_url: "https://cubeplex.example.com"
frontend_base_url: "https://cubeplex.example.com"
```

| Key | 默认 | 说明 |
|---|---|---|
| `deployment.mode` | `single_tenant` | `single_tenant` 首次注册时自动建一个 org（OSS）。`multi_tenant` 每个用户一个 org（云端）。 |
| `api.host` / `api.port` | `0.0.0.0` / `8000` | 容器内绑定地址。 |
| `api.public_url` | `""` | 客户端访问后端的 URL。有反代时用**反代**的 URL。 |
| `api.transport_shutdown_timeout_seconds` | `10` | 进入 Agent drain 前，等待 HTTP 请求和 SSE 流关闭的最长时间。 |
| `public_base_url` | `http://localhost:8000` | 用于生成绝对 URL（OAuth 重定向等）。 |
| `frontend_base_url` | `http://localhost:3000` | 后端重定向浏览器的目标。 |

### 内网接口文档

选择工作空间侧边栏中的**开发者文档**，或在 Web 站点打开 `/docs/guide`，即可在浏览器直接阅读。
按 `/` 搜索路径或字段，选择接口可查看参数和响应。

在指南的**接入多智能体会话**中，从 `GET /api/v1/ws/{workspace_id}/superagents` 选择可用助手。查看助手的 `/{agent_id}/workers`，用空间前缀下的 `/superagent-models` 查询兼容模型。在受信任的主机设置 `CUBEPLEX_API_URL`（含代理前缀的站点地址）、`CUBEPLEX_WORKSPACE_ID`、`CUBEPLEX_SUPERAGENT_ID` 和 `CUBEPLEX_TOKEN`。复制 Python 3、JavaScript（Node.js 22+）或 cURL（7.82+，PowerShell 7.3+）示例。每次运行都会提交真实的订单复核测试，可能产生费用。请使用有权委派复核 Worker 的测试助手。

示例绑定会话，用唯一消息键提交，读取 `bootstrap` 后用 `Last-Event-ID` 接续会话流。示例会主动断开连接并按 `root_task_id` 刷新任务图。核对所有可见任务，包括 Supervisor 结束后才完成的子任务。用同一成员身份读取各项 `result_ref`，权限变化后清除失效结果。人工审批、取消、重试和远端连接检查见指南中的任务和外部服务章节。

在隔离测试环境中装好三种客户端后，从 `backend/` 运行 `uv run pytest tests/e2e/test_agent_api_contracts.py --no-cov` 即可复验。用例使用 HTTP、成员密钥和固定的检查点输出。重连后应同时收到 “Supervisor finished” 和 “Specialist evidence”，撤权后读取旧结果应返回 HTTP 404。该测试不会调用真实模型或外部 Worker 服务。

服务端集成时，以目标工作空间的成员登录，向 `/api/v1/me/api-keys` POST `{"label":"integration"}`。可选的 `expires_at` 须为带时区的 ISO 8601 未来时间。已有密钥和未传此字段的新密钥不会自动到期。设有到期时间的密钥不能签发其他密钥。将仅显示一次的 `token` 存入密钥库，调用时发送 `Authorization: Bearer <token>`。密钥继承持有人的全部成员权限，请使用仅能访问目标空间的账号。调用 DELETE `/api/v1/me/api-keys/{key_id}` 撤销。过期密钥在删除前仍占用十个名额中的一个。

从指南打开 `/docs` 可使用 Swagger UI，打开 `/redoc` 可查阅接口说明，
从 `/openapi.json` 可获取接口定义。脚本、样式和图片均由后端提供，无需访问公网。
Swagger 的 **Try it out** 会向当前部署发起真实请求，建议先用 `GET /health/live` 检查连通性。
调用受保护接口时，请使用已在同一主机登录的浏览器。写操作会读取当前 CSRF Cookie，
并将其值放入 `X-CSRF-Token` 请求头。
如果反向代理会去掉 URL 前缀，请将 ASGI 的 `root_path` 设为该前缀，并转发上述路径
及其子路径，包括 `/docs/oauth2-redirect`、`/api` 和 `/health`。例如，前缀为 `/intranet` 时，
打开 `/intranet/docs/guide`。请勿缓存页面和接口定义，升级后允许浏览器重新验证本地资源。

如果同事无法访问后端，请在 Swagger UI 选择**下载离线接口手册**，或通过
`GET /docs/offline` 下载。只需复制 `cubeplex-api.html` 这一个文件，用已启用
JavaScript 的浏览器双击打开。文件内含中英文接入指南和 OpenAPI 定义。按 `/`
搜索路径、字段或主题，例如 `result_ref`。选择**导出 OpenAPI** 可得到 JSON。
手册不会调用 API。

自建客户端时，可在手册中查看受理、快照、任务图和结果的数据结构。首次连接会话流时，
将快照的 `cursor` 填入 `Last-Event-ID`。Supervisor 的原任务完成后继续接收事件。
用 `root_task_id` 对可见任务分组。委派的子任务用 `parent_task_id` 指向父任务。
同一实例上的后续汇总任务用 `follows` 指向原任务。分别用各个已完成任务自己的
`result_ref` 读取结果。

无需启动后端也可生成两个文件。请使用与部署环境相同的版本、配置和已安装扩展。

```bash
# 已安装依赖的源码环境，在 backend/ 下运行
uv run --frozen cubeplex export-api-docs --output-dir ../tmp/exports

# 后端镜像内，在 /app 下运行，输出目录需可写
python -m cubeplex.cli export-api-docs --output-dir /tmp/exports
```

两条命令均写出 `cubeplex-api.html` 和 `openapi.json`。升级或更换扩展后请重新生成。
文件包含当前版本的接口信息，请仅向需要的同事分发，示例中勿填入个人密钥或会话 Cookie。

## 认证与会话

```yaml
auth:
  jwt_secret: "…"          # 必填
  csrf_secret: "…"         # 必填
  vault_key: "…"           # 必填（Fernet key）
  cookie_secure: true      # 纯 HTTP 必须设为 false
  jwt_lifetime_seconds: 2592000
  cookie_samesite: "lax"
  password_policy: "high"  # high | low
  rate_limit:
    login_per_minute: 5
    register_per_minute: 3
  email_verification:
    enabled: "auto"        # auto | true | false（auto = 仅当 email.backend == smtp 时开启）
    code_length: 6
    code_ttl_seconds: 600
    max_attempts: 5
```

| Key | 默认 | 说明 |
|---|---|---|
| `auth.cookie_secure` | `true`（生产） | **纯 HTTP 下必须设为 `false`**，否则浏览器会静默丢弃 auth cookie。 |
| `auth.jwt_lifetime_seconds` | `2592000` | 会话时长（30 天）。 |
| `auth.cookie_name` / `csrf_cookie_name` | `cubeplex_auth` / `cubeplex_csrf` | Cookie 名。 |
| `auth.password_policy` | `high` | `high` 强制更强的密码；`low` 放宽。 |
| `auth.rate_limit.*` | 5 / 3 每分钟 | 登录 / 注册限流。 |
| `auth.email_verification.enabled` | `auto` | OTP 邮件验证；`auto` 仅在配置了 SMTP 邮件时开启。 |

## LLM providers

完整字段参考——providers、preset、`default_model` / `fallback_models`——见
[LLM Provider 配置](./overview.md#llm-provider-配置)。这里补充配置层定义的两项：

```yaml
llm:
  model_presets:
    tiers:
      lite: { enabled: true, primary: "provider/model-id", fallbacks: [] }
      pro:  { enabled: true, primary: "provider/model-id", fallbacks: ["provider/backup"] }
    default_preset: pro
```

`model_presets` 把 lite/flash/pro/max 分层预设写入系统 org 的设置（即模型选择器
里用户可选的项）；每个分层是一个主模型 ref 加有序 fallback。`default_preset`
是未选择时使用的分层。

## 数据库、Redis 与对象存储

```yaml
database:
  host: "postgres"        # Docker/K8s 服务名
  port: 5432
  user: "cubeplex"
  name: "cubeplex"
  password: "…"           # 必填
  pool_size: 10
  max_overflow: 20
redis:
  url: "redis://:<password>@redis:6379/0"   # 必填
  key_prefix: "cubeplex"
objectstore:
  provider: "s3"          # s3 | oss
  endpoint: "http://rustfs:9000"
  bucket: "cubeplex"
  region: "us-east-2"
  access_key: "…"         # 必填
  access_secret: "…"      # 必填
```

使用内置基础设施时，`database.host`、`redis.url`、`objectstore.endpoint` 指向
集群内的服务名——除非你改了服务名或用外部后端，否则不要动。Postgres 必须是
`pgroonga + pgvector` 镜像（conversation-search 会执行 `CREATE EXTENSION`）；
内置 chart 已经用了它。

## 独立会话 Worker

多智能体默认开放。数据库迁移后 Compose 和 Helm 用同一镜像启动 API、派发器和两个消费池。消息队列和事件 Redis 分别使用独立的存储和凭据。每套部署应使用独立的 `redis.key_prefix`。Helm 使用外部 Broker 时，将 `workers.brokerSecret` 设为含 `broker_url` 的 Secret 名称，轮换后重启 API 和执行进程。

启动后运行 `deploy/docker-compose/scripts/smoke-test.sh` 或 `deploy/kubernetes/scripts/smoke-test.sh`。两者都会验证本地文档资源，并从两个消费池检查迁移后的派发表、Redis、Broker 和对象存储桶。脚本通过无认证 HEAD 请求检查沙箱网关和明确配置的 `multi_agent.allowed_model_base_urls`，列表为空时跳过模型探测。另用真实任务验证模型访问与沙箱执行。

在一次性测试环境中停止派发器，提交消息，刷新任务面板，核对 `GET /api/v1/ws/{ws}/tasks/{task_id}` 的 `queue_wait`。派发前为 `dispatcher`，等待队列确认时为 `broker`，等待执行进程接单时为 `worker`。这些信息不能单独证明组件故障。分别停止 Broker 和对应消费池重复测试。取消一项排队任务，恢复服务后确认取消有效，另一项仅生成一次结果。API 不代跑排队任务。

会话、任务和收件箱恢复不再读取部署中的工作空间白名单。派发器每批检查最多 32 条延期投递，只恢复有效会话中仍有权限的任务。调整助手分发范围或成员权限后，旧游标可能收到 HTTP 409 或 `snapshot_required`。清除本地消息、任务和审批缓存，重新读取 `/bootstrap` 后再续传。撤权不会删除历史，只有仍获授权的记录可读。

主助手和专业角色按当前空间与实际操作者解析连接和实例变量。Skill 版本或 MCP 工具指纹不匹配时请重新发布。个人凭据缺失时由使用者自行授权，系统不会借用发布者的 OAuth。自动汇总只可读取已投递的证据。

- **Linux 开发** — 设置 `CUBEPLEX_MULTI_AGENT__BROKER_URL`。在 `backend/` 下用不同终端分别运行 `make dispatcher`、`make worker` 和 `make start`。开发池消费全部五个队列，满载时没有预留的交互槽位。

#### 主智能体升级与回退

全新 Compose 配置示例为版本一致的部署开启 `multi_agent.supervisor_ready`。存量部署和 Helm 默认关闭。升级时为所有 API 副本设置 `CUBEPLEX_MULTI_AGENT__SUPERVISOR_READY=false`（Helm 使用 `backend.env`）。新的自主目标和试运行返回 HTTP 409。原收据、审批、核实和仅汇总模式会话仍可用。

1. 备份数据库和凭据密钥，用新镜像运行 `alembic upgrade head`。保留旧队列的消费者，直到原有命令完成。不要改写旧草稿和任务快照。
2. 部署新版 API、调度器、两组执行进程和前端。确认版本一致，并用 `python -m cubeplex.workers.monitor` 核对下列队列。之后再将开关改为 `true` 并重启 API 副本。
3. 回退时先改为 `false` 并重启 API。保留当前服务排空在途工作。将排空前后的监控输出及以下只读清单保存到限制访问的事件记录中。

```sql
SELECT a.workspace_id, a.task_id, a.id AS attempt_id, a.status, a.deadline,
       op.id AS operation_id, op.state, op.remote_id
FROM execution_attempts a
LEFT JOIN external_operations op ON op.attempt_id = a.id
WHERE (a.queue LIKE 'flow.%' AND a.status IN
       ('queued','running','waiting','blocked','preparing','reconciling'))
   OR op.state = 'unknown'
ORDER BY a.workspace_id, a.id;
```

以原身份处理未决审批。对结果未知的操作，查看 `GET /api/v1/ws/{ws}/tasks/{task_id}/external`，由获授权者调用 `POST /api/v1/ws/{ws}/tasks/{task_id}/reconcile`，用 `query` 查询或用 `record` 附依据登记。禁止重发。仍有不确定操作时，保留兼容版本提供核实入口。清单和队列排空后才回退程序，保留扩展表和历史。禁止降级数据库或为排空扩大授权。

Compose 和 Helm 分别用独立的池消费 `interactive,flow.interactive,host.interactive` 和 `agent,external,background,maintenance,flow.agent,flow.external,host.agent`。还需单独预留模型并发额度。通过 `/health/ready` 检查 API。运行 `docker compose ps` 或 `kubectl get pods`，查看 `dispatcher` 的派发进度与 broker 连通性，以及 `interactive` 和 `worker` 的 Celery 响应。Worker 就绪后仍须取得数据库租约才能执行。

使用 `POST /api/v1/ws/{ws}/conversations?multi_agent=true&superagent_id={id}` 指定已发布助手，设有空间默认助手时可省略 `superagent_id`，再向 `/api/v1/ws/{ws}/conversations/{id}/messages` 提交 `{"client_message_id":"request-1","content":"Hello","agent_id":"supervisor"}`。默认主智能体为 `supervisor`，也可从 `GET /api/v1/ws/{ws}/superagents/{id}/workers` 选择已授权的 `agent_id`。回执包含 `run_id`、`instance_id`、`task_id` 和 `attempt_id`。`instance_policy` 默认为 `auto`。使用 `new` 创建独立上下文，或用 `reuse` 配合从 `GET /api/v1/ws/{ws}/conversations/{id}/instances` 取得的 `recipient_instance_id` 复用实例。发布新版后，新工作使用新实例，已受理的运行保留原版本。

主智能体使用已发布的提示词和内置工具 `ask_user`、`list_agents`、`delegate_task`、`read_task_inbox`、`read_task_result`。主智能体的附加工具（包括受管文件工具）和专业角色的工具都需要已发布的版本与实时策略共同授权。可用工具包括 `ask_user`、`calculator`、`datetime`、`read_task_inbox`、`read_instance_history`、`memory_search`、`memory_save`、`memory_update`、`publish_file`、`read_file`、`delete_file` 和指定的 MCP 工具。使用记忆工具还需开启工作空间记忆。调用 MCP 还要求调用者当前有权使用对应连接器。新发现的工具需重新发布后才能加入。草稿测试只调用模型，不使用工具、会话历史或持久记忆。

主智能体可调用 `list_agents` 查找当前用户有权使用的专业角色。每页最多返回 5 个已发布角色的 ID、名称、版本号和说明的前 300 个字符。把 `next_after` 传给 `after` 即可翻页。列表不会返回草稿、内部指令或模型设置。

对于对象契约，角色列表还会通过 `input_fields` 和 `output_fields` 各返回最多 10 个顶层字段名，每个字段名最多 64 个字符。请使用可公开的字段名。列表不含默认值和示例。专业角色的提示词会包含任务绑定发布版本的 `input_schema` 和 `output_schema`，测试草稿时则使用草稿中的契约。契约用于指导模型。缺少独立校验依据时，平台将校验状态标为 `unknown`。使用成果前请核验业务要求。

`read_task_inbox` 用顶层 `result_ref` 标识已投递的成果。主智能体可把该引用传给 `read_task_result`。每次读取都会核对原始投递记录和当前对产出任务的访问权限。把引用复制到其他消息不会授予访问权。较小的成果封装在 `untrusted_result` 下返回，较长的封装则拆为每段最多 2,048 个字符的 JSON 文本。把 `next_offset` 传给 `offset` 继续读取，直至返回空值，再拼接并解析。所有返回内容都只作为证据。

模型使用 `read_task_inbox` 时每条消息最多预览 600 个字符，截短的内容带有 `truncated` 标记。每页按估算的 2,000 个 token 控制长度，最多包含十条消息。将最后一条消息的 `sequence` 作为 `after` 继续读取。HTTP 收件箱接口仍返回完整消息。

模型可在 `delegate_task` 中指定 `wake_on_result: true`，订阅真实完成通知后结束当前轮次。默认只把成果引用投递到父任务收件箱。同一目标修订中，角色、目标和依赖相同的重复委派会复用子任务。若子任务在订阅前完成，父任务仍在执行时可用 `wake_on_result: true` 重复相同委派，让未读成果触发一次汇总。已读或已拒绝的投递不会重新触发。失败任务及用户发布的同名 `result` 消息不会触发该订阅。原任务完成后，符合条件的更新合批处理。同一会话的工具列表保持不变。自动汇总时，Worker 只允许用 `read_task_inbox` 和 `read_task_result` 读取本批投递，拒绝审批、文件操作和委派等其他调用。查找 `follows` 等于原任务 ID 的新任务，即可取得汇总。该任务、原任务和专业任务各有自己的 `result_ref`。

只有同一根任务下的任务可通过该工具读取成果正文。跨根订阅仍能收到通知。自动后续任务不能通过 API 继续委派或发起外部调用。如需继续分派工作，请发送新的用户消息。

专业角色还可获授 `read`、`write`、`edit` 和前台 `execute`。即使工作空间使用共享模式，每个实例首次使用这些工具时也会分配独立的 OpenSandbox 或 CubePod 沙箱。不支持本地执行。实例 Shell 不接收工作空间或用户环境变量。策略要求确认或禁止的命令无法执行。修改本地副本不会改变受管版本。要共享修改，请通过 `publish_file` 提交预期版本。

清理程序会在等待期间保留私有文件，成功后保留 7 天，失败或取消后保留 14 天。复用实例时，所有保留期届满后才清理。请为保留期内运行的容器预留资源。启用持久卷可在容器丢失后保留文件。如果 OpenSandbox 无法删除孤立卷，运维人员需自行回收。受管版本单独存储。

重试须使用相同的 ID、内容和路由字段。重试时更换目标会返回 409。现有单智能体会话行为不变。

发生故障时，API 不会代跑排队任务。`multi_agent.max_queued_per_workspace` 默认为 32 条排队或等待启动的交互及智能体请求。队列满后，新请求返回 429，查询和取消仍可用。派发器恢复后会核对每次尝试已保存的截止时间。回退前先暂停接收新任务，排空或取消剩余任务后再停止派发器和 Worker。保留历史和待派发记录。

### 适配器凭据

在目标部署的后端容器中运行运维命令。API 和 Worker 必须使用同一数据库和 `auth.vault_key`。将 `cubeplex` 替换为预期数据库名，将 `acme` 替换为工作空间所属组织的 slug。命令会核对配置和实际连接的数据库名，无法用此参数切换数据库。

在不回显的提示符下输入令牌原文。每个 Dify 应用、Hermes 服务或需要认证的 A2A 服务使用独立名称。

```bash
docker compose exec backend python -m cubeplex.cli admin adapter-credential \
  --database cubeplex --org-slug acme --name writer
```

命令只输出新建的 `cred-…` 引用。智能体中心在连接页面独立管理密钥，不读取 YAML 中的旧引用。重复创建同名条目会失败。若要保留引用并轮换令牌，将下面的 `cred-example` 换成现有引用。非交互运行时关闭容器 TTY，使用 `--token-stdin` 从受保护的文件或密钥管理器读取单个令牌。

```bash
docker compose exec -T backend python -m cubeplex.cli admin adapter-credential \
  --database cubeplex --org-slug acme --rotate cred-example --token-stdin < /run/secrets/writer
```

在 Kubernetes 中运行同一条 `python -m cubeplex.cli` 命令，交互输入时在前面加上 `kubectl exec -it POD -c backend --`，从标准输入读取时使用 `kubectl exec -i POD -c backend --`。省略 `Bearer ` 前缀。请勿将令牌写进命令行参数、YAML 或日志。轮换只接受指定组织内的 `agent_adapter` 条目，会影响使用该引用的所有绑定。

命令先验证现有令牌可解密，失败时保留原值。如果还要轮换凭据库密钥，请在 API 和所有 Worker 上部署以逗号分隔的密钥列表，新密钥排在首位。所有受影响的条目完成重新加密前，保留旧密钥。

### 离线部署

1. 将应用、基础设施、沙箱和可选解析器所需的确切版本镜像、模型权重及启动时下载的文件预装或放入内网镜像仓库。准备内网 DNS、存储，以及与实时事件缓存分开的专用 Redis broker。
2. CubePlex 和 Dify、Hermes、A2A 服务本身都要使用内网模型。核对辅助模型、嵌入服务、知识源、工具、插件和工作流节点。移除所有服务的公网备用地址，停用不需要的集成。
3. 将 `mcp.icons.fetch_remote` 和 `mcp.icons.allow_remote` 设为 `false`。使用 `mcp.outbound_policy: disabled` 关闭 MCP 出站请求，或用 `allowlist_only` 仅允许指定的内网主机。构建前端时设置 `NEXT_PUBLIC_MCP_ALLOW_REMOTE_ICONS=false`。运行时变量无法修改已编译的浏览器代码。前端 Dockerfile 已设置 `NEXT_TELEMETRY_DISABLED=1`。
4. 设置 `tracing.enabled: false`，Compose 不加载 Tempo 叠加配置，Helm 设置 `tempo.enabled: false`。移除对外遥测导出配置，并检查各接入服务自身的遥测设置。
5. 在网络边界禁止应用、Worker、沙箱和外部服务访问公网。断开公网后，验证草稿测试、一次任务委派及结果读取。检查被拒绝的流量和浏览器请求，排查遗漏的依赖。仅限制模型地址无法隔离工具或其他服务。

### 内网 CA 证书

使用私有模型时，按[提供商与模型预设配置](./overview.md#llm-provider-配置)填写内网 API 基础地址和实际提供的模型 ID，备用模型也只使用内网服务。下面的地址名单限制已配置提供商的调用，无法用来注册模型。两处的基础地址须一致，包括端口和路径。

在 Compose 本地 YAML 的 `production` 下或 Helm 的 `backend.configOverrides` 下添加以下字段。

```yaml
multi_agent:
  allowed_model_base_urls: ["https://model.intra:8443/v1"]
  ca_file: /etc/cubeplex/intranet-ca.pem
```

将 PEM 格式的 CA 公共证书以只读方式挂载到 API、派发器和两个 Worker 池中的上述路径，再重启各服务。不要将 CA 私钥放到这些主机上。也可以用 `CUBEPLEX_MULTI_AGENT__CA_FILE` 指定每个容器内的文件路径。请使用主机名与服务器证书匹配的 HTTPS 地址。

- 在 API 与 Worker 上将 `CUBEPLEX_MULTI_AGENT__TRUSTED_ENDPOINTS` 设置为精确基地址的 JSON 数组，例如 `["http://127.0.0.1:9999/","http://127.0.0.1:8642","https://dify.example.com/v1"]`。默认值为 `[]`。例外仅匹配指定协议、主机、端口及基路径。回环地址只接受字面值 `127.0.0.1`，公网服务必须使用 HTTPS。允许回环前请确认服务位于同一网络命名空间。HTTP 会明文传输数据和密钥。检查与调用均拒绝重定向并校验 DNS 结果。若出站 A2A 服务允许匿名访问，创建时可留空密钥，检查与调用均省略 Authorization 请求头。Dify 与 Hermes 仍需密钥。
- `ca_file` 在 HTTP 客户端默认信任的根证书之外，为 Dify、Hermes 和出站 A2A 增加信任。设置 `allowed_model_base_urls` 后，原生多智能体调用、摘要和草稿测试也使用该证书。单智能体对话、模型发现和通用提供商检查仍使用各自的信任配置。
- 客户端仍校验证书链与主机名，忽略环境代理并拒绝重定向。配置的证书文件不可读或无效时，受影响的客户端会在发送请求前停止。省略该设置可使用默认信任库。TLS 失败后不会改用明文 HTTP 重试。
- 在隔离测试环境的 `backend/` 下运行 `uv run pytest tests/e2e/test_multi_agent_tls.py --no-cov`，通过临时 CA 和回环 HTTPS 服务验证客户端。随后使用草稿测试和已获授权的外部任务核实实际内网服务。

### 内网慢模型

为 API、派发器和两个 Worker 池设置相同的配置并重启。以下示例允许本地模型连续静默 660 秒，每次尝试总计可用 20 分钟。

```bash
export CUBEPLEX_MULTI_AGENT__ALLOWED_MODEL_BASE_URLS='["http://model.intra:8080/v1"]'
export CUBEPLEX_MULTI_AGENT__MODEL_READ_TIMEOUT_SECONDS=660
export CUBEPLEX_MULTI_AGENT__ATTEMPT_TIMEOUT_SECONDS=1200
```

Compose 会将上面三个变量和 `CUBEPLEX_MULTI_AGENT__CA_FILE` 传入四个服务。要沿用挂载的 YAML 或应用默认值，请取消设置对应变量，避免赋空字符串。修改后用原有的 Compose 文件 执行 `up -d --force-recreate --no-deps --pull never backend dispatcher interactive worker`。Helm 部署请把变量写入 `backend.env`，也可在 `backend.configOverrides.multi_agent` 中设置相应字段。环境变量优先。

Compose 的 `WORKER_STOP_GRACE_SECONDS` 默认为 1320 秒。将该值设为任务时限加至少 60 秒，留出 Celery 清理时间。若小于这个下限，派发器和 Worker 会拒绝启动并提示所需秒数。Helm 会从 `workers.terminationGracePeriodSeconds`、960 秒和任务时限加 120 秒中取最大值。

- 读取超时默认为 600 秒，限制 OpenAI 兼容服务返回首批字节前的等待时间，以及相邻两次读取之间的间隔。单独调整读取超时会保留原有的模型选择和重试行为。
- 每次尝试默认从受理起计时 900 秒，包含排队、多轮推理、工具调用和等待审批。任务满足启动依赖后重新计时。显式重试会创建新的尝试。续租不会延长数据库中的截止时间。Celery prefork 硬时限额外留出 60 秒收尾，Redis 消息可见性超时为硬时限的两倍。
- 设置地址列表后，原生 Worker、摘要和草稿测试只调用明确列出的 OpenAI Chat Completions 或 Responses 基础地址。主模型和所有备用模型都要列出，路径须完全一致，末尾斜杠可省略。空列表禁止调用任何模型。未设置列表时保留原有提供商行为。单智能体会话和外部适配器的 HTTP 配置不受影响。网络隔离仍需另行部署。
- 设置地址列表后，客户端忽略环境代理、拒绝重定向并禁用 SDK 自动重试。仅当服务明确返回限流、模型不存在或上下文超长时，才会尝试另一个已获准的模型。

草稿测试和后台摘要在开始推理前释放数据库连接。草稿测试的调用方断开后，API 会关闭与模型服务的连接。超时或断线后，远端推理可能仍在运行，请核对模型服务状态和执行结果后再决定是否重试。

启用地址列表时，每条 Chat Completions 流只使用一个生成 ID 和一个候选项（索引 0）。使用 Responses 时，按顺序发送各输出项，保持标识一致，函数调用参数须为完整 JSON 对象。以 `response.completed` 结束，状态为 `completed`，并附上与分片一致的输出。断流或收到 `response.incomplete` 会使该次尝试失败，不会执行工具。

使用 Chat Completions 时，请通过 `reasoning_content` 或 `reasoning` 返回思考内容。多智能体检查点可为模型回放保留私有推理，公开消息历史、启动快照、SSE 和成果均不返回这些内容。启用地址列表后，Worker 也会过滤跨片段的 `<think>…</think>` 内容。每个工具索引的首个片段须带完整调用 ID 和函数名。参数可分片，拼接后须是完整的 JSON 对象。回答被截断、思考标签未闭合或工具调用格式错误都会使该次尝试失败。

无需加载模型权重即可验证传输行为。请使用隔离的测试数据库、Redis 和专用 broker，配置上述超时后在 `backend/` 下运行以下命令。本机回环服务会在首字前或流中静默 604 秒，并在两轮委派中分别等待 604 秒和 302 秒。若只检查协议，可将参数改为 `0.2`。

```bash
WORKER_MODEL_PROBE_SECONDS=604 uv run pytest -s tests/e2e/test_worker_model_protocol.py --no-cov
```

要通过 API 验证发现角色、委派、读取成果和单独汇总，请在同一隔离环境运行以下命令。本地 HTTP 服务为每次模型流式回复设置 0.5 秒延迟。测试会启动 Celery Worker，等待配置的合批窗口结束，并验证在生成过程中停用专业角色会阻止发布，已交付的汇总仍可查看。

```bash
SUPERVISOR_MODEL_PROBE_SECONDS=0.5 uv run pytest -s tests/e2e/test_supervisor_model_protocol.py --no-cov
```

#### 通过 Web 前端测试角色草稿

`POST /api/v1/ws/{ws}/agents/{id}/test` 在生成结束后一次性返回 JSON 答案。Next.js 代理默认最多等待 1,260 秒，涵盖从等待首个 token 到接收完整响应的全过程。该总时限仅适用于草稿测试。上面的模型读取超时则限制相邻两次读取之间的间隔。

可在前端环境或 Compose 的 `.env` 中设置 `CUBEPLEX_AGENT_PREVIEW_TIMEOUT_SECONDS`，也可在 Helm 中设置 `frontend.agentPreviewTimeoutSeconds`。取值为 1 到 3,600 的整数，单位为秒。无效值会回退到 1,260 秒。重新创建前端容器使配置生效。请为客户端、Ingress 和沿途其他反向代理设置更长的超时时间。空闲超时过短会导致连接在收到 JSON 前关闭。

客户端断开或达到时限时，前端会取消上游请求。前端代理超时返回 HTTP 504，不会自动重试 POST 请求，也不会跟随重定向。

### 监控和排空 Worker

在派发器容器内运行 `python -m cubeplex.workers.monitor`。每次输出一份 JSON 快照，列出响应的 Worker、监听队列和数据库中各队列的统计值。没有响应、排队任务没有消费者、领取超时、租约过期、运行等待核对、执行结束后外部操作结果不明（`external_unknown`）或探测失败时，命令以非零状态退出。繁忙的开发 Worker 可能错过 3 秒响应窗口。连续失败时，请结合派发器就绪状态和数据库核实。

通过 `pending` 和 `in_transit` 观察积压。`expired_deliveries` 包含已取消的投递。`failure_rate` 是数据库保留的失败尝试数除以已完成和失败尝试的总数。日志中的 `worker_redelivery` 表示重新派发，`worker_rejected` 包括重复投递，`worker_claim` 记录排队及派发到领取的毫秒数，`worker_model` 记录上下文就绪到模型首段文本的耗时，`worker_usage` 记录输入和缓存 Token，`summary`、`external_call` 和 `sandbox_create` 记录摘要、外部调用与沙箱创建耗时。多种任务同时排队时，Redis 优先级最低的是维护队列的摘要任务。

关闭准入后，保持消费者运行，直到 `queued`、`active`、`waiting`、`pending`、`in_transit` 和 `reconciling` 全部归零。外部操作结果不明时先核对再重试。重启上一个兼容版本的镜像后，检查保留的会话。

在隔离环境中演练时，配置专用测试数据库和 Redis broker，在 `backend/` 下运行 `WORKER_PROBE_TURNS=20 uv run pytest -s tests/e2e/test_worker_latency.py --no-cov`，无需另启派发器。测试启动五个 Worker，让四个子任务保持忙碌、六个排队，写入 1000 条内部消息，并在关闭准入后检查取消结果。报告给出替代模型下从请求到快照显示回答的 P95，以及 Supervisor 忙碌时的独立样本。首字增幅 20% 的目标需要在夜间真实模型测试中评估。

### 升级和排空异步工具作业

1. 备份 PostgreSQL 和保管库密钥。保持 `tool_jobs.enabled` 为默认值 false。在新版后端执行 `alembic upgrade head`，确认 `SELECT version FROM cubepi_schema_version;` 返回 5。还要确认安装的 CubeLoop 支持 `HostWait` 和 `ResumeExecutionRequest`，仅凭数据库版本无法判断。
2. 先升级派发和恢复进程，再升级 API 和 Worker。旧 Worker 继续消费原队列。仅兼容的 Worker 可订阅 `host.interactive` 和 `host.agent`。在派发器内运行 `python -m cubeplex.workers.monitor`，确认两个队列均有消费者。开启提交前完成所有旧派发器的替换。
3. 在兼容部署中设置 `CUBEPLEX_TOOL_JOBS__ENABLED=true` 并重启进程。试运行一个作业，确认只收到一份回执、运行可以挂起、结果能交给原调用方。两个 host 队列分别与对应的原队列共享容量。
4. 回退时，在所有进程中设置 `CUBEPLEX_TOOL_JOBS__ENABLED=false`，平稳替换仍在受理提交的实例。新作业提交和回执接管将被阻止，普通工具仍可使用。保留兼容的 API、派发器、Worker、回调设置、保管库密钥和检查点存储，继续处理已受理作业。已发出的写入仍可能完成。
5. 在派发器内运行 `python -m cubeplex.workers.monitor --jobs`。这份只读清单覆盖所有工作区，请限制访问。按 `job_id` 和 `attempt_id` 比较多次清点结果。检查 `resume_pending`、按 `event_at` 计算的待交付时长，以及 `monitor_expired` 或 `worker_expired` 标记，找出恢复积压。干预前先检查消费者和派发器健康状态。对标记为 `manual_review` 的记录，核对原回执和服务商审计记录。提交结果不明时切勿重发。清单为空且队列排空后才可停止兼容进程。若作业无法结束，保留清单和兼容环境以便核对。不要降级存储或重放消息。

### 任务控制和消息

通过 `GET /api/v1/ws/{ws}/tasks/{task_id}` 查询当前尝试、目标修订、状态和可用成果。下表路径追加到此 URL，POST 使用 JSON 请求体。

| 方法和路径 | 字段和行为 |
| --- | --- |
| POST `/delegate` | 提供 `client_message_id`、`content` 和 `agent_id`。子任务使用独立实例，最多委派三级。可选的 `start_after` 和 `submit_after` 数组填写同一任务树中已有的任务 ID，分别限制启动和提交成果。 |
| POST `/cancel` 或 `/retry` | 提供 `attempt_id` 和 `goal_revision`。取消覆盖子树，单独停止生成会保留已委派的任务。失败任务可使用原角色版本重试，最多三次。 |
| POST `/revise` | 提交未完成任务的 `attempt_id`、`goal_revision` 和新 `content`，增加目标修订并替换当前尝试。对已完成任务请发起追问。 |
| POST `/subscribe` | 提供 `source_task_id`，可选填 `topic` 和 `after`。默认游标为零。使用 `result` 主题订阅已完成的成果。 |
| POST `/publish`、`/request` 或 `/reply` | 提供 `client_message_id` 和 `content`，可用 `expires_at` 指定带时区的过期时间。发布另填 `topic`，定向请求另填 `recipient_task_id`，唯一回复另填 `request_id`。定向消息无需订阅。 |
| GET `/messages?after=0` | 每次最多读取 100 条有权查看的收件箱消息。将最后一条的 `sequence` 作为 `after` 继续读取。订阅后请从该订阅的 `after`（默认 0）重新读取，按 `message_id` 去重。补投消息保留发布时的序号，可能排在已读位置之前。多个订阅命中同一消息只入箱一次，普通消息不会重启失败任务。 |

Worker 读取任务消息或成果后，后续模型调用、工具操作、检查点和输出都要重新验证来源。撤销访问权限、修改来源目标或消息过期会阻止受影响的工作继续执行。已交付的答复不会被撤回，未读取该材料的工作可继续执行。

有权读取的收件任务完成后，订阅更新可在同一实例上启动关联的后续任务。合批最多等待 60 秒，且不超过执行时限的一半，按整秒向下取整。等待时间计入执行期限。例如，时限为 30 秒时等待 15 秒。定向请求或回复会让该批次立即进入可派发状态。队列容量恢复后，派发器补投延期消息。Worker 读取前会再次核对权限和有效期。自动生成的成果不会再次触发自动执行，原任务保留原有成果。专业角色需在发布版本和当前策略中都允许 `read_task_inbox`。外部任务和入站 A2A 任务需要新的明确请求，收件箱投递不会授权再次调用适配器。

## Sandbox

控制 agent 工具执行。用户侧行为见 [sandbox 指南](../guides/conversations/sandboxes.md)，
接线方式见各部署指南。

```yaml
sandbox:
  enabled: true
  provider: "opensandbox" # "opensandbox" | "cubepod" | "local"
  domain: "…"             # OpenSandbox API 地址（不带 scheme）
  image: "ghcr.io/cubeplexai/cubeplex-sandbox:v0.11.0"
  api_key: "…"
  command_default_timeout_seconds: 3600 # 新托管任务预留层的默认超时
  use_server_proxy: false # 后端无法直连 sandbox pod/端口时设为 true
  secure_access: false    # docker-runtime OpenSandbox 下必须为 false
  ttl: 1800               # 空闲多少秒后清理
  ready_timeout: 300      # 等待 sandbox 就绪（覆盖冷拉镜像）
  run_user: "cubeplex"    # 容器内 agent shell 的身份
  run_uid: 1000           # 容器内命令执行 UID（null = root）
  run_gid: 1000
  resource:
    cpu: "2"
    memory: "4Gi"
```

使用 CubePod 提供商（`sandbox.provider: "cubepod"`）时，配置 `sandbox.cubepod`
即可，无需设置 OpenSandbox 专属字段（`domain`、`image`、`api_key`、
`use_server_proxy`、`secure_access`）；通用配置（`ttl`、`pause_on_idle`、
`idle_ttl_seconds`、`paused_ttl_seconds`、`ready_timeout`、
`command_default_timeout_seconds`、`run_user` / `run_uid` / `run_gid`、
`resource`）同样生效：

```yaml
sandbox:
  enabled: true
  provider: "cubepod"
  cubepod:
    base_url: "http://cubepod-gateway:8080"
    api_key: ""                                 # 可选 Bearer token
    default_template: "cubeplex-ubuntu24-desktop"
    warm_pool: ""                               # 可选 PodWarmPool 名称
```

| Key | 默认 | 说明 |
|---|---|---|
| `sandbox.enabled` | `true` | 必填。不是 `true` 时 backend 会拒绝启动。 |
| `sandbox.provider` | `cubepod`（部署默认）/ `opensandbox`（`config.yaml`） | 沙箱运行时提供商：`cubepod`、`opensandbox` 或 `local`（`local` 仅用于本地开发与测试，无容器隔离）。Helm `values.yaml` 与 Docker Compose 示例配置均默认使用 `cubepod`。环境变量覆盖：`CUBEPLEX_SANDBOX__PROVIDER`。 |
| `sandbox.domain` / `image` / `api_key` | — | 仅 OpenSandbox 使用。当 `sandbox.provider` 为 `opensandbox` 时三项均必填（拒绝占位符）。环境变量覆盖：`CUBEPLEX_SANDBOX__DOMAIN`、`CUBEPLEX_SANDBOX__IMAGE`、`CUBEPLEX_SANDBOX__API_KEY`。 |
| `sandbox.use_server_proxy` | `true` | 仅 OpenSandbox 使用。直连 pod 设 `false`；Docker 桥接 / 隔离网络设 `true`。 |
| `sandbox.secure_access` | `false` | 仅 OpenSandbox 使用。设为 `true` 时启用 Kubernetes ingress 网关签名 URL。docker-runtime OpenSandbox 下**必须 `false`**。 |
| `sandbox.cubepod.base_url` | `""` | CubePod 网关基础 URL（例如 `http://cubepod-gateway:8080`）。当 `sandbox.provider` 为 `cubepod` 时必填。环境变量覆盖：`CUBEPLEX_SANDBOX__CUBEPOD__BASE_URL`。 |
| `sandbox.cubepod.api_key` | `""` | CubePod 网关的可选 Bearer token（若填写则拒绝占位符）。环境变量覆盖：`CUBEPLEX_SANDBOX__CUBEPOD__API_KEY`。 |
| `sandbox.cubepod.default_template` | `cubeplex-ubuntu24-desktop` | 默认 CubePod 模板名称。当 `sandbox.provider` 为 `cubepod` 时必填。环境变量覆盖：`CUBEPLEX_SANDBOX__CUBEPOD__DEFAULT_TEMPLATE`。 |
| `sandbox.cubepod.warm_pool` | `""` | 创建沙箱时可选使用的 CubePod `PodWarmPool` 名称。环境变量覆盖：`CUBEPLEX_SANDBOX__CUBEPOD__WARM_POOL`。 |
| `sandbox.ttl` | `1800` | 当 `pause_on_idle` 为 `false` 或提供商不支持 `pause` 时，运行中沙箱空闲多少秒后被销毁。 |
| `sandbox.pause_on_idle` | `true` | 在支持 `pause` 的提供商（如 CubePod）上，空闲时暂停沙箱而非直接销毁。环境变量覆盖：`CUBEPLEX_SANDBOX__PAUSE_ON_IDLE`。 |
| `sandbox.idle_ttl_seconds` | `1800` | `pause_on_idle` 将运行中沙箱置为暂停前的空闲秒数。环境变量覆盖：`CUBEPLEX_SANDBOX__IDLE_TTL_SECONDS`。 |
| `sandbox.paused_ttl_seconds` | `0` | 已暂停沙箱被自动销毁前的保留秒数（`<= 0` 表示永不自动销毁，保留系统盘与 `/workspace` 直至沙箱、工作区或账号被删除）。环境变量覆盖：`CUBEPLEX_SANDBOX__PAUSED_TTL_SECONDS`。 |
| `sandbox.ready_timeout` | `300` | 等待新建沙箱就绪的秒数（覆盖冷拉镜像耗时）。 |
| `sandbox.command_default_timeout_seconds` | `3600` | 正整数秒数，上限 `2147483647`（32 位秒数技术上限）。启动时若为超范围值、非整数、布尔值或 `null`，后端会直接拒绝启动。环境变量覆盖：`CUBEPLEX_SANDBOX__COMMAND_DEFAULT_TIMEOUT_SECONDS`。 |
| `sandbox.run_user` / `run_uid` / `run_gid` | `cubeplex` / `1000` / `1000` | agent 命令和上传文件以此用户身份运行，需与沙箱镜像匹配。将 `run_uid` 设为 `null` 可保留原先的 root 默认身份。浏览器组件仍以 root 启动。 |
| `sandbox.resource.cpu` / `memory` | `2` / `4Gi` | 单个 sandbox 的限额。 |

当执行任务未提供 `timeout_seconds` 时，后台任务预留层使用 `command_default_timeout_seconds`。
显式传入的正数超时优先，且可超过一小时，但同样不能超过该技术上限。超大值会被直接拒绝，
不会被截断，也不会视为无限制。绝对截止时间只在创建时保存一次；修改配置不会延长已有预留。
关闭完成通知不会移除该期限。monitor 期限、持久 monitor、HTTP 超时、沙箱 TTL 以及前台等待预算各自独立配置。

这是生命周期演进的存储与预留基础。现有 agent 执行路径和协调器尚未切换到该层；仅仅添加此配置本身不会改变它们的行为，也不会启用归属于对话的后台执行。已有命令记录不会被补填猜测的期限。

## 流式（Streaming）

```yaml
streaming:
  run_event_ttl_seconds: 43200   # 12h——一次 run 的事件可回放多久
  run_stream_block_ms: 5000      # SSE 心跳节奏；必须 < redis socket 超时
  run_stream_max_events: 1000000 # DoS 安全上限（裁剪 = 静默丢失回放）
```

`run_event_ttl_seconds` 同时是一次进行中的 run 能保持活动的上限——超长 agent
run 需调大它。

## 对话上下文压缩

```yaml
compaction:
  enabled: true
  threshold_ratio: 0.7           # 在 context_window * ratio 处压缩
  keep_tail_tokens: 8000         # 逐字保留的近期 token
  max_summary_tokens: null       # null = cubeloop 动态预算
  fallback_context_window: 128000
```

## 对话搜索

对历史对话的混合检索（词法 + 向量）。

```yaml
search:
  enabled: true
  lexical:
    backend: "pgroonga"          # pgroonga | pg_bigm
  embedding:
    enabled: false               # 未开启前为纯词法模式
    base_url: "https://api.openai.com/v1"
    api_key: ""                  # 经 CUBEPLEX_SEARCH__EMBEDDING__API_KEY 提供
    model: "text-embedding-3-small"
    vector_dim: 1024
```

词法搜索开箱即用。向量搜索在你设置 `embedding.enabled: true` 并提供一个
OpenAI 兼容的 `/v1/embeddings` 端点之前保持关闭。`vector_dim` 在迁移时冻结——
之后要改需重建表。

## 文件解析（docling）

```yaml
parsers:
  docling_serve:
    base_url: "http://docling-serve-cpu:5001"
    api_key: ""
    timeout_sync_seconds: 30
    async_threshold_mb: 3
```

`read` 工具通过 docling-serve 实例把 PDF / office 文档转成 markdown。
可选——部署方式见各指南的 docling 章节。

## 附件

```yaml
attachments:
  max_file_bytes: 52428800            # 单文件 50 MiB
  max_per_message: 10
  max_per_conversation_bytes: 524288000  # 500 MiB
  allowed_mime_types: [ image/png, application/pdf, … ]
```

管控上传。`allowed_mime_types` 是允许列表（默认含图片、PDF、office 文档、
文本、压缩包）；`thumbnail` / `view_images` 控制图片如何为模型缩放。

## 邮件与社交登录

```yaml
email:
  backend: "log"          # log | smtp
  from_address: "noreply@cubeplex.local"
  smtp_host: "…"
  smtp_port: 587
  smtp_user: "…"          # 经 env / secrets 提供
  smtp_password: "…"
social_login:
  google:
    enabled: false
    client_id: "…"        # 经 env / secrets 提供
    client_secret: "…"
```

`email.backend: log` 只是把邮件打印到 stdout（开发用）。设为 `smtp` 并填好
凭证（经 env 或 secrets 文件）才能真正发送验证 / 找回密码邮件。Google 登录
在你启用并提供 OAuth 凭证前保持关闭。

## 记忆（Memory）

```yaml
memory:
  short_term_enabled: true
  long_term_enabled: false
```

对话记忆。短期（对话内工作记忆）默认开启；长期（跨对话回忆）默认关闭，需手动
开启。

## MCP 工具

```yaml
mcp:
  outbound_policy: "public_and_allowlist"
  allowed_schemes: ["https"]
  allowed_hosts: []
  allowed_cidrs: []
  progressive_disclosure:
    enabled: "auto"        # auto | on | off
    threshold_pct: 10.0    # 可延迟 schema ≥ 上下文的此百分比时折叠
    min_servers: 2
  icons:
    allow_remote: true     # UI 可渲染远程 https 图标
    fetch_remote: true     # 发现时可外联拉取图标 → data: 缓存
    fetch_timeout_ms: 2500
    max_bytes: 262144      # 每个图标 256 KiB
```

| Key | 默认 | 说明 |
|---|---|---|
| `mcp.progressive_disclosure.enabled` | `auto` | 当可延迟的工具 schema 挤占上下文时折叠它们；`auto` 按下面的阈值判断。 |
| `mcp.progressive_disclosure.threshold_pct` | `10.0` | 可延迟 schema 超过上下文窗口的此比例时折叠。 |
| `mcp.icons.fetch_remote` | `true` | 离线部署把两个图标开关都设 `false`；目录品牌图标仍可从内置资源渲染。 |
| `mcp.outbound_policy` | `public_and_allowlist` | 控制 MCP 连接器触发的后端出站请求。该默认值允许公网目标及显式 allowlist 中的目标；还可选 `public_only`、`allowlist_only`、`disabled`、`unrestricted`。 |
| `mcp.allowed_schemes` | `[https]` | MCP 连接器请求允许的 URL scheme。除非可信部署确有明文 HTTP 需求，否则保持默认值。 |
| `mcp.allowed_hosts` / `mcp.allowed_cidrs` | `[]` | `public_and_allowlist` 或 `allowlist_only` 下可显式放行的内部 MCP 目标。`allowed_cidrs` 接受 IPv4 和 IPv6 CIDR 格式，例如 `10.20.0.0/16`、`10.20.1.4/32`、`fd00:1234::/64`；DNS 名称使用 `allowed_hosts`。 |

连接器本身在 DB 目录里管理，不在这里。

## 技能（Skills）

```yaml
skills:
  cache_root: "skills_cache"            # 本地解压缓存
  preinstalled_dir: "skills/preinstalled"
registry:
  skills_sh:
    github_token: ""     # 可选——把 GitHub API 限额从 60 提到 5000/h
```

`preinstalled_dir` 在启动时播种进全局技能目录。技能发现撞到 GitHub 限额时，
设置 `registry.skills_sh.github_token`（经 env / secrets）。

## 图片生成

```yaml
image_generation:
  enabled: false
  api: "openai-images"
  model: "gpt-image-2"
  api_key: null          # 经 CUBEPLEX_IMAGE_GENERATION__API_KEY
  base_url: null
```

驱动 `generate_image` 工具（受 sandbox 门控）。默认关闭，需启用并提供 `api_key`。

## Tracing

```yaml
tracing:
  enabled: false
  directory: "./cubeloop-traces"
  record_content: false  # true 会捕获完整 prompt/响应/工具 I/O（更大、敏感）
  jsonl:
    enabled: true        # 本地开发 JSONL；Helm/Compose 会设为 false
  otlp:
    endpoint: null       # 如 http://localhost:4318/v1/traces 以外发 span
    headers: null
  tempo:
    query_endpoint: null # 设置后启用 admin trace 查看器
```

JSONL 开启时把每次 run 的 cubeloop span 写到磁盘，并可选外发到 OTLP
collector（Grafana Tempo 等）。Helm / Compose 在内置 Tempo 开启时会填好
`otlp.endpoint` 和 `tempo.query_endpoint`，并把 `jsonl.enabled` 设为
`false`，避免撑满 backend 可写层。`query_endpoint` 为 null 时 admin traces
仍返回 503。`record_content: true` 对调试很有用，但会捕获可能敏感的
prompt/工具数据。

## 日志

```yaml
logging:
  third_party_level: "WARNING"   # 压制吵闹的 botocore/httpcore/… logger
  verbose_modules: []            # 为特定 logger 名重新开启 DEBUG
  access_log: true               # 每个 HTTP 请求一行
```

前面已有反代记录请求时，把 `access_log` 设为 `false`。往 `verbose_modules` 加
部分 logger 名可选择性重开 DEBUG。

关机时，超过 `api.transport_shutdown_timeout_seconds` 仍未结束的 HTTP 请求和
SSE 流会被 Uvicorn 取消。只有异常类型为 `CancelledError`，且取消原因恰好为
`Task cancelled, timeout graceful shutdown exceeded` 时，Uvicorn 的 ASGI 异常
日志才会以 INFO 级别输出，不附带堆栈。其他取消和应用异常保留原来的级别与堆栈。
Uvicorn 的超时摘要（`Cancel N running task(s), timeout graceful shutdown exceeded`）
仍为 ERROR，让强制关闭传输连接的情况保持可见。这只改变日志；取消仍会继续传播，
agent run 的排空流程不变。

## 生命周期

```yaml
lifecycle:
  graceful_drain_timeout_seconds: 3600   # 关机时等待进行中 run 的最大时间
  stale_run_threshold_seconds: 180
```

`graceful_drain_timeout_seconds` 限定后端关机前等待活动 agent run 完成的时长——
请根据最长预期 run 设置。编排器的终止宽限期还必须包含较短的 HTTP 传输关闭时间
和最终资源清理时间。

## Egress 密钥注入监听器

```yaml
egress_exchange:
  auth:
    mode: mtls           # mtls（生产）| dev（共享密钥，仅 dev/test）
  listener:
    enabled: false       # 由 egress bundle 开启
    port: 8443
    certfile: ""
    keyfile: ""
    ca_certs: ""
```

[egress 密钥注入](./kubernetes.md#410-egress-密钥注入可选)功能的后端侧。除非你
部署了 egress bundle（它会帮你设好监听器及其 mTLS 材料），否则保持关闭。

## 下一步

- [Docker Compose 安装指南](./docker-compose.md)
- [Kubernetes 安装指南](./kubernetes.md)
- [LLM Provider 配置](./overview.md#llm-provider-配置)
