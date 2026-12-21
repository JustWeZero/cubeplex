---
sidebar_position: 1
title: 部署概览
---

# 部署概览

CubePlex 可以部署在你自己的基础设施上。下面两种部署模式使用**完全相同的
backend / frontend 容器镜像**——只是编排方式不同。

## 选择部署方式

| | Docker Compose | Kubernetes (Helm) |
|---|---|---|
| 适用场景 | 单机部署——快速自托管、小团队、内部演示 | 多节点集群、生产规模、自动扩缩容 |
| 编排方式 | `docker compose up -d` | `helm upgrade --install` |
| 内置基础设施 | Postgres、Redis、rustfs（S3 兼容对象存储）、Tempo（另含可选 OpenSandbox 服务） | Postgres、Redis、rustfs、Tempo（另含可选 OpenSandbox subchart） |
| 指南 | [Docker Compose 安装指南](./docker-compose.md) | [Kubernetes 安装指南](./kubernetes.md) |

如果不确定选哪个，从 Docker Compose 开始——它更简单，除了跨多机的水平扩展外，
其他能力都具备。

## Agent 沙箱

CubePlex 在隔离沙箱中执行 agent 的工具调用（bash、文件读写等）。Helm chart
与 Docker Compose 示例配置默认将 `sandbox.provider` 设为
**[CubePod](https://github.com/cubeplexai/cubepod)**（通过
`sandbox.cubepod.base_url` 连接外部 CubePod 网关），同时也支持
[OpenSandbox](https://github.com/alibaba/OpenSandbox)（可使用可选的内置服务 /
subchart，或外部端点）。沙箱镜像默认走 GHCR（`ghcr.io/cubeplexai/cubeplex-sandbox`）
和 Docker Hub（使用 OpenSandbox 时的 `opensandbox/*`）；国内镜像源在各指南中就地标注。

## LLM Provider 配置

两种部署模式配置 LLM provider 的方式完全一致，都是 backend 密钥配置里的
`llm` 字段块。无论你编辑的是 `config.production.secrets.yaml`（Docker
Compose）还是 `values.local.yaml`（Kubernetes），都适用这份参考——两份指南
都会链接回这里，而不是各自重复一遍。

最通用的配置方式，是指向任意 **OpenAI 兼容**（`api: openai-completions`）或
**Anthropic 兼容**（`api: anthropic-messages`）端点。它覆盖 OpenAI、Anthropic、
Azure OpenAI、大多数云厂商，以及自托管网关（vLLM、LiteLLM、Ollama 等）——你
只需提供 `base_url`、`api_key` 和该端点暴露的模型。

```yaml
llm:
  # 必须配置一个默认 preset。后端在启动时从 model_presets 生成它，聊天路径
  # 也通过它解析模型——没有默认 preset 时后端仍能启动，但每条消息都会在运行
  # 时报 NoDefaultPresetError（HTTP 500）。每个 tier 的 primary / fallbacks
  # 都是 "<provider_name>/<model_id>"，provider_name 必须出现在下方 providers 下。
  model_presets:
    tiers:
      lite:  { enabled: true,  primary: "openai/gpt-5.6-terra", fallbacks: ["anthropic/claude-opus-4.8"] }
      flash: { enabled: true,  primary: "openai/gpt-5.6-terra", fallbacks: ["anthropic/claude-opus-4.8"] }
      pro:   { enabled: true,  primary: "openai/gpt-5.6-terra", fallbacks: ["anthropic/claude-opus-4.8"] }
      max:   { enabled: false, primary: null, fallbacks: [] }
    default_preset: pro
  providers:
    # 任意 OpenAI 兼容的 chat-completions 端点。
    openai:
      base_url: "https://api.openai.com/v1"   # 带 /v1
      api_key: "sk-..."
      api: "openai-completions"
      models:
        - id: "gpt-5.6-terra"
          name: "GPT-5.6 Terra"
          input: ["text", "image"]
          context_window: 128000
          max_tokens: 16384

    # 任意 Anthropic 兼容的 Messages 端点。
    anthropic:
      base_url: "https://api.anthropic.com"   # host 根，不带 /v1
      api_key: "sk-ant-..."
      api: "anthropic-messages"
      models:
        - id: "claude-opus-4.8"
          name: "Claude Opus 4.8"
          reasoning: true
          input: ["text", "image"]
          context_window: 200000
          max_tokens: 64000
```

- `model_presets.tiers` 定义可选的模型档位（`lite` / `flash` / `pro` /
  `max`），`default_preset` 指定未显式指定时用哪个档位。至少要启用一个 tier。
  每个 `primary` / `fallbacks` 都是 `"<provider_name>/<model_id>"`，
  `provider_name` 必须出现在 `providers` 下，fallback 会在 `primary` 失败时
  按顺序尝试。用不到的 tier 可以保持 `enabled: false`。
- 每个 provider 声明 `base_url`、`api_key`、`api`
  （`openai-completions` | `anthropic-messages` | `openai-responses`），以及
  至少一个 `models` 条目。`base_url` 遵循各 SDK 约定——OpenAI 风格带 `/v1`，
  Anthropic 风格是 host 根。
- 只有推理模型才设 `reasoning: true`；`input` 列出模型接受的模态
  （`text`、`image`）。

最小可用配置（一个 provider、一个模型）：

```yaml
llm:
  model_presets:
    tiers:
      pro: { enabled: true, primary: "openai/gpt-5.6-terra", fallbacks: [] }
    default_preset: pro
  providers:
    openai:
      base_url: "https://api.openai.com/v1"
      api_key: "sk-..."
      api: "openai-completions"
      models:
        - id: "gpt-5.6-terra"
          name: "GPT-5.6 Terra"
          input: ["text", "image"]
          context_window: 128000
          max_tokens: 16384
```

### 快捷方式：内置厂商 preset

对已知厂商，可以省掉 `base_url` / `api` / `models`，改用内置 `preset`——它会
帮你填好端点和模型列表：

```yaml
llm:
  model_presets:
    tiers:
      pro: { enabled: true, primary: "deepseek/deepseek-flash", fallbacks: [] }
    default_preset: pro
  providers:
    deepseek:
      preset: "deepseek/cn/anthropic-messages"
      api_key: "sk-..."
```

preset key 格式为 `vendor/region/protocol[/plan]`，列在
`backend/cubeplex/llm/catalog/data/vendors.yaml` 中（deepseek / aliyun /
volcengine / moonshot / zhipu / minimax / openrouter / anthropic / openai
等等）。

## 必需的密钥

无论哪种部署模式，都需要以下三个认证密钥：

| 密钥 | 用途 | 生成命令 |
|---|---|---|
| `jwt_secret` | 签发 / 校验用户会话 JWT | `openssl rand -hex 32` |
| `csrf_secret` | CSRF 双提交 cookie | `openssl rand -hex 32` |
| `vault_key` | 加密 MCP / 凭证 vault 的 Fernet key | `python -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())'` |

三者都是必填项。测试环境以外，任一签名密钥为空、少于 32 个字符，或使用
`REPLACE_ME`、`USE ENV`、`CHANGE_ME…` 等已知占位符时，后端都会拒绝启动。
Helm 也会在安装时拒绝这些占位符。

## 指标 {#metrics}

后端在 `GET /metrics` 提供 Prometheus 文本格式的指标，无需应用层认证。
请分别抓取每个后端实例。指标标签不包含租户、用户、对话、运行、模型或原始工具名称。
后端进程重启后计数器会重置；历史用量仍以计费记录为准。

| 指标 | 含义 |
|---|---|
| `cubeplex_http_requests_total` | 按路由模板、方法和状态统计已完成的 HTTP 请求。SSE 请求在流关闭时计数。 |
| `cubeplex_http_request_duration_seconds` | 已完成的非 SSE HTTP 请求耗时，不包含健康探针和 `/metrics`。 |
| `cubeplex_http_requests_in_flight` | 当前处理中的 HTTP 请求，包括 SSE 流。 |
| `cubeplex_sse_connections_active`、`cubeplex_sse_connections_opened_total` | 当前打开的 SSE 流，以及进程启动以来打开的流总数。 |
| `cubeplex_agent_run_attempts_active`、`cubeplex_agent_run_attempts_started_total` | 正在执行或清理的工作任务，以及按触发来源和阶段统计的已调度任务。HITL 暂停时没有活跃工作任务。 |
| `cubeplex_agent_run_attempt_duration_seconds` | 工作任务耗时，包含清理，不包含等待 HITL 回答的时间。 |
| `cubeplex_agent_runs_finished_total` | 本进程记录的持久化终态：`completed`、`cancelled`、`errored`、`failed`。 |
| `cubeplex_agent_hitl_pauses_total` | 进入 HITL 暂停的运行尝试次数。 |
| `cubeplex_llm_calls_total`、`cubeplex_llm_tokens_total` | 已提交的 LLM 计费事件及 token 用量。调用结果为 `success` 或 `fallback_failed`。 |
| `cubeplex_tool_calls_total` | 按固定类别及成功或错误结果统计的已完成工具调用。 |

Prometheus Python 客户端还会导出 `process_cpu_seconds_total`、
`process_resident_memory_bytes` 和 `process_open_fds`。机器和容器资源请使用宿主机或容器 exporter，
Postgres、Redis 也应使用各自的 exporter。

抓取配置参见 [Docker Compose](./docker-compose.md#prometheus-metrics)
和 [Kubernetes](./kubernetes.md) 指南。

## 下一步

- [Docker Compose 安装指南](./docker-compose.md)
- [Kubernetes 安装指南](./kubernetes.md)

## 升级已有智能体中心环境

先用合成或脱敏数据在隔离环境演练。暂停新派发，排空消费者。记录镜像摘要、源码版本和下方首条命令对各组织生成的只读报告。升级结构前，分别备份 PostgreSQL、对象存储、沙箱持久卷和密钥恢复材料。在第二套隔离环境还原并核对数量、文件和解密结果。保留备份用于回滚。不要清空在用数据库或另行注册账号取代 Owner。

在目标版本的 `backend` 目录使用对应密钥配置运行。变量依次填写组织、有效 Owner 或管理员、工作空间、已批准且验证通过的供应商和模型的数据库 ID。所有组织共用一次结构升级。

```bash
uv run python -m cubeplex.cli.agent_upgrade --org "$ORG"
uv run alembic upgrade head
uv run python -m cubeplex.cli.agent_upgrade --org "$ORG" --apply --admin "$ADMIN"
uv run python -m cubeplex.cli.agent_upgrade --org "$ORG" --apply --admin "$ADMIN" \
  --workspace "$WS" --provider "$PROVIDER" --model "$MODEL" --batch 100
uv run python -m cubeplex.cli.agent_upgrade --org "$ORG"
```

首次写入新建公共空间，仅指定用户获得该空间管理员权限，其他已有成员以普通成员加入。私有空间的成员关系保持不变。恢复管理员可使用 `cubeplex admin grant-admin EMAIL --org-slug SLUG`。缺少 Owner 时需另行核验身份、恢复并记录审批和操作。

对 `remaining` 中各工作空间重复执行回填命令，直至列表为空。每次事务最多绑定 100 个尚未绑定的多智能体对话。重跑会跳过已完成的记录。缺少模型或默认助手冲突时先核查。导入的助手沿用工作空间提示词，按成员过滤私有 Worker。普通对话保持未绑定。对照首份报告核查任务数量、执行状态和原有角色。

对 `review` 中的操作保持暂停，核实远端结果、目标和凭据后再恢复。无法确认时保留记录，不重试。管理员在页面登记连接、凭据、角色和授权。旧外部绑定的空名单表示无人可用。确认后移除部署中的旧 YAML 绑定。后续修改连接无需重启。

使用相同版本启动 API 和消费者，保持暂停派发。重复只读检查，再用授权账号试跑任务并确认未授权账号被拒绝。两项均通过后再恢复流量。可在隔离测试工作树运行 `uv run pytest tests/e2e/test_agent_upgrade.py --no-cov` 复验迁移。开发账号需完成初始化后手动选择创建。

## 恢复流量前演练回退

首次安装与存量升级分别留档。在隔离测试工作树的 `backend` 目录执行以下命令。

```bash
uv run pytest tests/e2e/test_initial_setup.py::test_installation \
  tests/e2e/test_initial_setup.py::test_setup_key_and_rollback \
  tests/e2e/test_agent_upgrade.py \
  tests/e2e/test_external_agents.py::test_explicit_external_admission --no-cov
```

首次安装时，让初始化事务故意失败。确认没有残留的 Owner 或初始化记录，再用原密钥重试。只能有一位 Owner 创建成功。初始化已提交时，保留记录并走账号恢复流程。

使用过独立连接的部署在升级到 `871419f91588` 前，先执行以下只读查询。迁移会删除两张表，不转换旧数据。如任一计数非零，请暂停升级，备份数据库，清点受影响的专员和未决任务，制定重新创建专员及轮换凭据的方案后再继续。

```sql
SELECT (SELECT count(*) FROM organization_connections) AS organization_count,
       (SELECT count(*) FROM workspace_connections) AS workspace_count;
```

存量升级按以下步骤记录检查结果。

1. 出现越权、历史丢失、目标错误或重复执行时禁止放行。在入口阻断新任务，停止所有副本的派发器和消费者。限制外发，保留状态查询、取消与审计。另行确认远端取消结果。
2. 还原前保存上述只读报告。`review` 每行依次为工作空间、操作、状态、任务、执行尝试、会话、最后事件游标、远端 ID 和绑定哈希。限制报告访问权限。证据缺失时保留未决状态。单独记录快照之后的撤权操作。
3. 只有已证明结构兼容且没有写入新格式任务，才可仅回退服务版本。否则在隔离环境中，按同一时间点还原 PostgreSQL、对象存储、沙箱卷和密钥材料，配套使用相应服务版本。隔离新旧队列，保持消费者停止。
4. 恢复外发前先重新执行撤权，停用无法核实的凭据。对照供应商记录和审计日志核查两份报告，逐笔人工对账，包括快照之后创建的任务。禁止盲目重放队列。核实历史和游标连续性，验证未授权请求被拒绝并试跑一笔授权任务，再开放流量。

记录镜像摘要、源码提交、迁移版本、角色代号、脱敏任务 ID、拒绝结果、测试范围和恢复耗时。未验证的供应商、模型和部署环境逐一列出。模拟端点的结果不能证明真实外发成功。
