<h1 align="center">ForgeAgent</h1>

<p align="center"><strong>从带源码引用的问答，到经过独立验证的 Python 修复补丁</strong></p>

<p align="center">
  <a href="https://github.com/shuai-wk/ForgeAgent/actions/workflows/ci.yml"><img alt="持续集成" src="https://github.com/shuai-wk/ForgeAgent/actions/workflows/ci.yml/badge.svg?branch=main"></a>
  <a href="pyproject.toml"><img alt="Python 3.12" src="https://img.shields.io/badge/Python-3.12-3776AB?logo=python&amp;logoColor=white"></a>
  <a href="src/forgeagent/api/main.py"><img alt="FastAPI" src="https://img.shields.io/badge/API-FastAPI-009688?logo=fastapi&amp;logoColor=white"></a>
  <a href="src/forgeagent/tasks/execution.py"><img alt="LangGraph" src="https://img.shields.io/badge/Agent-LangGraph-204C45"></a>
  <a href="compose.yaml"><img alt="PostgreSQL 与 pgvector" src="https://img.shields.io/badge/PostgreSQL-pgvector-4169E1?logo=postgresql&amp;logoColor=white"></a>
</p>

<p align="center">
  <a href="#case">修复实例</a> · <a href="#design">工程设计</a> · <a href="#results">实测证据</a> · <a href="#start">快速启动</a> · <a href="#demo">操作演示</a> · <a href="#verify">测试与排障</a>
</p>

ForgeAgent 是我为受控 Python 仓库开发的代码问答与修复平台。开发者可以追溯回答引用的代码版本，审阅 Agent 的修改计划，下载通过验证的补丁，再用干净环境独立复测。

我把**代码检索、异步任务调度和隔离验证**串成了一条可复查的工作流。版本更新后，旧回答仍能定位到原始代码。Worker 退出后，新进程可以复用已保存的模型决策。补丁只有通过干净复测和独立验收，才会开放下载。

> [!TIP]
> **快速评审**　从[两行补丁](docs/evidence/phase6/repair.patch)看起，对照[验证报告](docs/evidence/phase6/live.json)和[故障恢复测试](scripts/check_tasks.py)。<br>
> **本地体验**　[命令行回放](#start)只需 Python 环境和 Docker，运行[完整工作台](#web)可体验审批和下载。两条路径都无需模型密钥。

<a id="case"></a>

## 一次修复是怎样完成的

**同一张订单收到了两次取消通知。** 初始可用库存为 7，订单数量为 3。首次取消后库存回到 10，重复通知又让它变成了 13。[回归用例](fixtures/inventory/repo/test_inventory.py#L15-L18)要求第二次取消后仍为 10。

<p align="center">
  <a href="docs/assets/chat.png"><img src="docs/assets/chat.png" width="660" alt="工作台离线问答定位到 inventory.py 第 12 至 15 行，解释重复退库并提供修复草稿入口"></a>
</p>

工作台把回答绑定到提交 `83fff35d` 的第一代索引。点击引用可以核对 [`cancel` 的原始实现](fixtures/inventory/repo/inventory.py#L12-L15)。确认草稿后，修复任务先在容器里复现失败，才允许模型提出修改。

下面是单独授权的 **DeepSeek Flash** 试跑生成的[补丁节选](docs/evidence/phase6/repair.patch)。已取消的订单直接返回当前库存，首次取消仍执行原逻辑。

```diff
 def cancel(order: Order, available: int) -> int:
     """Return the new stock level. Cancellation may be delivered repeatedly."""
+    if order.cancelled:
+        return available
     order.cancelled = True
     return available + order.quantity
```

| 验证关口 | 系统检查什么 | 这次的结果 |
| --- | --- | --- |
| 复现 | 目标断言按预期失败，已有回归保持通过 | 3 项中只有重复取消失败 |
| 候选测试 | 只改允许的源码，完整收集可见用例 | 3 项通过 |
| 干净复测 | 从原始提交重新应用同一补丁，在新容器运行 | 3 项通过 |
| 独立验收 | 容器输出行为观测，预期结果留在容器外 | 2 项通过，允许发布 |

候选、复测和验收的补丁与工作树摘要分别一致。可在[原始报告](docs/evidence/phase6/live.json)中逐项比对 `patch_hash` 和 `workspace`。如果基础版本已经全绿，流程返回 `BASELINE_NOT_REPRODUCED`，无需调用模型，也不会发布补丁。

<details>
<summary><strong>查看离线工作台实拍 · Owner 审批前后</strong></summary>

| 等待审批 | 发布与独立复测 |
| :---: | :---: |
| [![等待 Owner 核对计划并批准或拒绝](docs/assets/approval.png)](docs/assets/approval.png) | [![修复成功后可下载补丁、报告或独立复测](docs/assets/jobs.png)](docs/assets/jobs.png) |

这是同一条离线任务。等待审批时释放执行槽，批准后由新尝试接手，所以右图显示“第 2 次尝试”。点击图片可放大。

</details>

<a id="design"></a>

## 工程设计与取舍

```mermaid
flowchart TB
    UI["浏览器工作台"] <-->|"HTTP / SSE"| API["FastAPI · 身份与项目授权"]
    API --> DB[("PostgreSQL + pgvector<br/>索引 · 任务 · 事件 · 预算")]
    DB -->|"待投递记录"| Relay["Relay"]
    Relay --> MQ["RabbitMQ"]
    MQ --> Q["Celery · 索引与问答"]
    MQ --> W["Celery · 修复 Worker"]
    Q --> DB
    W -->|"领取、续约、检查点"| DB
    W --> G["LangGraph · 修复流程"]
    G --> M["模型网关<br/>离线回放 / 授权试跑"]
    G --> T["MCP 子进程<br/>读源码、校验补丁"]
    G --> R["受信 Runner"]
    R --> D["一次性 Docker 容器"]
```

### 关键问题与实现

| 工程问题 | 实现与取舍 | 从哪里看代码 |
| --- | --- | --- |
| **代码检索** · 新版本重命名了文件，旧引用怎么办？ | 用 Python AST 切分代码，融合 BM25、符号匹配和 pgvector 排名。会话固定到构建代次，服务端只从本次候选还原路径和行号。向量不可用时显式降级。 | [检索与融合](src/forgeagent/indexing/search.py) · [引用校验](src/forgeagent/qa/context.py) |
| **异步一致性** · 数据库提交后，队列恰好停机怎么办？ | 将任务状态、事件和 Outbox 放在同一事务中。Relay 在事务外投递，允许消息重发。Worker 领取时校验调度代次，写回时校验尝试号、版本和租约。 | [任务事务](src/forgeagent/tasks/service.py) · [消息投递](src/forgeagent/tasks/relay.py) |
| **断线恢复** · 浏览器断开会重新产生模型费用吗？ | 生成与 SSE 订阅分离。PostgreSQL 保存有序事件，Redis 用于限流和任务通知。重连按序号补读，生成中断则保留部分正文，用户明确重试才新建回答。 | [消息生成](src/forgeagent/qa/worker.py) · [断流测试](tests/integration/test_chat.py) |
| **Agent 编排** · 谁决定下一步可以做什么？ | LangGraph 约束复现、定位、计划、候选和验证的顺序。审批绑定计划版本与哈希。恢复时校验基础树和镜像，复用已接受的决策，保留预算。 | [工作流](src/forgeagent/tasks/execution.py) · [审批竞态](tests/integration/test_approval.py) |
| **执行隔离** · 如何防止模型改测试或执行任意命令？ | MCP 工具只接受受限参数，写入核对父版本和树哈希。只有 Runner 控制 Docker，使用无网络、只读挂载、非 root 用户及 CPU、内存、进程数限制。 | [工具契约](src/forgeagent/agent/tools.py) · [容器配置](src/forgeagent/runner/container.py) · [结果验证](src/forgeagent/runner/verify.py) |
| **成本控制** · 调用后进程崩溃，费用如何处理？ | 网关在请求前原子预留额度，返回后结算。未确认的预留转为 `UNKNOWN`，继续占用额度，防止重领任务时重复消费。 | [模型网关](src/forgeagent/llm/gateway.py) · [持久账本](src/forgeagent/db/ledger.py) |

**一次故障演练**　我让 RabbitMQ 停机后提交两条任务，恢复投递后，再让一个 Worker 在保存计划后退出。接手进程必须重新验证基础版本，但可以复用计划。最终两条任务分别在第 1、2 次尝试完成，数据库只记录了两次模型回放。[演练脚本](scripts/check_tasks.py)同时断言了调用数、尝试号和验证结果。

<a id="results"></a>

## 实测结果与适用范围

| 检查 | 结果 | 证据与限制 |
| --- | --- | --- |
| 代码检索 | Recall@5 **82.67%**，MRR@10 **0.7067** | [逐题结果与查询计划](docs/evidence/phase4/ranking.json) · 30 道调试题中 25 道可回答题，使用本地哈希向量 |
| 真实模型修复 | **1 次**调用，327 输入 / 73 输出 Token，估算 **$0.0001857** | [单题报告](docs/evidence/phase6/live.json) · 合成库存题，按试跑时高峰价估算 |
| 离线修复回放 | 库存、闰年、分页 **3 题通过**，正常对照未发布补丁 | [隔离验收脚本](scripts/check_agent.py) · 固定模型输出，实际运行容器测试 |
| 自动化检查 | **85** 项单测、**42** 项集成测试、**11** 项隔离测试通过 | [阶段 8 验收记录](docs/progress.md) · [CI 配置](.github/workflows/ci.yml) |
| 故障恢复 | 专用进程终止 **15/15** 次成功重领，最长 **23.311 秒**。20 次取消竞态均只有一个终态 | [演练原始数据](docs/evidence/phase7/recovery.json) · [竞态逐项记录](docs/evidence/phase7/races.json) |

5 道无答案调试题也都检索到了候选。因此系统在回答前还要检查证据是否足够。检索召回率不能直接解释为回答正确率。

> [!IMPORTANT]
> 当前只支持登记的合成样本。代码问答使用本地检索和规则回放，修复入口限定三个练习。真实模型只复核了库存一题，[10 道修复保留题](docs/evaluation-plan.md)尚未运行。现有结果不代表任意仓库的修复成功率。

<a id="start"></a>

## 快速启动

| 想做什么 | 需要什么 | 入口 |
| --- | --- | --- |
| 阅读实现、运行单测 | Git、Python 3.12、uv | [安装依赖](#install) |
| 本地生成库存补丁和测试报告 | 再准备 Linux amd64 Docker Engine | [命令行回放](#cli) |
| 体验问答、审批、下载和复测 | 再准备 Docker Compose v2 和浏览器 | [部署工作台](#web) |

<a id="install"></a>

### 1. 安装依赖

以下命令在仓库根目录执行。项目锁定 Python 3.12，CI 使用 uv 0.14.0。Windows 可使用 Docker Desktop 的 WSL2 后端。首次同步依赖和构建镜像需要访问软件包及镜像仓库。

```sh
git clone https://github.com/shuai-wk/ForgeAgent.git
cd ForgeAgent
uv python install 3.12
uv lock --check
uv sync --frozen --extra dev
uv run --frozen pytest -q tests/unit
```

<details>
<summary>已有仓库内置的 Windows 本地工具链？</summary>

仅当工作区已存在 `.tools/bin` 和 `.tools/python` 时，在执行 uv 命令前运行下列 PowerShell 设置。新克隆的仓库不包含这些本机目录。

```powershell
$env:PATH = "$PWD\.tools\bin;$env:PATH"
$env:UV_PYTHON_INSTALL_DIR = "$PWD\.tools\python"
$env:UV_CACHE_DIR = "$PWD\.uv-cache"
$env:UV_LINK_MODE = "copy"
```

</details>

<a id="cli"></a>

### 2. 构建测试镜像并运行一次修复

只在受信工作树中执行。Docker 必须能只读挂载项目目录。构建脚本按 `uv.lock` 校验 Linux 测试依赖，把完整镜像 ID 写入 `.tools/fixture.id`。Docker 不可用时，Runner 会拒绝执行。

```sh
docker version
uv run --frozen python scripts/build_fixture.py
uv run --frozen pytest -q tests/isolation
uv run --frozen forgeagent repair --mode replay
```

**预期结果**　终端输出报告路径。打开 `.forgeagent/runs/<任务 UUID>/report.json`，检查 `status` 为 `SUCCEEDED`，同目录应有 `repair.patch`。该路径无需启动数据库或队列。

**验证反例**　执行 `uv run --frozen forgeagent repair --normal`。退出码 1 和 `BASELINE_NOT_REPRODUCED` 是预期结果。正常版本没有复现缺陷，模型调用数应为 0，也不应生成补丁。

<a id="web"></a>

## 阶段 8 · 持久化工作台

完成依赖同步和镜像构建后，打开 Docker Desktop，在仓库目录运行以下命令。请先停止占用相同端口的工作台。此模式使用独立的本地卷，保留账号和项目，不迁移原临时演示数据。

```powershell
uv run --frozen python scripts/showcase.py serve
```

看到启动提示后打开 [工作台](http://localhost:58194/)。选择修复任务即可查看时间线、版本之间的派生关系、增删行、每轮失败项、复测结果和模型用量。按 Ctrl+C 停止。下次使用相同命令启动。备份、恢复到副本、精排开关和观测面板见[部署说明](docs/deployment.md)。[阶段 8 登记](docs/phase8.md)列出了适用范围和验证限制。

## 临时工作台

完成上面的镜像构建后，启动数据库、Redis 和 RabbitMQ，再由前台脚本启动 API、Relay、扫描器和各队列 Worker。**只需选择一种终端**，在同一终端内依次执行。无需创建 `.env`。

> [!WARNING]
> 这是本地演示配置。数据库使用 `tmpfs`，停止数据库容器会丢失数据。不要暴露到公网或导入真实秘密。启动前检查端口 `8000`、`55432`、`56379`、`55672`，并关闭占用相同端口的测试栈。

### Windows · PowerShell

```powershell
$env:FORGEAGENT_TEST_PASSWORD = uv run --frozen python -c "import secrets; print(secrets.token_hex(24))"
$env:FORGEAGENT_JWT_SECRET = uv run --frozen python -c "import secrets; print(secrets.token_hex(32))"
$env:FORGEAGENT_DEMO_REGISTER = "1"
$env:FORGEAGENT_ORIGIN = "http://localhost:8000"

docker compose -p forgeagent-demo --profile test up -d --wait db redis broker
uv run --frozen alembic upgrade head
uv run --frozen python scripts/task_demo.py
```

<details>
<summary><strong>Linux / WSL2 · Bash</strong></summary>

```bash
export FORGEAGENT_TEST_PASSWORD="$(uv run --frozen python -c 'import secrets; print(secrets.token_hex(24))')"
export FORGEAGENT_JWT_SECRET="$(uv run --frozen python -c 'import secrets; print(secrets.token_hex(32))')"
export FORGEAGENT_DEMO_REGISTER=1
export FORGEAGENT_ORIGIN=http://localhost:8000

docker compose -p forgeagent-demo --profile test up -d --wait db redis broker
uv run --frozen alembic upgrade head
uv run --frozen python scripts/task_demo.py
```

</details>

| 入口 | 如何确认启动成功 |
| --- | --- |
| [工作台](http://localhost:8000/) | 显示「注册并登录」。请使用与 `FORGEAGENT_ORIGIN` 完全一致的地址 |
| [存活检查](http://localhost:8000/healthz) | 返回 `{"status":"ok"}`，只说明 API 进程存活 |
| [交互式 API 文档](http://localhost:8000/docs) | 查看请求模型和响应结构，鉴权示例见 [API 契约](docs/api-design.md) |

<a id="demo"></a>

### 跟着界面走一遍

1. **定位问题**　注册并新建项目。选择 `inventory`，点击「导入版本」，等到「已发布」。在「代码问答」中输入“为什么重复取消订单会多退库存？”，点击引用核对源码。
2. **审批修复**　在修复区勾选「计划需 Owner 审批」，再点击回答下的「查看修复草稿」并确认。任务进入 `WAITING_APPROVAL` 后，项目创建者可以查看文件、意图和验证配置，点击「批准计划」。
3. **核对结果**　等到 `SUCCEEDED`，查看候选与工具记录，下载补丁和报告。「独立复测」用同一补丁创建新任务，模型调用数应为 0。「重新修复」会重新分配任务预算。
4. **验证版本隔离**　导入 `shipping` 的 `e47d4625`，询问“普通地区 501 克运费多少？”再问“那偏远地区呢？”。第一版分别为 1000、1500 分。导入 `be08552a`，在新会话中重问，结果变为 1050、1550 分。切回旧代次，原会话仍引用旧版代码。

也可以直接从修复区选择「闰年日期」或「末页分页」。从另一终端运行 `uv run --frozen forgeagent projects`，按提示登录，可核对当前账号有权访问的项目。

<details>
<summary>项目权限与接口开发</summary>

Owner 可以管理成员、审批计划并查看项目内任务。Developer 可以提交修复、查看自己的任务。Viewer 可以浏览源码和使用问答。个人会话只对本人开放，移除成员后原有链接也会重新校验权限。

后端使用 FastAPI、Pydantic 和 SQLAlchemy 异步接口，Alembic 管理迁移。前端使用 Jinja2、原生 JavaScript 和 EventSource，无需单独构建。接入客户端时，先按 [API 示例](docs/api-design.md)完成认证，创建任务时携带 `Idempotency-Key`，断线后用 `Last-Event-ID` 补读事件。

</details>

### 停止和清理

等待任务完成，按 **Ctrl+C** 停止前台进程。只重启应用时保留原终端的环境变量。确认演示数据可以丢弃后，在原终端清理本次演示栈。

```sh
docker compose -p forgeagent-demo --profile test down --volumes
```

<a id="verify"></a>

## 测试与排障

提交前使用以下检查。最后一条命令创建临时 PostgreSQL 和 Redis，验证 `0005 → 0006 → 0007`、降级、空库重建和结构一致性，跑完集成测试后自动清理。不要与演示栈同时启动。

```sh
uv lock --check
uv sync --frozen --extra dev
uv run --frozen ruff check .
uv run --frozen ruff format --check .
uv run --frozen mypy src
uv run --frozen pytest -q tests/unit
uv run --frozen python scripts/check_database.py
```

### 阶段 7 故障演练

新发布的补丁和报告写入本地卷。API、修复 Worker 和扫描器应使用相同的 `FORGEAGENT_VOLUME` 绝对路径，默认是仓库下的 `.forgeagent/artifacts`。只给这些服务访问权限。下载与复测有效期 7 天。启动 `uv run --frozen python -m forgeagent.tasks.relay scan` 会回收孤儿对象并执行已申请的项目删除，删除前请备份数据库和对应卷。

仅在已审核的本地环境构建并验证 Runner 镜像后，单独执行下列命令。不要与 `FORGEAGENT_CHECK_TASKS` 同时启用。脚本只停止随机命名的专用测试栈，结束后清理 Compose 卷和临时产物目录。逐轮结果写入 `.forgeagent/recovery.json` 和 `.forgeagent/races.json`，后续演练会覆盖。容器重启与整机恢复的范围见[故障复盘](docs/phase7.md)。

```powershell
$env:FORGEAGENT_CHECK_RECOVERY = "1"
try { uv run --frozen python scripts/check_database.py }
finally { Remove-Item Env:FORGEAGENT_CHECK_RECOVERY }
```

<details>
<summary><strong>完整离线验收 · 故障注入、浏览器、三题隔离回放</strong></summary>

先构建并验证测试镜像。以下 PowerShell 命令需要本机 Edge、空闲端口 58193 和 Docker。仅在已审核的工作树运行。[CI](.github/workflows/ci.yml) 不会在外部 PR 中执行这组特权测试。

```powershell
$env:FORGEAGENT_CHECK_AGENT = "1"
$env:FORGEAGENT_CHECK_TASKS = "1"
$env:FORGEAGENT_CHECK_UI = "1"
try { uv run --frozen --with playwright python scripts/check_database.py }
finally { Remove-Item Env:FORGEAGENT_CHECK_AGENT, Env:FORGEAGENT_CHECK_TASKS, Env:FORGEAGENT_CHECK_UI }
```

- [CHECK_TASKS](scripts/check_tasks.py) 演练队列停机、重复投递、计划保存后退出、死信和双 Worker 领取。
- [CHECK_UI](scripts/check_dashboard.py) 与任务开关一起开启，验证引用跳转、刷新、问答转修复、审批及下载摘要。
- [CHECK_AGENT](scripts/check_agent.py) 执行三个受控练习、正常对照和独立复测。

</details>

<details>
<summary><strong>复算检索指标与查看付费试跑条件</strong></summary>

以下命令使用一次性数据库并重写 [ranking.json](docs/evidence/phase4/ranking.json)。如需保留原始报告，先备份。计时与查询计划会随机器和缓存变化。

```powershell
$env:FORGEAGENT_EVAL_INDEX = "1"
try { uv run --frozen python scripts/check_database.py }
finally { Remove-Item Env:FORGEAGENT_EVAL_INDEX }
```

真实模型调用默认关闭。付费复核需要独立授权、允许发送的内容、调用次数、费用上限和预算数据库。仅设置密钥不会启动真实调用。详见[网关与预算说明](docs/model-gateway.md)。

</details>

| 现象 | 优先检查 |
| --- | --- |
| 无法注册或登录 | 注册开关是否为 `1`，浏览器是否使用 `http://localhost:8000`，是否允许 localhost 的 Secure Cookie |
| API 正常但任务一直排队 | 在同一环境运行 `docker compose -p forgeagent-demo --profile test ps`，检查 RabbitMQ、Relay 和对应 Worker。等待审批的任务需要 Owner 操作 |
| `RUNNER_UNAVAILABLE` 或 `IMAGE_INVALID` | 检查 Docker、挂载权限和 `.tools/fixture.id`。镜像被清理后重新执行构建脚本 |
| 端口冲突 | 先停止另一套栈，或在启动前统一调整 `FORGEAGENT_TEST_PORT`、`FORGEAGENT_REDIS_PORT`、`FORGEAGENT_AMQP_PORT` |

## 延伸阅读

| 想了解的部分 | 文档 |
| --- | --- |
| 架构与数据 | [系统架构](docs/architecture.md) · [数据库与迁移](docs/database-design.md) · [部署与回退](docs/deployment.md) |
| 检索和 Agent | [索引与问答](docs/rag-design.md) · [修复流程](docs/agent-design.md) · [模型网关](docs/model-gateway.md) |
| 可靠性与安全 | [任务状态机](docs/task-state-machine.md) · [沙箱边界](docs/sandbox-security.md) · [API 契约](docs/api-design.md) |
| 验收与开发 | [验收记录](docs/progress.md) · [评测台账](docs/evaluation-plan.md) · [开发规范](AGENTS.md) · [开发计划](docs/forgeagent-v2.1-plan.md) |
