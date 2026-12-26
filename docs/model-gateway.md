# 模型网关 · D3 与 D8

## D8 单题试跑

单题命令默认运行离线回放。真实模式固定使用 [DeepSeek 聊天协议](https://api-docs.deepseek.com/api/create-chat-completion/)，请求 api.deepseek.com 的 /chat/completions。模型 deepseek-flash，关闭思考模式，JSON 输出，max_tokens 为 1024，本地窗口限制 8192。按[价格表](https://api-docs.deepseek.com/quick_start/pricing/)的高峰未命中价每百万输入 0.30、输出 1.20 USD 预留。重新试跑前须核对价格和独立授权。本轮结果见[验收记录](progress.md)。

未来获得新授权后，在受信主机设置本轮临时 FORGEAGENT_TEST_PASSWORD 并准备测试库。只向发起请求的进程提供 FORGEAGENT_MODEL_KEY。以下为命令模板，其中授权 UUID、次数和金额须替换为当次约定值。

```text
docker compose -p forgeagent-d8 --profile test up -d --wait db
uv run --frozen alembic upgrade head
uv run --frozen forgeagent repair --mode live --authorization <UUID> --max-calls <次数> --max-usd <金额>
docker compose -p forgeagent-d8 --profile test down
```

真实模式要求项目预算、任务预算和显式授权参数，最多 6 次、0.02 USD。授权 UUID 只标识本地试验预算，由受信操作者提供。相同库内重复试跑必须复用同一 UUID 和同一额度。临时测试库销毁后不再保留预算历史，不能通过重建库或换 UUID 复用授权。出错先核对报告与未结费用。密钥不写入配置、报告或补丁。

## D3 通用协议

统一入口为 [Gateway.complete](../src/forgeagent/llm/gateway.py)。应用传入受信配置、适配器、账本和可选授权。业务请求携带项目、任务、逻辑调用 ID、登记仓库、内容类别、模板版本和渲染输入。返回值由调用方指定的 Pydantic 类型严格校验，拒绝多余字段、错误类型、截断或缺少用量的响应。测试示例见 [模拟 HTTP](../tests/unit/test_gateway.py) 和 [数据库回放](../tests/integration/test_postgres.py)。

| 适配器 | D3 能力 | 计量 |
|---|---|---|
| Replay | 返回固定 JSON。不会请求外部服务 | 用 UTF-8 字节数模拟 Token，仅验证编排 |
| OpenAICompatible | 经 HTTPS POST /v1/chat/completions，单条 JSON 聊天，固定模型、温度和最大输出，无重定向 | 使用响应 usage 结算。未获可信用量则保留预留 |

窗口、超时、单价与价格版本在 Profile 配置。Capabilities 明确声明 stream、tools、rerank 为 false，embedding_dimension 为空。接入相应阶段前不将这些能力路由至聊天适配器。后续按场景版本化改写、问答、定位、计划、补丁、失败分析和摘要模板，保留摘要、变量契约及回放样本。D3 记录调用方传入的模板版本与模型配置摘要。

## 外部调用边界

1. 必须事先明确授权。在受信调用方构造启用的 Grant，逐项限定项目、仓库、供应商 HTTPS 源和允许内容类别。不能直接从用户请求反序列化授权。只在对应进程设置 FORGEAGENT_MODEL_KEY。密钥、原文和返回体不进入账本。
2. 在专用库设置项目与任务的调用、Token 和 USD 上限。两个单价均需为正，模型配置必须匹配适配器。禁止绕过网关直接调用适配器。单次连通性测试只使用合成内容，将任务上限设为 1，重试设为 0。D8 单题修复按独立授权执行。
3. 生成同时最多 2 路（单实例）。队列和退避计入总截止时间，最多 60 秒。临时网络错误、429 与选定 5xx 至多额外尝试两次，每次独立预留。显式取消、超时、认证错误、格式错误不自动重试。中断、超时和缺失用量按 [账本协议](database-design.md) 计入额度。
4. 网关输出只表示数据符合类型。审批、工具权限、补丁策略及最终验收由各自组件校验。对话正文不能当作 Runner 执行授权。

## 试跑预算

输入上界暂估为 UTF-8 字节数加固定封装余量 128，输出按配置最大值预留。金额按两类 Token 分别乘每百万单价，求和后除以一百万，向上取整到 9 位小数。若供应商返回超出预留的用量，记录实际费用并拒绝输出。字节估算和本地账本无法保证外部最终账单，正式试跑须核实对应分词、价格和供应商限额。

以单测假价为例，输入 132、输出上限 64，单价分别为 1、2 USD/百万，单次预留 0.000260 USD，最多三次物理尝试合计 0.000780 USD。实际报告 10 输入、5 输出时该次结算 0.000020 USD。以上全部为模拟算例。D8 单题先以最多 12 次物理调用估算总量，再根据实测重估实验预算。

## 阶段 5 回放

code-qa-replay-v1 使用 evidence-only-v1 模板。规则、问题、证据与历史分字段序列化。窗口 8192，输出预留 1024，固定封装 128。只准 replay 和零费用，PostgresLedger 验证生成状态与截止时间，每回答预留一次调用。物理请求和结算落 model_calls。页面消息记录 UTF-8 字节计数和请求 ID。回放先校验完整结构再向页面分片，计量及首片时间不能当成线上 Token 或供应商延迟。

## D36 · 受控真实复核

[独立脚本](../scripts/review_agent.py) 限合成库存题，要求显式授权 UUID、专用测试库和进程环境密钥。固定单次授权最多 6 次、0.02 美元。使用异步修复图和受租约保护的账本，真实路径同时核对项目与任务上限，禁用 HTTP 重试。默认的任务服务、浏览器、CI 与离线验收没有付费入口。禁止复用本次授权重新运行。金额按[官方价目](https://api-docs.deepseek.com/quick_start/pricing/)高峰未缓存价估算，详见[原始输出摘要](evidence/phase6/live.json)。

## 阶段 7 · 暂时失败与探测

外部聊天网关按供应商在同一进程内共享熔断状态。连续 5 次 TRANSIENT 或请求超时后冷却 30 秒。冷却期在预留前拒绝，届满仅一个探测进入。旧请求的迟到结果不关闭新一轮熔断。预算预留失败或主动取消不会把探测标成成功。阶段 8 增加 PostgreSQL 共享保护，使用持久账本的实例在预留事务内争用唯一探测权。探测进程异常退出后最多保留 90 秒，其他实例仍受数据库预算约束。回放不影响外部供应商。
