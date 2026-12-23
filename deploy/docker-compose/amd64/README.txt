CubePlex | 银河麒麟 V10 x86_64 单机离线安装 | Docker 28 + docker-compose 2.40

请将完整目录放在 Linux 本地磁盘上。用可信的专用主机，预留至少 45 GiB 可用空间
和业务数据空间。默认向所有网卡开放 3000 和 8000，首次安装前限制访问。
OpenSandbox 需要挂载 /var/run/docker.sock，请勿在不可信的共享主机运行。

1. 在解包后的目录执行 sha256sum -c SHA256SUMS。
2. 用 docker version 和 docker-compose version 确认现有环境。脚本也支持 docker compose。
   需要本机 /var/run/docker.sock 和正常工作的 Docker 网桥及容器 DNS。
   不安装系统软件，不改动 Docker 配置。导入前请核对 images.txt，避免覆盖同名镜像标签。
3. 执行 sudo sh deploy.sh。脚本校验文件、导入九个镜像、初始化存储和密钥、
   迁移数据库、启动服务并检查就绪状态。全程不需要宿主机 Python、源码或镜像仓库。
4. 访问 http://服务器地址:3000，私下执行 sudo cat state/.setup-key，
   在首次安装页面创建管理员。完成后删除这个一次性文件，不要发送给他人。
   远程使用请在 state/config/app/config.production.local.yaml 中把 production 下的
   api.public_url、public_base_url 改为 API 地址，frontend_base_url 改为网页地址。
   对外服务请配置 HTTPS 及 auth.cookie_secure: true。
5. 模型权重、业务数据和第三方账号不在本包中。推理请使用离线网络内可访问的模型服务。
   参考 config/config.production.secrets.yaml.example，将 llm 配置写入
   state/config/app/config.production.secrets.yaml 的 production 节点，保留原有密钥。
   异步工具默认关闭。确认已授权的内网工具可用后，可在本地配置 production 下加入
   tool_jobs: {enabled: true}。不含可选的 Tempo 和 Docling 服务。

修改配置或重启（以下命令均在本目录以 Docker 管理员权限运行）
  docker-compose up -d --pull never --no-build --force-recreate
  docker-compose ps -a
  docker-compose logs --tail 100
  curl -fsS http://127.0.0.1:8000/health/ready

init 和 backend-migrate 成功退出 0 属正常现象。停止时执行 docker-compose down。
备份请先停止，再完整备份 state/ 并保留数字属主和权限。不要单独重置密钥或覆盖已有数据。
本包用于全新安装，已有实例先备份并验证升级兼容性。
