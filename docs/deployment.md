# 本机部署与验收

仅用于受信的本地合成样本环境。应用绑定 127.0.0.1，临时演示库使用 tmpfs，阶段 8 的独立工作台使用持久卷。不要把本地注册和测试凭据暴露到公网。

## 启停

1. 按 [README](../README.md) 同步 Python 3.12 环境，准备固定镜像和三个本地依赖。先确认 55432、56379、55672、8000 可用。演示和验收栈不要同时启动。
2. 有既有数据时先停写、备份并在副本演练恢复。使用相同测试库配置执行 `uv run --frozen alembic upgrade head` 和 `uv run --frozen alembic current`，核对 0007。演示脚本使用随机口令，重启进程时沿用原环境。
3. 通过 `uv run --frozen python scripts/task_demo.py` 前台启动 API、Relay、扫描器及各消费池。保留本地安全 Cookie 和同源设置。启动器移除模型密钥。/healthz 仅测进程存活。依次验证登录、导入、提问、刷新、打开引用。
4. 停止前等待在途回答与任务完成。Ctrl+C 停止前台进程。仅在确认数据可丢弃后执行 README 中演示栈清理命令。退回 0005 前必须先处理所有待审批任务，降级会丢弃 workflow 中的计划、来源和候选历史。继续降级到 0004 会移除个人会话、消息、事件和连接租约，无法靠再升级找回内容。回退时优先恢复升级前备份并配套使用旧应用。

## 容量与故障

- API 单进程连接池 5，两个问答进程各 1，索引和两个向量进程各 1，修复执行引擎每进程 2，另计检查点、Relay、扫描器和维护连接。按基线 §9 部署前核对总连接数。每个问答进程串行执行，禁止把修复队列接到问答池。
- 提交后长期排队先检查 RabbitMQ、Relay 和 fa.chat 消费者。消息行在发布前设置 30 秒重发时间，重复投递只有一次领取机会。排队 300 秒或领取后 60 秒超期由扫描器标为中断。重启后等待扫描，再显式重试。不要向队列注入源码、提示词或手工篡改状态。
- 若遇 429，按 Retry-After 等待，关闭多余标签页。过期连接租约在后续建连时清理。令牌续期失败应重新登录。引用不可见先检查成员权限、版本和代次。不要以新版文件代替旧引用。
- 使用 [故障与浏览器检查](../scripts/check_database.py) 时按 README 开启任务与 UI 检查。脚本只用于独立临时栈。长时压力、生产凭据管理和跨机器故障转移仍未验证。

## 阶段 8 · 持久化本机部署

在安装 Docker Desktop 的 Windows 主机上按 README 准备 uv、Python 3.12、固定 Runner 镜像。需要支持 Compose 的 `!reset`。在项目根目录启动，命令只面向自用演示，不开放公网。

```powershell
uv sync --frozen --extra dev
$env:FORGEAGENT_RERANK = '1'
$env:FORGEAGENT_OBSERVE = '1'
uv run --frozen python scripts/showcase.py serve
```

两个开关均可省略，默认关闭。入口为 [Nginx](http://localhost:58194/)，代理到宿主 8000，禁用响应缓冲和访问日志。代理依赖 Docker Desktop 的 host.docker.internal。检查 [/healthz](http://localhost:58194/healthz) 和 [/v1/health/ready](http://localhost:58194/v1/health/ready)。前者仅验证进程，后者检查 PostgreSQL 版本号和 Redis，排队异常还需检查 Broker 与消费进程。启动时会自动备份和迁移，停机时会保留数据库、消息卷和本地产物。每次启动生成新会话签名密钥，需要重新登录。

- 工作目录为 `.forgeagent/showcase`，其中 password、artifacts、backups 仅供本机账户使用。保管好口令和备份，不要上传或拷贝给第三方。文件备份包含原始数据，不跟随在线清理自动到期，按需要单独清理。禁止用临时栈的 down --volumes 操作持久栈。
- 启用观测后打开 [Grafana](http://localhost:53000/d/forgeagent)，本地匿名只读。OTLP 发送到回环端口 54318，Prometheus 统计操作，Tempo 可按任务详情中的追踪 ID 检索。内置计数器仅有 operation 和 outcome 维度，进程退出时重置。原始聚合接口 /internal/metrics 默认关闭，即使开启也须单独的 Bearer 令牌且不经 Nginx 公开。观测栈限 2 CPU、2 GiB，代理限 0.5 CPU、96 MiB。资源有限时先关闭观测，不要减少受信隔离。
- 启动器使用本地卷。单独部署 S3 适配器时给 API、Worker、扫描器配置相同的 FORGEAGENT_S3_ENDPOINT、FORGEAGENT_S3_BUCKET、FORGEAGENT_S3_KEY、FORGEAGENT_S3_SECRET 和可选 FORGEAGENT_S3_REGION。使用专用私有、未启用版本历史的桶，仅授权 forgeagent/ 前缀的读写、列举和条件删除。远端必须 HTTPS，HTTP 仅供回环测试。受控样本默认不外发。旧本地键仍从本地读取，s3: 键依赖原桶，不允许直接切换桶或端点。清理失败时恢复原配置再重试。正式远端需单独备份和授权。
- 备份和恢复前先 Ctrl+C 停写。下列命令分别创建时间戳备份、核对最近一份完整备份的校验和并恢复到独立库 showcase_restore 和 restored-artifacts 目录。不会覆盖在线数据库，不自动切换流量。副本已存在时停止，需先核对并另存。回滚时采用迁移前备份配套旧应用，降级 0006 会清除共享熔断状态，无法恢复已过期正文。

```powershell
uv run --frozen python scripts/showcase.py backup
uv run --frozen python scripts/showcase.py restore-copy
```
