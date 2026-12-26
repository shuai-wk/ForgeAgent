# 阶段 8 · 演示版设计与冻结登记

## 变更边界

- 迁移 0007 新增 provider_circuits。外部调用在预留事务中串行检查同一提供方，5 次连续暂时错误后暂停 30 秒。只有一个请求能登记探测，90 秒探测租约防止进程退出后永久占用。结算时排除旧周期或非当前探测的结果。回放不影响外部通道。进程内保护仍在，跨进程保护依赖 PostgreSQL 账本。
- 最终事件的数据库时间决定过期。7 天清除补丁、报告、计划、候选和检查点，成功行保留空字符串占位与原摘要。S3 标记保留给删除检查。30 天清理旧事件、对应 Outbox 和审计，保留终态事件用于游标恢复。离线备份单独保管。历史无对象键的记录仍可在有效期内使用。停写后备份，升级和恢复步骤见[部署说明](deployment.md)。清理后的正文只能从旧备份恢复。
- 新对象按项目 UUID 分区，排他写入并回读。S3 使用条件写入和 ETag 条件删除；过期或失去引用的对象有一小时孤儿保护期，项目删除不等待该保护期。缺少远端配置且项目持有远端标记时保留待清理状态。不要把桶与其他部署共用。
- 任务详情按当前身份返回时间线、可选 trace_id、过期标志和按 replay / external 分组的费用。仅 SETTLED 计入结算，UNKNOWN 和 RESERVED 显示为未释放额度，已知 Token 与未知请求数分开。候选沿父版本展示，代码差异始终相对原始版本。早期任务没有回执时不推断测试通过。
- 精排默认关闭。开启后对融合前 12 条按完整符号命中和查询覆盖加权，重复文件扣分，保留后续排序。单进程只允许一个本地精排，繁忙或超过 150 毫秒沿用原排序。该开关不调用外部服务。实际效果未经阶段 9 对照，不宣称质量提高。

## 复现

先按 README 同步锁定环境并构建受信镜像。关闭其他工作台。仅在已审核的本机运行。三个入口会分别启动随机命名的临时栈，结束后删除其卷。代理演练需要 Edge、Docker Desktop、Playwright 和空闲的 58193、58194、15800 端口。可观测性探测使用动态回环端口。

```powershell
$env:FORGEAGENT_CHECK_RESTART = "1"
try { uv run --frozen python scripts/check_database.py }
finally { Remove-Item Env:FORGEAGENT_CHECK_RESTART }

$env:FORGEAGENT_CHECK_SHOWCASE = "1"
$env:FORGEAGENT_CHECK_OTLP = "1"
try { uv run --frozen --with playwright python scripts/check_database.py }
finally { Remove-Item Env:FORGEAGENT_CHECK_SHOWCASE, Env:FORGEAGENT_CHECK_OTLP }

$env:FORGEAGENT_CHECK_AGENT = "1"
try { uv run --frozen python scripts/check_database.py }
finally { Remove-Item Env:FORGEAGENT_CHECK_AGENT }
```

## D48 登记

[本地卷演示配置](evidence/phase8/config.json) 由下列命令生成。指纹涵盖应用源码、模板、锁文件和样本，重排和观测开关均开启。预热时验证库存清单并加载三个基础树，先运行非计分演示题。Docker 可见 12 CPU、约 7.68 GiB，双修复槽。确定性回放没有随机抽样，种子为空。浏览器专项改用临时 Moto，单独报告。

```powershell
$env:FORGEAGENT_RERANK = "1"
$env:FORGEAGENT_OBSERVE = "1"
uv run --frozen python scripts/showcase.py freeze
```

后续实验只登记，不启动。保留[评测方案](evaluation-plan.md)中的分组与失败口径，精排关闭与开启分组，同题固定版本、同样资源和超时。外部模型预算为 0 次、0 美元，离线结果不可替代真实效果。不得将隐藏测试、参考补丁或历史结果放入模型上下文。源码、索引、模型或配置变化后重新生成指纹，受影响组合不能复用旧结果。
