# ForgeAgent

按 [V2.1 开发基线](docs/forgeagent-v2.1-plan.md) 实施。当前交付 **阶段 6 · 受控仓库 Agent 工作流**。在项目工作台导入审核过的库存和运费快照，执行 BM25、符号与 pgvector 混合检索，按固定代次跳转原文。[索引设计](docs/rag-design.md) · [离线调试排名](docs/evidence/phase4/ranking.json)

在项目页选择库存、日期或分页练习，按需开启 Owner 审批，查看定位证据、候选版本和验证结果，下载补丁或独立复测。PostgreSQL 管理执行权，RabbitMQ 和 Celery 分发任务，Redis 唤醒 SSE。演示仅用离线回放。详见 [API 契约](docs/api-design.md) 和 [故障恢复](docs/task-state-machine.md)。

[验收证据](docs/progress.md) · [D36 真实单题报告](docs/evidence/phase6/live.json) · [补丁](docs/evidence/phase6/repair.patch) · [Agent 设计](docs/agent-design.md) · [架构与边界](docs/architecture.md) · [开发规范](AGENTS.md)

## 本机复现

在仓库根目录运行。使用 Git、uv 0.14.0、Python 3.12 和 Linux amd64 Docker Engine（含 Compose v2）。Windows 可用 Docker Desktop 的 WSL2 后端。首次同步依赖、准备镜像可能访问包和镜像仓库。默认流程不请求模型服务。

本次 Windows 工作区的 uv 和 Python 已安装在忽略目录内。仅在使用这份本地工具链时先在 PowerShell 运行以下命令。其他机器直接使用 PATH 中的 uv。

```powershell
$env:PATH = "$PWD\.tools\bin;$env:PATH"
$env:UV_PYTHON_INSTALL_DIR = "$PWD\.tools\python"
$env:UV_CACHE_DIR = "$PWD\.uv-cache"
$env:UV_LINK_MODE = "copy"
```

### 1. 安装与离线检查

```sh
uv lock --check
uv sync --frozen --extra dev
uv run --frozen ruff check .
uv run --frozen ruff format --check .
uv run --frozen mypy src
uv run --frozen pytest -q tests/unit
```

FastAPI 的 `GET /healthz` 由 HTTPX ASGI 测试覆盖，只表示进程存活。默认 pytest 只收集单测，避免在宿主导入受控仓库。CI 使用临时 PostgreSQL 服务做迁移和集成检查，不运行下方需要直接控制 Docker 的样本脚本。

### 2. 验证迁移、账本、身份和任务

```sh
uv run --frozen python scripts/check_database.py
```

脚本创建一次性 PostgreSQL、Redis 和随机口令，默认使用回环端口 55432、56379。若占用，调整 FORGEAGENT_TEST_PORT、FORGEAGENT_REDIS_PORT。执行 0005 → 0006、降级、再升级、结构比对和集成测试后清理。无需创建 .env。

可选页面测试使用本机 Edge 和端口 58193。PowerShell 设置 `$env:FORGEAGENT_CHECK_UI="1"`，改用 `uv run --frozen --with playwright python scripts/check_database.py`。完成后执行 `Remove-Item Env:FORGEAGENT_CHECK_UI`。

完整离线演练还要先按第 3 节准备并验证 Runner 镜像。仅在受信工作树运行。RabbitMQ 使用回环端口 55672，可用 FORGEAGENT_AMQP_PORT 调整。脚本会停止和恢复本次专用 Broker、注入 Worker 退出、跑双用户复测和 30 个调度对照，再清理临时栈。任务和 UI 开关同时开启时还验证浏览器导入、向量批次、搜索、源码跳转、多轮问答、刷新恢复、重建、回退以及问答转修复、计划审批和报告返回。独立的 AGENT 开关会执行三道已登记练习、正常对照和分页补丁复测。

```powershell
$env:FORGEAGENT_CHECK_AGENT = "1"
$env:FORGEAGENT_CHECK_TASKS = "1"
$env:FORGEAGENT_CHECK_UI = "1"
try { uv run --frozen --with playwright python scripts/check_database.py }
finally { Remove-Item Env:FORGEAGENT_CHECK_AGENT, Env:FORGEAGENT_CHECK_TASKS, Env:FORGEAGENT_CHECK_UI }
```

### 复算离线检索基线

在测试栈关闭后执行以下命令。脚本在一次性库中直接驱动与 Worker 相同的构建和查询服务，重写 [ranking.json](docs/evidence/phase4/ranking.json)。计时和执行计划因机器与缓存而异。

```powershell
$env:FORGEAGENT_EVAL_INDEX = "1"
try { uv run --frozen python scripts/check_database.py }
finally { Remove-Item Env:FORGEAGENT_EVAL_INDEX }
```

### 启动本地项目工作台

先准备第 3 节的固定镜像。在上述测试结束后，使用 PowerShell。仅用于本机演示，注册默认关闭。数据库使用 tmpfs，停止容器会丢失数据。

```powershell
$env:FORGEAGENT_TEST_PASSWORD = uv run --frozen python -c "import secrets; print(secrets.token_hex(24))"
$env:FORGEAGENT_JWT_SECRET = uv run --frozen python -c "import secrets; print(secrets.token_hex(32))"
$env:FORGEAGENT_DEMO_REGISTER = "1"
$env:FORGEAGENT_ORIGIN = "http://localhost:8000"
docker compose -p forgeagent-demo --profile test up -d --wait db redis broker
uv run --frozen alembic upgrade head
uv run --frozen python scripts/task_demo.py
```

打开 [localhost:8000](http://localhost:8000)，使用支持 localhost Secure Cookie 的浏览器。注册登录并创建项目。选择 shipping 的 e47d4625 提交，点击「导入版本」，等待「已发布」。搜索 Parcel.units 并点击结果打开原文。点击「增量重建」后可以选择第一代，再点「设为当前版本」回退。也可导入 be08552a 查看重命名后的 parcels.py。修复区域可选择三个受控练习，库存题还支持从回答创建任务。可以离开页面后重新选取任务。只有 Owner 可以查看其他成员的任务。另一个终端可用 `uv run --frozen forgeagent projects` 列出自己的项目。等任务结束后按 Ctrl+C 停止前台进程，在原终端执行 `docker compose -p forgeagent-demo --profile test down --volumes`。删除申请只登记清理 ID，后续阶段执行清理。

### 体验多轮问答

1. 在已发布的 shipping 第一版提问「普通地区 501 克运费多少？」再问「那偏远地区呢？」。点击两处引用分别核对计重规则与费率。刷新页面恢复个人会话。
2. 导入第二版，新会话使用新版费率。切回旧版可以查看原对话。另建项目导入 inventory，提问「为什么重复取消会多退库存？」。有修复权限的成员可查看草稿，明确确认后才会提交固定库存练习。
3. 检索使用 BM25、符号和本地哈希向量。生成使用规则提取和网关回放，服务端从本次候选还原引用。回答范围仅覆盖部分样本问题，不能据此推断真实模型效果或通用自动修复能力。请勿输入凭据。

[本机部署、资源和故障处理](docs/deployment.md) · [会话接口](docs/api-design.md) · [评测分组](docs/evaluation-plan.md)

### 查看计划与独立复测

选择「闰年日期」，勾选「计划需 Owner 审批」，提交后等待 WAITING_APPROVAL。项目 Owner 可打开该任务，核对定位、文件、修改意图与测试配置，批准或拒绝。只有匹配当前计划的批准才能重新排队。成功后点击「查看候选与工具记录」查看各版差异，「独立复测」会创建新任务，在干净环境中重新验证同一补丁，不调用模型。「重新修复」另建预算，需再次确认。

网页和常规脚本默认离线。D36 的一次单独授权仅覆盖合成库存题。该次 DeepSeek Flash 生成的补丁通过干净复测和独立验收。此项为单题 L2 证据，10 道修复保留题未运行，尚无通用修复率。

### 3. 验证固定镜像与库存题（独立 CLI 回归）

只在受信主机、已审核工作树下执行。Docker 必须有权只读挂载当前项目。基础镜像和 PostgreSQL 镜像分别固定在 [Dockerfile](deploy/fixture.Dockerfile) 与 [Compose](compose.yaml)。

```sh
uv run --frozen python scripts/build_fixture.py
uv run --frozen pytest -q tests/isolation
uv run --frozen forgeagent repair --mode replay
```

构建时按 uv.lock 校验 Linux pytest 包，记录完整镜像 ID 到 .tools/fixture.id。已有镜像且依赖未变时可直接运行后两条命令。测试不自动拉取镜像。Docker 不可用时拒绝运行样本。

命令行会输出 `.forgeagent/runs/<任务 UUID>/report.json`。成功时同目录有 `repair.patch`，可在仓库根目录用 `git apply --check --directory=fixtures/inventory/repo <补丁文件>` 核对。运行 `uv run --frozen forgeagent repair --normal` 应返回退出码 1 和 `BASELINE_NOT_REPRODUCED`，无模型调用、无补丁。报告目录默认由本机维护者管理。

### 4. 可选的付费单题试跑

需要单独授权。只允许预置合成库存题和 DeepSeek Flash，配置、预算和命令见 [网关说明](docs/model-gateway.md)。不能把历史试跑额度用于新的请求。代码中没有默认密钥，也不会自动读取其他项目的配置。

## 项目入口

| 入口 | 用途 |
|---|---|
| [src/forgeagent/llm](src/forgeagent/llm) | 结构化聊天、固定回放、显式授权的 OpenAI 兼容适配器 |
| [src/forgeagent/db](src/forgeagent/db) 和 [migrations](migrations) | PostgreSQL 预算预留、结算、Alembic 版本 |
| [Runner](src/forgeagent/runner) | 私有管道、单次授权、白名单补丁、资源限制与外部验证 |
| [修复图](src/forgeagent/agent/repair.py) | 有限读取、结构化编辑、候选重试与独立验证 |
| [库存题清单](fixtures/inventory/manifest.json) | 固定 Git 提交、目标失败、回归及独立验收 |
| [tests](tests) 和 [CI](.github/workflows/ci.yml) | 单测、集成测试和流水线 |

真实模型默认关闭。仅设置密钥不会放行调用。当前不接收用户提供的任意路径、命令或执行镜像。[评测台账](docs/evaluation-plan.md) 列出调试题和未完成的日期、分页样本。
