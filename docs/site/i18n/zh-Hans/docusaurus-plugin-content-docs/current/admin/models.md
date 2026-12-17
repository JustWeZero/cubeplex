---
sidebar_position: 1
title: 模型管理
---

# 模型管理

CubePlex 通过你在组织级别配置的 API 密钥连接 LLM 提供商。设置好提供商并启用其模型后，工作区成员便可在对话中选择这些模型。

所有模型管理操作均在 **Admin > Models**（`/admin/models`）中完成。

![Admin 模型提供商详情，显示端点、API 密钥状态和可用模型](/img/admin/models-providers.png)

## 提供商

提供商代表一个 LLM API 端点。每个提供商包含：

- **名称**和 **slug**——供人阅读的标签与 URL 安全标识符。
- **Base URL**——API 端点（例如 Anthropic 的 `https://api.anthropic.com`）。
- **认证凭据**——通常为 API 密钥。
- **能力描述符**——声明提供商支持的能力（聊天、视觉、工具调用等）。

### 从预设添加提供商

CubePlex 为常见提供商（Anthropic、OpenAI 等）提供预设。预设会预填 Base URL、发现策略与调用配置。填写调用密钥；无密钥的本地端点可选择无认证。

1. 前往 **Admin > Models**。
2. 点击 **Add Provider**。
3. 从列表中选择一个预设（例如“Anthropic”）。
4. 审核端点与认证方式，点击**下一步**。
5. 点击**列出可用模型**，审核字段来源、选择模型并导入。
6. 运行验证，点击**完成**启用通过测试的模型。仅提供静态建议的供应商使用手动模型步骤。

### 接入 DeepSeek Flash

1. 在**组织管理 > 模型管理**中添加 DeepSeek 提供商。选择 OpenAI Chat Completions（`openai-completions`），确认基础地址为 `https://api.deepseek.com`，填写 DeepSeek API 密钥。后端需要能够通过 HTTPS 访问该服务。
2. 列出可用模型，按完整 ID 选择 `deepseek-flash`，核对配置后导入。若列表中没有这个 ID，请先核实账号的模型访问权限。
3. 运行验证，核对流式响应、工具调用及工具结果回传。验证通过后再启用模型。在**智能体中心**为 SuperAgent 或原生 Worker 选择已验证的模型。API 密钥只在提供商设置中填写。

### 添加自定义提供商

任何提供 OpenAI 兼容 chat completions 端点的服务都可以作为自定义提供商添加。

1. 前往 **Admin > Models**。
2. 点击 **Add Provider**。
3. 选择 **Custom (OpenAI-compatible)**。
4. 输入名称、Base URL 和 API 密钥。
5. 审核调用配置，点击**下一步**发现模型。
6. 补齐缺失字段或解决冲突，导入所选模型，验证后启用。

### 测试提供商连通性

添加提供商后，点击 **Test Connection**，验证 CubePlex 是否能够访问端点并完成认证。该测试会发送一个轻量级请求，并报告成功或失败及其详细信息。

## 模型

每个提供商都会提供一个或多个模型。添加提供商后，可用模型会出现在模型列表中。

### 单个模型配置

你可以为每个模型配置以下内容：

| 设置 | 说明 |
| --- | --- |
| **推理能力** | CubePlex 如何将标准推理控制（`mode`、`effort`、`summary`）映射到提供商的传输格式。 |
| **模态** | 输入/输出能力——文本、视觉、工具调用等。 |
| **成本费率** | 每个 token 的成本——输入、输出，以及（如适用）缓存读取 / 缓存写入——用于[成本跟踪](./cost-tracking.md)仪表板。 |

### 模型如何提供给工作区

配置提供商并启用其模型后，这些模型会出现在组织内每个工作区的模型选择器中。工作区成员可在开始或继续对话时选择模型。

## 常见任务

### 轮换 API 密钥

1. 前往 **Admin > Models** 并选择该提供商。
2. 使用新密钥更新 API key 字段。
3. 点击 **Save**，然后点击 **Test Connection**，确认新密钥可用。

### 禁用模型

如果你不想再向团队提供某个特定模型，请在模型列表中禁用它。使用过该模型的现有对话会被保留，但用户无法为新消息选择该模型。

### 添加自托管或代理端点

对于相应部署请选择 CLIProxyAPI、vLLM 或 Ollama；其他兼容端点使用自定义提供商。确保 CubePlex 后端服务器能够访问该 Base URL。

### 为自定义端点配置推理

CubePlex 为每个对话保存一组标准推理控制：

| 字段 | 值 |
| --- | --- |
| `mode` | `off`、`auto` 或 `on` |
| `effort` | `minimal`、`low`、`medium`、`high` 或 `max` |
| `summary` | `none`、`auto`、`detailed` 或 `summarized` |

官方 OpenAI Chat Completions、OpenAI Responses 和 Anthropic Messages 的提供商预设，已经会将该标准结构转换为各 API 所需的请求载荷。对于自定义或代理端点，请添加一个能力描述符，告诉 CubePlex 应写入哪些字段：

```json
{
  "reasoning": {
    "mode_payloads": {
      "off": { "extra_body": { "thinking": "disabled" } },
      "on": { "extra_body": { "thinking": "enabled" } }
    },
    "effort_path": "reasoning_effort",
    "effort_values": {
      "minimal": "minimal",
      "low": "low",
      "medium": "medium",
      "high": "high",
      "max": "max"
    },
    "apply_effort_when_off": false,
    "unsupported_mode_policy": "skip"
  }
}
```

对于 Responses 风格的嵌套请求载荷，请使用 `effort_path: "reasoning.effort"`；对于 LiteLLM 等 OpenAI 兼容网关，请将提供商特定字段放在 `extra_body` 下。如果模型仅支持开启/关闭推理，请省略 `effort_path` 和 `effort_values`。

## 发现并导入模型

先选择供应商。CLIProxyAPI 与 vLLM、Ollama 一样是独立选项。填写 CubePlex 后端能够访问的 base URL 与调用密钥；无密钥的端点选择无认证。**下一步**会先保存供应商。名称或 slug 已被占用时，错误留在这一步，不会进入模型列表。随后的**列出可用模型**读取这个已保存的供应商。

各供应商的发现接口不同。OpenAI 兼容实例通常提供 `GET /v1/models`；Anthropic 使用自己的认证及游标分页；Ollama 使用 `/api/tags`，并通过 `/api/show`读取所选模型的详情。没有经过验证的适配器时，界面提供预置建议和手动配置。

审核返回的 ID 与各字段来源。可以全选聊天候选模型，确认已核实的建议，或将已审核的上下文和输出上限应用到所选组。未知字段保持未知。实时列表与目录不一致时，先采用列表里的值；可以改选目录来源，或直接填写另一个值。其他来源冲突仍需要选择来源或明确填写。如果导入时仍提示缺少必需参数，错误信息和模型行会写出这些字段。Embedding、音频和图片生成模型不能作为 agent 聊天模型导入。缺失的价格表示估算未知，不代表免费。

可用**搜索模型**或**仅显示已选模型**缩小列表。每行会列出缺少的必需参数；补齐前，**导入所选模型**按钮保持禁用。点击**检查已选模型**可展开需要处理的已选项。确认的值与选择的来源会立即更新可导入数量。上下文窗口和输出上限必须为正整数，且输出不能大于上下文。

连接与能力检查每次请求最多等待 30 秒，以容纳代理延迟。等待中的模型会持续显示，失败时展示上游原因或超时信息。只有通过必需检查的模型才能启用。

CLIProxyAPI 的模型列表会与 CubePlex 自带的 models.dev 供应商快照比对。调用 ID 完全一致时，上下文、输出上限、输入模态和推理会作为已声明的值填入。同一个 ID 出现在多个供应商时，采用 Anthropic、OpenAI、Google 或 xAI 的官方记录。只有完整 ID 不存在时，才会去掉一个已知后缀，例如 `thinking` 或 `high`；`fast` 和 `preview` 会保留。价格只在大于 0 时复制。快照里没有的模型仍会列出，上下文和输出上限留空，这两项可以手填。手改的值会覆盖目录记录。Ollama 可先选择最多 100 个模型并点击**加载所选模型详情**，再审核参数。

**导入所选模型**按每批最多 100 个创建禁用状态的模型。已有 ID 保持原配置并跳过，重试也一样。发现预览在 10 分钟后过期；过期或调用配置变化后需要重新发现。同一发现回执可在 24 小时内恢复供应商创建结果；已删除的供应商不能通过重放回执恢复。

运行模型测试后，点击**启用已验证模型**，或在向导完成时启用通过测试的模型。测试检查真实流式输出和完整工具调用，并检查已声明的推理、图片输入能力。必需能力失败时，模型保持禁用。**模型设置**只列出已启用的模型。

修改端点、密钥、上限或调用能力后，旧证据显示**待验证**。已启用模型仍可使用；禁用的导入模型需要当前配置通过测试才能首次启用或再次启用。已经绑定的调用保留其快照；新调用、延迟开始及恢复执行时绑定当前配置。

升级时，常规部署迁移会加上发现功能所需的列。已经启用的模型保持启用。已有测试结果但没有配置指纹的模型会显示**待验证**，重新测试前都如此，并且仍可被选择。从未测试过的模型保持可用。已保存的价格（包括 0）不会被改写。

<!-- 待补截图：供应商选择（CLIProxyAPI）、发现参数审核、测试结果与启用操作；分别使用亮色和深色主题。 -->

打开某个模型，编辑**模型调用配置**。供应商的**高级**部分是没有单独配置的模型所用的默认值。导入的模型保留自己的能力覆盖；在模型上选择**使用供应商配置**会删除该覆盖。表单仅提交已修改字段及显示时的版本号，并发修改后需要重新加载。新声明的图片能力通过视觉测试后才开放图片附件，已启用的手动模型也遵循这个规则；文本调用仍可使用。推理验证使用小输出预算，只在容纳明确映射的思考预算时提高，并始终受已保存的输出上限约束。

当前配置的推理测试失败时，选择器与接收消息的检查会限制相应的显式推理控制。默认及已启用的文本调用仍可使用。旧配置的失败既不能证明新配置可用，也不会限制新配置中已审核的映射。

## 外部智能体连接

组织管理员使用 `/api/v1/admin/external-agents`，工作空间管理员使用 `/api/v1/ws/{workspace_id}/external-agents`。用 POST 新建、GET 列出或读取，用 PATCH 修改 `/{id}` 的设置或切换 `enabled`。提供名称、类型 `kind`（`workflow`、`chatflow`、`agent`、`hermes` 或 `a2a`）、服务地址。Dify 和 Hermes 必须提供 Bearer 密钥 `api_key`。用 POST 创建匿名出站 A2A 连接时可省略该字段。新连接默认停用且禁止所有人使用。密钥加密保存并以掩码显示。PATCH 省略 `api_key` 时保留当前认证方式。使用密钥认证的连接更改地址或私有 CA 时，或从匿名 A2A 切换到其他协议时，必须提供密钥。仅 A2A 可传空字符串清除密钥并改用匿名访问。轮换前用 `GET /{id}/references` 查看引用。有角色或待处理任务引用时，DELETE 返回 409。

默认使用内网地址（RFC 1918 或 IPv6 ULA）。如需例外，在 API 和执行进程上设置 `CUBEPLEX_MULTI_AGENT__TRUSTED_ENDPOINTS`，用 JSON 数组列出完整的基础 URL，协议、主机、端口和路径必须匹配。默认值为 `[]`。公网端点必须使用 HTTPS。回环地址只能填写 `127.0.0.1`，服务必须位于同一网络命名空间。HTTP 会明文传输密钥和内容。建议使用主机名匹配的 HTTPS 证书。可选的 PEM 格式 CA 仅对该连接生效。系统拒绝重定向及包含禁止地址的 DNS 解析结果。

记录远端业务运行数，执行两次 `POST /{id}/check` 并确认计数不变。Dify 读取 `/info`，Workflow 还读取 `/parameters`。Hermes 读取 Runs 服务的 `/v1/capabilities`。A2A 核对 Agent Card 与登记的接口地址。查看时间、修订号、可达性、已确认能力和错误。保存修改后旧结果清空。检查通过不能证明业务任务可以执行。

出站 A2A 的 Agent Card 检查通过仅表示接口匹配，远端仍可能拒绝任务或执行失败。Dify Chatflow 和 Agent 的回复会去除 `<think>…</think>` 思考段。标签不配对或没有可见答案时，系统不交付该回复。

## SuperAgent 模型和环境变量

用 [DeepSeek Flash](#接入-deepseek-flash) 验证连接。测试已保存的模型时，系统会获取流式回复，请求以 `ping` 为参数调用 `echo` 工具，携带调用 ID 回传结果，再检查模型是否返回最终文本。这些请求会消耗提供商的 API 额度。更换密钥或修改模型配置后，请重新测试。

也可接入兼容的 vLLM 或 SGLang 服务。选择 OpenAI Chat Completions，填写以 `/v1` 结尾的基址。

成员通过 `GET /api/v1/ws/{workspace_id}/superagent-models` 查询已验证的模型。组织管理员使用 `GET /api/v1/admin/superagent-models`。即使名称相同，也要同时保存 `provider_id` 和 `model_id`。无需创建预设。温度和输出 Token 数须在接口返回的范围内。温度上下限为空时省略温度，只能选择列表中的推理模式。普通会话继续使用原有预设和回退配置。

在相同的工作空间或组织管理 API 前缀下，通过 `/agents/{agent_id}/environment` 管理变量。GET 列出元数据。POST 提交 `env_name`、`secret_value` 和允许访问的 `hosts`，创建本地变量。工作空间内也可只提交 `workspace_env_id`，授权引用共享变量。把选中的条目 ID 放入版本的 `env_ids`。同名时优先使用本地值。不同定义可使用相同变量名。委派时不会转交环境变量。

向 `/{entry_id}` 发送含新 `secret_value` 的 PATCH 请求可轮换本地值，发送 DELETE 可撤销授权。共享值在工作空间凭据库轮换。密钥依赖出站代理，沙箱内只能看到占位符。轮换后旧实例占位符失效。删除本地项后，若已显式选择同名共享项，该共享项会生效。要完全取消访问，请一并撤销共享项授权。

## 发布与分发 SuperAgent

在**编辑草稿**中搜索已发布的执行智能体，拖入画布，或切换到**列表**用键盘操作添加和移除按钮。选择执行智能体查看可见字段与能力，选择主智能体编辑配置。连线表示可以委派。移动节点、缩放和自动布局仅改变当前视图。移除候选关系会保留执行智能体。

对于 A2A 执行智能体，画布和列表会显示最近一次成功检查连接时记录的技能 ID 和默认输入输出格式。修改连接后，或旧版检查未记录这些信息时，请重新检查连接。打开节点不会访问远端服务。

新建草稿首次保存后开启自动保存。请等到显示草稿版本号再离开。保存失败时编辑器保留本地修改。发生冲突时先对比服务器草稿，再决定是否覆盖。详情视图只读，普通成员只能查看有权限的已发布执行智能体。修改分发项的候选关系前，请先复制为私有草稿。

新建 SuperAgent 默认选择**自主调度**（`dispatch_mode: autonomous`）。主智能体委派给原生或外部执行智能体后，原任务在等待期间保持进行中。主智能体收到回执后继续处理并发布一条最终答复。如果执行智能体失败，主智能体会收到失败状态，可以说明缺少哪些证据。失败的尝试不会产生成果。执行图分别展示每次尝试。选择**委派后汇总**（`summary_only`）可保留只读汇总。已有草稿、复制或恢复的版本缺少模式时沿用只读汇总。发布影响新任务，执行中的任务保留原版本。

在自主调度模式下，发送新消息默认开启独立目标。一个目标等待补充城市等信息时，可以发送其他请求。在对应任务卡上回答问题。选择**补充信息**会保留当前目标修订号，选择**修改目标**会替换目标、递增修订号并停止未完成的子任务。已完成的成果仍可在权限范围内复用。回答旧问题不会恢复新目标。

API 调用方可以向 `POST /api/v1/ws/{workspace_id}/tasks/{root_task_id}/inputs` 提交 `client_message_id`、`goal_revision`、`kind`（`supplement` 或 `change_goal`）和 `content`。附上 `attempt_id` 可以防止卡片加载后执行尝试已更新。使用同一标识重发相同请求只会返回当前任务，不会重复修改。修订号过期或使用相同标识提交不同内容会返回 409。任务结束后请开启新目标。

收到回执后，主智能体可以追加步骤并在任务详情中说明原因。它只选取下一位执行智能体需要的字段。例如，`{"voucher": {"result_ref": "ares-proof", "path": "/id"}}` 会从已投递的成果中复制原始编号。路径使用 JSON Pointer，从成果数据中取值。每步最多选取 32 个标量字段，输入编码后最多 32,000 字节。平台会拒绝其他任务树的成果以及主智能体已无权读取的成果。改写同一委派的指令会复用原任务。技术重试会增加一次尝试。使用新回执重算会创建新步骤。

自主委派时，请在对话中核对接收方、操作和输入后再批准。批准请求在 24 小时后过期，仅对本次尝试有效。更换目标或修改输入后须重新确认。拒绝请求或失去权限后不会执行写入。如需将目标限定为只读和起草，请在发送原始消息的 API 请求中设置 `read_only` 为 `true`。

管理员可以通过 SuperAgent 草稿 API 设置 `risk_rules`。外部 Worker 使用其 ID 作为键，原生 Worker 的 MCP 工具、`execute` 和 `delete_file` 使用 `worker_id/tool_name`。只有不能修改业务数据的能力才可标为 `read` 或 `draft`。预先授权的写入使用 `allow`，禁止操作使用 `deny`，敏感或风险不明的操作使用 `confirm`。以上类别中未列出的操作默认需要确认。原策略和当前策略同时生效。

新目标使用当时的发布版和你选择的主模型，在首次委派前锁定所有可用的本地 Worker 版本，包括工具清单、技能版本和模型设置。切换主模型只影响后续目标。原生 Worker 使用自己的模型或工作空间预设。权限实时校验。连接目标、协议、身份或凭据变化后，发送前须重新确认。任务仅保存连接指纹和修订号，不保存密钥。远端服务自行管理其配置。

保存、发布和恢复时在 `If-Match` 请求头传入当前 `draft_version`。每次操作都会递增版本。遇到 412 时，复制修改内容并刷新，再与最新草稿核对。旧客户端可省略请求头，但无法识别过期修改。发布可选填 `version_name` 和 `notes`。试运行可选，试运行失败或继续编辑后仍可发布。开始任务前可在版本历史中核对生效标记。

组织定义使用 `/api/v1/admin`，私有定义使用 `/api/v1/ws/{workspace_id}`。向 `/superagents` 发送 POST，填写 `name`、`system_prompt` 和含上述两个 ID 的已验证 `model`。可选字段包括 `description`、`avatar`、`worker_ids`、内置 `tools`、`mcp_tools`（每项含 `connector_id` 和 `name`）、`skill_version_ids`、`env_ids` 和 `policy`。生成参数放在 `model` 内。策略支持 `enabled`、`member_access`（`all`、`none` 或 `selected`），选择指定成员时填写 `allowed_user_ids`。

在 `/agents` 创建组织 Worker。原生 Worker 使用相同的模型字段。外部 Worker 填写名称、说明和 `connection_id`，无需提示词和模型。空间原生角色使用 `/agents`，空间外部角色使用 `/external-workers`，连接本身在 `/external-agents` 管理。组织草稿选择组织 Worker ID，私有草稿选择空间内 Worker ID。

在 `/superagents/{id}` 下，向 `/draft` 发送 PUT 保存完整草稿。POST `/preview` 检查配置，不运行模型、不创建对话、不向远端 Worker 发送数据。POST `/publish` 发布新版。POST `/revisions/{revision_id}/restore` 只恢复经校验的草稿。空间管理员通过 `GET /superagents/manage` 读取草稿和历史版本。成员通过 `GET /superagents` 查看已发布信息，通过 `GET /superagents/{id}/workers` 查看有权使用的 Worker。

1. 在组织助手或 Worker 下 POST `/distribution/preview`，提交已发布的 `revision_id`、`scope: selected` 和 `workspace_ids`。使用 `scope: all` 且不填 ID 可覆盖未来空间，包括 Personal。指定空列表可撤销分发。
2. 逐个检查工作空间和 `future` 项。已有授权显示 `satisfied`。确认每个 `grantable` ID 和标注 `needs_grant: true` 的连接器。`personal` 连接器仍需每位成员单独授权。先修复 `unavailable` 依赖。同名工具不能替换所选连接器。
3. PUT `/distribution`，提交相同目标、预览 `token` 和 `confirmed_ids`。遇到 409 请重新预览。撤销一个助手会保留共享依赖。新增依赖需单独确认。

空间管理员可 PUT `/superagents/{id}/default` 选择可用的默认助手，PUT `/superagents/{id}/policy` 停用分发的助手或缩小成员范围。组织更新保留本地限制。POST `/superagents/{id}/copy` 创建独立私有草稿。发布前检查 Worker 绑定，添加私有变量并核对成员范围。副本不继承凭据。如果 `available` 为假，请检查当前授权、模型验证和个人连接。


对于分发的原生 Worker，可 PUT `/agents/{id}/restriction` 缩小范围，或 POST `/agents/{id}/copy?model_id=...` 并指定空间内有效的模型预设。外部 Worker 使用 PUT `/external-workers/{id}/policy`，或 POST `/external-workers/{id}/copy?connection_id=...` 并指定已启用的私有连接。停用必需的 Worker 后，该空间内使用它的所有助手都将不可用。恢复访问前，这些助手的 `GET /superagents/{id}/workers` 接口返回 404。

## 在浏览器中管理智能体

从组织管理打开**智能体中心**（`/admin/agents`）。创建 SuperAgent 或 Worker，保存草稿，填写修订说明后发布。发布新版会更新已接收该定义的空间。可预览分发到指定空间或全部现有和未来空间的变更。确认前核对撤回范围和各项依赖，先修复不可用的依赖。**恢复为草稿**不改变线上版本。

在工作空间打开**智能体中心**（`/w/{workspace_id}/agents`）。管理员可将可用的 SuperAgent 设为默认。对组织来源的智能体，可在本空间停用、按用户 ID 收窄权限，或选择**复制为私有草稿**。外部 Worker 需选择私有连接，原生 Worker 需选择空间模型预设。检查草稿和成员范围后独立发布副本。成员只看到获准资源。组织管理员通过**模型管理**进入服务商管理，其他用户看到已验证的模型。**开发者文档**打开 `/docs/guide`。

<!-- 待补截图。使用示例数据展示分发预览和工作空间中的复制操作。 -->

### 接入和复用 Worker

1. 本地角色选择**原生 Worker**。接入 Dify Workflow、Chatflow、Agent、Hermes 或 A2A 时，选择**外部连接 → 新建连接**，填写地址、API 密钥、超时和成员范围，准备好后启用连接。仅在可信内网使用 HTTP。HTTPS 可填写私有 CA。Dify 与 Hermes 必须填写密钥。创建匿名出站 A2A 连接时留空密钥，检查和调用均不发送 Authorization 请求头。使用密钥认证的连接更改地址或 CA 时必须输入新密钥。
2. 保存后选择**测试连接**。检查使用已保存的配置，不启动任务。对于 Dify Workflow，核对每个字段的类型、必填状态、长度上限和选项。将远端字段映射到本地输入名，留空沿用原名。保存映射后重新测试。Hermes 远端 Profile 由 Hermes 管理，CubePlex Profile 在 SuperAgents 中配置。
3. 创建外部 Worker，选择连接并发布。在多个 SuperAgent 中选择同一个 Worker。按连接器选择 MCP 工具，按已安装版本选择 Skill。保存草稿后再次编辑，添加限制主机的密钥或引用工作空间变量，勾选要使用的变量并重新保存。
4. 预览分发，逐项确认缺少的授权。依赖发生变化时，核对刷新后的预览并重新授权。已发布版本发生变化时，请刷新页面。私有副本需要独立凭据。
5. 轮换密钥前，打开连接查看受影响的 Worker 和未完成任务。如需删除，先将引用的 Worker 改绑其他连接并发布，处理完未完成的任务。确认删除会同时移除连接及其凭据。

Workflow 检查成功后，工作空间的 `GET /superagents/{id}/workers` 和主智能体的 `list_agents` 工具按本地字段名提供 `input_constraints`，包括类型、必填状态、枚举值和长度上限。新建会话需要所有必需 Worker 的使用权限，恢复授权后即可重新创建会话。

<!-- 截图待补。使用示例数据展示 Workflow 字段映射和连接引用。 -->
