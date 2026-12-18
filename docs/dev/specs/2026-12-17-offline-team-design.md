# 第二阶段｜团队内网离线部署与真实联调

2026-12-17 · Cubeplex multi-agent · 核对基线 `269f7237a` · 设计稿，尚未部署

**交付目标**：运维人员能把同一份版本包带到一台没有公网、没有镜像缓存的 Linux 主机，完成安装、复验、升级和恢复。团队用内网浏览器登录，向已有 Dify 和 Hermes 应用派发任务并取回结果。打包与基础设施可独立开工，正式交付使用[智能体中心](2026-12-17-agent-center-design.md)完成业务接入。见[第三阶段接入详设](2026-12-17-external-agent-onboarding-design.md)。

## 1. 边界和起点

从 `feat/2026-12-15-multi-agent-orchestration` 或包含上述提交的分支开始。记录实际构建的完整 SHA、平台、锁文件及工作树差异。当前开发目录有本机依赖修改，打包前从干净检出重建，不能把开发机 .env、凭据、数据库或用户目录带入生产。先核对后续提交，避免重复建设。

选择单机 Compose，复用现有迁移和存储初始化。基线的 workers profile 仅用于旧版对照测试。目标版默认启动调度与消费进程，详见[实施计划 6A–6C](../plans/2026-12-17-agent-center.md)。单机故障会中断服务，首版验收以可恢复为准。已有 Kubernetes 平台可复用镜像与验收用例，集群高可用、跨站灾备及第三方平台安装器另立项目。默认复用内网 Dify、Hermes、模型服务。没有这些服务时仍可验收核心栈，外部联调必须标记未通过。

开发机曾出现缺少 execution_attempts、conversations.event_cursor、api.public_url 为空和沙箱缺 /home/cubeplex。分别纳入迁移、面板、图形环境验收。ECONNRESET 原因未确定，保留请求时间、后端退出与代理日志联查。不要将开发端口 3017/8017、已有工作区 ID 或容器 ID 写入交付包。

## 2. 拓扑与责任

| 边界 | 部署内容 | 通过条件 |
|---|---|---|
| 用户入口 | 内网 DNS、可信证书、反向代理、frontend | 默认同源 HTTPS，页面和 Next 专有路由走前端，沿用现有 API/SSE 代理，面板与升级连接按实际路由转发。禁用 SSE 缓冲，验证登录、长连接、WebSocket 和签名面板 |
| 应用 | backend-migrate、backend、dispatcher、interactive、worker | 迁移成功才放行 API 和消费者。interactive 消费 interactive，worker 覆盖 agent、external、background、maintenance |
| 数据 | PostgreSQL 18 含 PGroonga 和 pgvector、事件 Redis、专用 Broker、RustFS、bucket-init | 使用 Compose 指定扩展镜像，数据库和桶持久化，初始化可重复，Broker 独立实例、独立凭据、禁止淘汰任务 |
| 执行 | OpenSandbox Server、execd、egress、桌面沙箱镜像 | 仅受信任的沙箱管理服务持有运行时管理权限。业务容器及用户代码不能访问 Docker socket，隔离用户目录 |
| 上游 | 内网模型、Embedding、Dify 已发布应用、Hermes Profile Gateway | 由各系统负责人提供内网地址、模型名、证书、测试账号和只读样例，逐个核实依赖 |

规划容量时记录 CPU 架构、可用内存、磁盘及镜像展开空间、模型并发、同时工作的成员和沙箱数。用实际工作负载测单沙箱与 Worker 峰值。按目标并发压测并记录队列等待、首字延迟、完成耗时和内存峰值，再决定并发与容量。模型可单独使用 GPU 主机。未实测前不承诺人数或时延。

## 3. 交付包与构建

已有入口在 [Compose](../../../deploy/docker-compose/compose.yaml)、[构建脚本](../../../deploy/kubernetes/scripts/build-and-push.sh)、[离线配置](../../site/docs/deployment/backend-config.md#isolated-deployments) 和 [部署指南](../../site/docs/deployment/docker-compose.md)。以下文件是建议新增的交付契约。

| 产物 | 内容 |
|---|---|
| manifest.json | 包版本、源码 SHA、目标 OS/架构、Docker/Compose 已测版本、迁移目标、各镜像引用和内容 ID、文件大小与 SHA-256、启用项、外部前提 |
| images/ | 可 docker load 的分卷或单包。应用前后端同一提交，所有基础及动态镜像固定版本，记录镜像仓库摘要和导入后可核对的本地 ID |
| deploy/ | Compose 原文件、拟新增 compose.offline.yaml、可选 compose.ca.yaml、配置模板、内网证书说明、入口代理示例。仅放公开证书 |
| scripts/ | 拟新增打包、预检、安装、验收、备份和恢复入口。失败返回非零，输出失败项与修复步骤，日志脱敏，重复安装不得重置密钥和卷 |
| evidence/ | 版本、签名校验结果、测试报告模板、组件许可清单、网络拒绝记录摘要。包签名公钥经独立渠道交付 |

1. 联网构建机按目标架构构建。设置 `NEXT_PUBLIC_MCP_ALLOW_REMOTE_ICONS=false`，检查实际构建参数传到前端。内部仓库可作为中转，无仓库的内网主机使用归档导入。构建结束后解析最终镜像 ID，禁止交付浮动 latest。
2. 用与目标相同的 Compose 文件和可选组件配置 执行 `config --images`。再解析 opensandbox.toml 的 execd_image、egress.image、生产 sandbox.image 及可选文档解析镜像。包含初始化工具和独立 Broker。确认动态容器使用本地已导入的完整引用并且创建时不强制拉取。
3. 核对模型权重、分词器、字体、浏览器资源、插件和启动时下载的文件。由外部系统提供的内容写入前提清单并记录版本。对归档生成校验值并签名。测试移除一个动态镜像时预检能给出具体缺项。
4. 离线机验证签名、文件校验值、平台、磁盘、时钟、证书有效期、DNS、端口与卷权限，再执行 docker load。失败时不得启动迁移。严禁把生产 secrets 或展开后的完整 Compose 环境写入报告。

## 4. 安装与配置顺序

在 `deploy/docker-compose` 下工作。先复制 .env.example、config 下两个 YAML 示例及 opensandbox.toml.example 到对应去掉 .example 的文件。已有配置只校验不覆盖。

- .env 设置本包镜像引用和监听地址。代理仅对团队开放 HTTPS。数据库、Redis、对象存储、管理端口限制在服务网络。生产采用团队共享组织及受控成员加入流程，先建立管理员和试点工作区，普通成员无凭据管理权。
- 生产 local YAML 保留 `production.dynaconf_merge: true`。设置 `api.public_url` 为浏览器可达的后端入口，`frontend.base_url` 为页面入口，显式选 OpenSandbox 并匹配 domain、image、api_key 和运行时挂载路径。执行模型请求的服务都要信任内网 CA。基础设施证书可用 compose.ca.yaml。业务连接的私有 CA 由连接表单保存并限定到单个连接，不能扩大其他工作空间的信任范围。
- secrets YAML 配置数据库、对象存储、认证和稳定的 `auth.vault_key`。API 与消费者共用同一数据库和密钥。标准 Compose 提供 broker 服务、持久卷、认证、健康检查及消费者依赖。离线覆盖文件只固定镜像及离线策略。`production.multi_agent.broker_url` 指向该实例，不能指向事件 Redis 的另一个库。支持改用已有独立内网 Broker，避免同时启动两套。
- 设置内网模型及工具白名单。关闭 tracing、外部 exporter、MCP 远程图标，`mcp.outbound_policy` 使用 disabled 或 allowlist_only。外网出口默认拒绝，按服务放行内部 DNS、存储、模型与指定 Agent。覆盖浏览器、沙箱、Dify 插件节点和 Hermes 辅助模型，禁止云端回退。
- 将模型最长执行时间、任务超时、Worker 软硬限制、停止宽限和代理读取超时对齐。按当前 worker 启动校验计算下限，用慢模型验证关闭时有时间写回结果。队列积压和远端结果未知分开告警。

以下命令是**覆盖文件交付后**的目标流程。普通安装脚本会 pull，离线场景不用它。无私有 CA 时省略最后一个 -f 参数。

```bash
dc() {
  docker compose -f compose.yaml -f compose.offline.yaml -f compose.ca.yaml \
    "$@"
}
dc config --quiet
dc config --images
dc up -d --pull never
dc ps -a
dc logs --tail 100 backend-migrate bucket-init backend dispatcher interactive worker
```

安装程序先等待存储健康、bucket-init 与 backend-migrate 退出码为 0，再放行其余进程。若基础 Compose 未覆盖 Worker 依赖，在覆盖文件补齐。检查容器内 API `/health/ready` 和 OpenSandbox `/health`，并从团队终端检查入口。全新部署通过受控渠道交付一次性初始化密钥，只存摘要，日志和归档不得包含原文。预置空组织也要进入引导。已有业务数据但无所有者时转受控恢复。重复安装不得重新开放初始化。按[组织分发设计](2026-12-17-organization-agent-distribution-design.md)验证所有者、公共和个人空间。

## 5. 先验证环境，再交付业务闭环

### 5.1 旧版本对照与迁移

基线通过 workers profile、workspace_ids、multi_agent.external 和管理员凭据命令配置。仅在已获授权的隔离旧版副本中按[旧版接口说明](../../site/docs/guides/conversations/basics.md#delegate-to-an-external-service)采集对照结果。正式版本直接启用多智能体，数据库是业务连接与分发的唯一来源。不得将旧配置作为运行时后备或要求业务人员改 YAML。

升级前列出每个旧绑定的组织、空间、角色、协议、脱敏目标、授权成员和未决操作。只读预检后逐空间由管理员在管理中心核对并登记，旧空名单保持拒绝全部。原角色保留私有归属，旧权限不能因加入公共空间而扩大。登记结果按空间计数对账，报告遗漏、重复及暂停项。旧目标或凭据无法核实时保持暂停，不能向新服务重发。执行幂等回填和新旧数据对比后才能切换消费者版本。

### 5.2 无公网首轮使用

1. 页面尚未交付时先验证镜像、迁移、网络、初始化密钥和实际队列往返。保留未完成的端到端验收项。
2. 最终交付从独立空库经初始化向导创建组织和公共空间。管理员在模型管理接入内网模型，验证流式对话、工具调用及回传。测试仅提供模型列表的服务不能通过完整验收。
3. 按[第三阶段详设](2026-12-17-external-agent-onboarding-design.md)登记一项 Dify Agent 和一个 Hermes Profile，配置只读测试并核对业务运行数不变。发布一个助手及其依赖到公共空间，由成员从首页点名并发起自动委派。记录任务 ID、结果引用与脱敏远端证据。
4. 再分别验收 Workflow、Chatflow，验证授权和未授权成员、独立空间、模型切换、凭据轮换和断线恢复。新连接生效无需重启，工作空间无需加入部署白名单。另验断网环境下开发者文档及静态资源全部本地加载。
5. 本稿主验 Compose。实施计划中 Helm 交付单独验证渲染、安装、默认消费者和真实排队任务。一个平台的记录不可替代另一个平台。

## 6. 上线、回退与验收证据

| 编号 | 操作与必须观察到的结果 |
|---|---|
| O1 | 空缓存断网安装两次，第二次保留账号、桶、文件及密钥。篡改包、错误架构、缺镜像均在迁移前失败 |
| O2 | 新库及上一版脱敏副本均迁移到包内目标。实际创建会话、读取历史、执行任务，清理循环无缺表缺列。扩展可用 |
| O3 | 团队终端登录、刷新和恢复 SSE。Terminal 执行命令，Browser 打开内网样例页，文件保存后重连可读。新沙箱用户 HOME 存在且可写，Xorg 和 Neko 正常，另一成员无法复用签名链接越权 |
| O4 | 独立 Broker 暂停后恢复，队列可观测，消费者重启不重复提交远端。错误 CA、撤权、伪造工作区在发送业务数据前被拒 |
| O5 | 实际内网模型完成本地任务，四类外部绑定各完成一次，聊天续接同一会话。断开提交响应后显示 unknown，人工核对前无自动重发 |
| O6 | 检查浏览器网络、代理与出口日志，无依赖公网才能完成的步骤。记录被拦截的意外访问并处理。以试点并发记录完成率、延迟、资源峰值及积压恢复时长 |
| O7 | 独立恢复环境验证旧账号、文件、凭据解密及任务记录。记录实际恢复时间、恢复点和未决远端操作，值班人签收 |

升级前暂停新任务、排空消费者、登记未决远端操作，停止旧 API 和 Worker 写入。制作一致的 PostgreSQL、对象存储、持久沙箱数据及配置快照，分开托管 vault key，保存上一版镜像。迁移失败或关键验收失败时冻结写入，兼容性已证明才单独回退镜像，否则恢复同一时间点的数据和对应版本。隔离旧队列，按持久任务与远端记录核对后恢复派发，禁止盲目重放。恢复后先跑 O2、O3、O5 再开放。不得使用清卷命令处理升级失败。

## 7. 交给新会话

**可直接发送**：请基于包含 269f7237a 的 multi-agent 分支，阅读本文件和当前 AGENTS.md，先核对已有离线资产与未提交修改。先实现 O1 的可重复打包和预检，再结合实施计划 1A、6A 实现默认 Broker、Worker 和安装检查，最后完成真实断网联调和恢复演练。每个关注点单独提交评审，补齐中英文部署文档。不得操作生产数据或发布镜像到外部。缺少内网服务时给出未验收项和可复现命令，禁止将替身测试写成真实联调通过。
