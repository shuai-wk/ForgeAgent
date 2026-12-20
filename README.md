# ForgeAgent

按 [V2.1 开发基线](docs/forgeagent-v2.1-plan.md) 实施。当前交付 **阶段 1 · 单题自动修复**。LangGraph 调用统一模型网关，独立 Runner 在断网容器中复现库存重复退回、验证候选并从干净副本复测。通过后导出补丁和报告，保持原仓库不变。

[验收证据](docs/progress.md) · [真实单题报告](docs/evidence/phase1/live.json) · [补丁](docs/evidence/phase1/repair.patch) · [架构与边界](docs/architecture.md) · [开发规范](AGENTS.md)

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

### 2. 验证空库与账本

```sh
uv run --frozen python scripts/check_database.py
```

脚本创建随机命名的 Compose 项目、随机口令及 tmpfs 测试库，默认绑定 127.0.0.1 的 55432 端口。若端口占用，可设置 FORGEAGENT_TEST_PORT。脚本验证端口映射后执行升级、降级、再升级、结构比对及集成测试，最后清理该项目。无需创建 .env。不要向测试库写入要保留的数据。

### 3. 验证固定镜像与库存题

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
