# ForgeAgent 开发与验收记录

## 阶段 4 · D20～D25

2026-12-21 · 基于 0b1c49f 的本地工作树。[启动和复算](../README.md) · [原理与范围](rag-design.md) · [接口](api-design.md) · [逐题结果及查询计划](evidence/phase4/ranking.json)

| 验证 | 本机结果 |
|---|---|
| 工程与迁移 | uv.lock、Ruff 和严格 mypy 通过。72 项单测、26 项集成通过。PostgreSQL 16.16、pgvector 0.8.7 执行空库 → 0003 → 0004 → base → head，Alembic check 无差异 |
| D20、D21 | [目录与分块测试](../tests/unit/test_index.py) 核对三份快照的原始行区间和非空行覆盖、装饰器、长函数、超长中文单行、Markdown 与语法降级。未登记目录、路径及敏感文件被拒绝或过滤 |
| T02 检索部分 | [项目隔离与回退测试](../tests/integration/test_index.py) 覆盖非成员、Viewer、同一用户跨项目混用版本、无权读取文件、输入越界和幂等冲突 |
| T07 | 运费样本两版包含新增、修改、删除、重命名。全量和增量构建的路径、行号、内容哈希、词法摘要及向量一致。中断和重复批次、向量超时、无效维度、首次失败重建、旧构建晚完成均有测试。语法降级在解析器层验证 |
| T30 版本部分 | 新代次发布后旧文件 ID 不能混入新代次，显式指定旧代次仍可核对原文。Edge 在 390 × 844 下经真实 RabbitMQ、独立索引与向量消费者完成导入、搜索 Parcel.units、定位源码、重建、回退和库存修复 |
| 阶段 3 回归 | Broker 停机保留提交、不可路由检测、非法代次死信、进程退出后的双用户修复与 30 个短对照通过。两轮退出至复测完成分别为 38.31 和 37.77 秒，包含重执行时间 |

首次结构检查发现 PostgreSQL 反射向量类型时会传入维度，已让类型保留该维度。增量测试暴露块到构建的联接条件缺失，以及数据库默认排序与快照路径顺序不一致。修复后明确按 build_id 联接，并使用 C 排序规则复核摘要和同分次序。

30 题离线调试集已复算，25 道有答案题 Recall@5 为 0.82667，MRR@10 为 0.70667。5 道无答案题均检出候选。当前只展示证据，后续需处理证据不足与拒答。登记中的修复保留题累计 6 道，未运行或计分。没有调用外部向量或聊天服务，未测大型仓库性能、真实语义模型、独立评测集或会话与修复覆盖层的完整 T30。

## 阶段 3 · D14～D19

2026-12-21 · 基于 3989375 的本地工作树。[复现命令](../README.md) · [事务和恢复](task-state-machine.md) · [集成测试](../tests/integration/test_tasks.py) · [消息演练](../scripts/check_tasks.py) · [浏览器演练](../scripts/check_dashboard.py)

| 验证 | 本机实测 |
|---|---|
| 工程与迁移 | uv 锁文件、Ruff、严格 mypy 通过。69 项单测、22 项集成、11 项 Runner 隔离测试通过。PostgreSQL 16.16 执行空库 → 0002 → 0003 → base → head，结构比对无差异 |
| T03、T24 | 同键并发 20 次仅一个任务和一条初始分发。同键异参 409，跨用户独立，第六个新键 429，合法重放可用。模拟键到期及事件写入失败回滚 |
| T04 | 实际停止专用 RabbitMQ，两个提交保留。恢复后验证不可路由返回、重复投递、非法代次死信。确认丢失通过发布后不写回 sent 模拟 |
| T05 | 6 账户、30 个短对照，消费者启动前完成提交。两个独立 Celery 进程共 30 次有效领取，全部为首次尝试。该对照不跑容器、不代表模型吞吐 |
| D17、D19 | 两个用户各一个项目并发修复。一个专用 Worker 在决策写入后退出。最终两项 SUCCEEDED，尝试分别为 1 和 2，合计仅 2 次离线模型调用。两项均复现、候选通过、干净复测及独立验收通过，补丁摘要一致性校验通过 |
| T09、T16 基础子集 | 无 Redis 通知下 7 条事件从第 5 条断点续读得到 6、7，终态重连为空。排队取消、执行取消、失败终态竞争、降级、归档、过期拒写、重试耗尽有数据库断言 |
| 页面 | Edge 390 × 844 创建项目和成员、提交并取消排队任务，启动两个消费者、Relay 和扫描器后再次提交，页面显示成功、补丁摘要和验收记录，归档后隐藏提交入口 |

三次离线演练从专用进程退出到两个任务均完成并检查队列的时间为 35.47、35.34、36.92 秒。包含实际重执行、复测和轮询，未单独测 T14 重领延迟。未运行真实供应商、保留题、审批、全量 T14～T16、T23、存储故障或生产部署。测试库通过修改到期时间模拟过期，真实进程退出另按实际时钟验证。清理超时目前记录待处理状态，后续补资源隔离与告警。调试问答 15 题已校验行号，独立保留题登记 4 题，尚未冻结。阶段 3 的异步底座出口通过，不据此签收完整发布等级。

## 阶段 2 · D9～D13

2026-12-20 · 基于 5bad1a0 的本地工作树。身份与项目出口通过。[启动与复测](../README.md) · [接口](api-design.md) · [身份集成测试](../tests/integration/test_identity.py) · [页面测试](../scripts/check_dashboard.py)

- 锁文件检查、Ruff 检查与格式、严格 mypy 通过。单测 69 项，集成 16 项全部通过。PostgreSQL 16.16 执行空库 → 0001 → 0002 → base → head，Alembic check 无差异。未使用真实业务存量数据。
- T01 验证 Argon2id、登录失败统一响应、过期和错误签发者/受众、同一刷新令牌并发一次成功一次拒绝，重用后整族失效。注销、来源、CSRF 与 Cookie 属性通过。CLI 用模拟 HTTP 验证分页、退出和失败清理。
- T02、T23 基础子集覆盖两项目四账户、不可见 404、已知项目越权 403、旧会话降级、移除、审计和权限版本。两名 Owner 并发自降级仅一人成功，归档后拒写。同键并发删除申请返回相同清理 ID，异参返回 409。
- T06 读取与限流子集使用真实 Redis。容量 3 的桶并发 20 次仅 3 次通过，入口超限返回 429 和 Retry-After。同键 20 次缺失合并为一次回源。合成符号切换代次与权限版本重新加载，失权拒绝。通过连接不可用端口模拟 Redis 故障，普通读取可用，依赖限流的登录额度校验返回 503。未演练运行中停服恢复、跨进程合并或事件轮询。
- 无头 Edge 390 × 844 完成注册两个账号、登出、建项目、添加成员、重载与归档，归档后不再显示添加表单。页面使用 Jinja2、原生 Fetch 和 CSS，后续流式展示再统一前端组件。
- [评测台账](evaluation-plan.md) 已有 10 个调试问答和 2 个登记中的修复保留题。未运行保留题、真实模型或阶段 1 隔离套件。本阶段没有任务、SSE、索引接入或实际删除清理，不据此签收完整 T02、T06、T23 或发布等级。

## 阶段 1 · D4～D8

2026-12-20 · 基线 V2.1 · 本轮基于 6ef5bd6 的本地工作树。**单题闭环出口通过，可以进入 D9。** 以下是开发样本的可行性结果，未签收 L1、L2 或 L3。复现命令见 [README](../README.md)，样本边界见[评测台账](evaluation-plan.md)。

| 运行 | 预期与实测 | 耗时 | 原始记录 |
|---|---|---|---|
| 回放 | 目标精确复现，固定动作生成非空补丁，候选通过，干净复测 3/3，独立验收 2/2 | 10.703 秒 | [replay.json](evidence/phase1/replay.json) |
| 正常对照 | 3 项可见测试原本全绿，正确返回 BASELINE_NOT_REPRODUCED，模型调用 0、补丁 0 | 3.515 秒 | [normal.json](evidence/phase1/normal.json) |
| DeepSeek Flash | 未读取回放、参考答案或隐藏断言，1 次请求生成编辑，候选和干净复测各 3/3，独立验收 2/2 | 11.250 秒 | [live.json](evidence/phase1/live.json) · [统一补丁](evidence/phase1/repair.patch) |

三轮均按同一[输入锁](../eval/inventory-v1.json)校验。缺陷提交为 83fff35db75b3f1b7102757d68caa92bf0c7bce5，正常对照为 463b9774e455d139e98eb5a9c2fe0e4380dbee7a。镜像与 D1 相同。真实试跑和回放得到字节相同的单文件补丁，SHA-256 为 `42573a19e6ba961422d83a294fce445dd763d1a09e7f97068660d8c87fdf0ff7`，git apply --check 通过。补丁对已取消订单直接返回当前库存，原始缺陷仓库未改动。

**真实模型计量**　仅此轮授权，最多 6 次、合计 0.02 USD。实际 1 次，模型请求 1703 ms，输入 327、输出 73 Token，预留 0.0016368 USD，按高峰未命中费率估算 0.0001857 USD，UNKNOWN 为 0。账本已结算，未核对供应商账单。已停止试跑。临时测试库随 Compose 项目清理，保留脱敏运行证据。

| 交付 | 行为与证据 |
|---|---|
| D4 | 私有管道、一次授权、固定版本、只读挂载、断网与硬超时。[Runner](../src/forgeagent/runner/service.py) |
| D5 | 单文件补丁策略、哈希重建、拒绝链接和路径越界、并行同名隔离、日志超限、主动取消和超时清理。[策略测试](../tests/unit/test_workspace.py) · [容器实测](../tests/isolation/test_boundary.py) |
| D6 | 对照、参考补丁、收集失败、跳过目标、只过可见测试均按预期处理。[隔离验证](../tests/isolation/test_runner.py) · [结构化判据](../tests/unit/test_verifier.py) |
| D7 | LangGraph 1.3.5 共用图、有限读取与编辑、原子导出。保留 5 道调试问答。审批恢复见[实验记录](agent-design.md) |
| D8 | 已冻结单题，完成上述真实试跑。日期和分页已登记，尚未实现。未运行保留集或远程 CI |

本轮 Ruff、格式、mypy、依赖锁、空库迁移和回退重放通过。67 项单测、8 项 PostgreSQL 集成、11 项隔离测试全部通过。结束后未发现本轮任务容器及临时工作区。D1～D3 的依赖锁摘要只适用于历史版本，D8 新锁随报告保存。

**复盘**　正常样本首次用已应用过的补丁做反例，在本地策略层提前被拒。换成能对正常提交干净应用的编辑后，验证了 Runner 确实拒绝进入候选阶段。审批实验发现对检查点直接更新尝试号会影响旧状态视图，已改用运行配置。此次从 D4 实施到 D8 首次真实通过约 11 分钟机器会话时间，未记录人工有效工时。无法由此换算单人开发天数，暂保留剩余 52 个计划开发日，D19 再复核。下一阶段做身份与项目。数据库租约、进程强杀回收、通用多文件编辑和跨进程图恢复尚未验收。

## 阶段 0 · D1～D3 历史记录

2026-12-20 · 本机 Windows PowerShell 与 Docker Desktop WSL2 · 依据 [V2.1 §12](forgeagent-v2.1-plan.md#roadmap)

**阶段 0 本地出口通过。** 可以进入 D4 独立 Runner 开发。已验证受控题、迁移与模型协议。真实模型未调用，未申报 L1、L2 或 L3。远程 CI 结果见 [GitHub Actions](https://github.com/shuai-wk/ForgeAgent/actions/workflows/ci.yml)。[复现步骤](../README.md)

## D1 · 环境与工程

| 检查 | 本轮记录 |
|---|---|
| 工具链 | Git 2.45.2.windows.1，uv 0.14.0，独立 CPython 3.12.16。宿主原有 Python 3.10.9 未替换 |
| 运行库 | FastAPI 0.168.3，Pydantic 2.14.4，HTTPX 0.28.1，SQLAlchemy 2.0.59，Alembic 1.20.1，asyncpg 0.32.0 |
| 开发库 | pytest 9.2.0，pytest-asyncio 1.5.0，Ruff 0.17.8，mypy 1.20.2。完整依赖与哈希见 [uv.lock](../uv.lock) |
| Linux | WSL2 docker-desktop，Linux 6.18.54.1-microsoft-standard-WSL2，Docker Engine 28.3.0，Compose 2.38.1-desktop.1，linux/amd64 |
| 资源 | 引擎 12 个逻辑 CPU、8,244,740,096 字节内存。D 盘盘点时可用 131,287,961,600 字节。探针根文件系统可用 1,018,883,072,000 字节，虚拟磁盘视图不能当作宿主实际可用量 |
| 路径 | D:\project\ForgeAgent 下 scripts/probe.py 只读挂到 /work/probe.py，临时仓库只挂所需文件到 /work。隐藏用例单独挂载，未挂载宿主根目录或 Docker Socket |
| 探针 | Python 3.12.16，UID 65534，只读、仅 lo 网卡，无 Docker Socket。cpu.max 为 100000 100000，memory.max 为 536870912，pids.max 为 128，/tmp 为 134217728 字节 |
| 代码检查 | uv lock --check、冻结同步、Ruff lint 与格式检查、严格 mypy 均通过，mypy 检查 13 个生产源文件。单测 25 通过，集成 7 通过 |

**环境复盘**　初次 Ruff 扫描覆盖了仓库内生成的工具和缓存，导致本地临时解释器异常。已明确排除 .tools、.venv、.uv-cache，重装后核对扫描清单并全量复跑。首次构建不能假设已有 PyPI 索引缓存，依赖准备允许按锁下载并校验哈希，镜像构建步骤和样本执行保持断网。

## D2 · 协议、迁移和库存样本

[架构与 ADR](architecture.md) · [ER 与字段](database-design.md) · [任务和审批恢复](task-state-machine.md) · [执行授权](sandbox-security.md) · [代码视图](agent-design.md) · [样本清单](../fixtures/inventory/manifest.json)

临时项目 forgeagent-p0-8be5a0f19fdf 使用 PostgreSQL 16.16，pgvector 0.8.7 可用，未建向量扩展。初始 public 表数为 0。[自动演练脚本](../scripts/check_database.py) 已执行，结果节选如下。

```text
alembic upgrade head
alembic current
0001 (head)
alembic downgrade base
alembic upgrade head
alembic check
No new upgrade operations detected.
7 passed in 1.13s
```

测试库容器和临时网络均已删除。该迁移只创建项目、任务预算和调用账本。后续引入业务任务时复核组合外键，尚无上一个发布版本可做升级演练。

[库存题验证脚本](../scripts/check_inventory.py) 输出节选。缺陷为同一订单重复取消导致重复退库。目标用例 test_duplicate_cancel 观测到 13 与期望 10 不符，另外两项均通过。脚本使用受信参考补丁，未生成代码。最终按标签查询无残留样本容器。

```text
image=sha256:11304cd167a2186b26b45f4aba4a9637cb0d736a4a47abc0a1ae93272591a92e
baseline=83fff35db75b3f1b7102757d68caa92bf0c7bce5 normal=463b9774e455d139e98eb5a9c2fe0e4380dbee7a
baseline: 3 tests, exit=1, expected failures=1
reference: 3 tests, exit=0, expected failures=0
acceptance: 2 tests, exit=0, expected failures=0
normal: 3 tests, exit=0, expected failures=0
```

本轮文件 SHA-256 如下。样本提交随脚本在临时目录中重建，和平台仓库版本分开。

| 文件 | SHA-256 |
|---|---|
| uv.lock | `e2bf3298dc6fd310e6ee7410b924fa62327a6d5bc4b5b096d352797ae7461391` |
| private/reference.patch | `b105c3b779f9556579db53eaf5f53d302ac60034df6b016db344dbecb3d86b03` |
| private/test_acceptance.py | `0e8fd1bc649adfcdecd91f43b03b6d10a6e64b7d70d01ce974a49db0404eb19b` |

## D3 · 网关

[协议和预算](model-gateway.md) · [单测](../tests/unit/test_gateway.py) · [持久账本集成测试](../tests/integration/test_postgres.py)

- 禁用、授权范围不匹配、缺密钥、未定价、窗口超限或截止已过时无 HTTP 请求。模拟服务器验证请求体、拒绝重定向、临时错误至多三次、超时及非法响应。固定回放通过同一个结构校验与结算流程。
- 并发争用项目次数、任务次数、Token 和费用时每组仅有 1 个预留成功。UNKNOWN 继续占额度，重复结算被拒绝。重新创建账本实例后不能重复预留同一物理尝试，未完成记录仍计入额度。跨项目、负金额和重复键在事务中回滚。
- 无真实供应商、仓库外发及费用授权，未向模型服务发送请求。模型效果、真实延迟和实际费用未测。D4～D6 仍需完成服务端原子授权消费、容器硬超时和独立可信验收。D7 验证 LangGraph 恢复行为，D8 的单题可行性试跑不单独构成 L2。
