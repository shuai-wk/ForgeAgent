# 任务状态与恢复契约

D19 已实现 [TaskService](../src/forgeagent/tasks/service.py)、[Relay](../src/forgeagent/tasks/relay.py) 与 [Worker](../src/forgeagent/tasks/broker.py)。D35 已启用 WAITING_APPROVAL。状态决定执行权，phase 记录进度，图快照、消息确认、容器状态都不能直接修改任务结论。

```mermaid
stateDiagram-v2
    [*] --> QUEUED
    QUEUED --> RUNNING : 领取
    RUNNING --> RETRY_WAIT : 可恢复故障或失租
    RETRY_WAIT --> QUEUED : 退避结束
    RUNNING --> WAITING_APPROVAL : 提交计划和快照
    WAITING_APPROVAL --> QUEUED : 同计划批准
    WAITING_APPROVAL --> CANCELLED : 拒绝或取消
    QUEUED --> CANCELLED
    RETRY_WAIT --> CANCELLED
    RUNNING --> CANCELLING
    CANCELLING --> CANCELLED : 清理或隔离
    QUEUED --> TIMED_OUT
    RUNNING --> TIMED_OUT
    RETRY_WAIT --> TIMED_OUT
    WAITING_APPROVAL --> TIMED_OUT
    RETRY_WAIT --> FAILED : 重试已耗尽
    RUNNING --> FAILED : 不可恢复或额度耗尽
    RUNNING --> SUCCEEDED : 验收与发布提交
```

**事务**　创建时同事务提交 QUEUED、事件和 Outbox。领取先锁项目，再锁任务，校验代次、到期、权限和槽位，递增 attempt_no。状态写入同时更新事件与必要的 Outbox。每 5 秒心跳，租约 20 秒，每 5 秒扫描。写入需满足状态、尝试号、租约、行版本及截止时间，零行即停止。审批、重试均关闭当前尝试并释放槽位，重新入队才增加调度代次。终态不可覆盖，重跑创建新关联任务。

| 时钟或故障 | 处理 |
|---|---|
| 首次排队 30 分钟，首次领取后执行 10 分钟 | queue_deadline_at、execution_deadline_at 分开。退避、重排和故障恢复继续扣执行预算。过期不领取、不提交成功 |
| 审批累计 30 分钟，创建后硬上限 70 分钟 | 审批保存剩余毫秒，approval_deadline_at 按累计余额和 hard_deadline_at 取早者。通过后恢复执行截止。计划改动需重批，审批人失权不采纳。批准不算重试 |
| Worker 失联、Broker 异常 | 等数据库租约失效再关闭旧尝试。最多故障重试两次，退避 2、4 秒，超限 FAILED。Outbox 租约到期重发。已终态消息只确认 |
| 每次模型或测试至多 60 秒 | 与剩余时间取小值。缺少额度直接失败。发布暂时失败只重试发布，有效证据缺失则重新验证 |
| 取消与完成争用 | 先提交者决定。已取消优先清理，失联由回收器接管，60 秒仍未确认则隔离资源、告警并结束取消，继续追踪。失权或归档撤销授权和未决审批并触发取消 |

## 审批与跨尝试恢复

- task_id 表示业务身份。attempt_no 是执行所有权，每次重新领取递增，工作区和写入按尝试隔离。thread_id 是图身份，不从尝试号推导。checkpoint_id 定位业务接受的图快照。operation_id 标识一次逻辑副作用。
- 正常审批保存原 thread_id、图命名空间和中断位置，在新执行权下恢复同一受信中断。Worker 更换本身不改变工作流身份。新尝试的写入另有隔离的暂存命名空间，不能盲读最新快照。
- 故障恢复核验业务接受点、图版本、父快照和工作区哈希。需要回滚或损坏时从最近有效快照派生新分支，版本不兼容则停止。先暂存图状态，再以租约和行版本提交业务指针，孤立快照不可见。
- 节点可从头重放。操作先落唯一记录，输入及父补丁未变则沿用 operation_id，已完成只复用已验证结果。审批绑定计划哈希和轮次。回滚不返还消耗。D7 用锁定的 LangGraph 验证中断恢复与跨尝试隔离，再接入正式图。

## D19 实现与故障演练

[任务服务](../src/forgeagent/tasks/service.py) 在项目锁内做授权和幂等查询。新建用事务级 advisory lock 串行核对跨项目容量，按用户最近 60 秒的已创建任务计数，上限 5。每用户最多排队 10 个，系统最多 100 个。同参重放不计数，终态设置 24 小时的键有效期。入口限流独立生效。阶段 3 的回放预算为每任务 12 次、98304 Token、0 美元。仅绑定租约的零费用 replay 允许独立使用该预算，实际付费仍需项目预算和单独授权。

[分发](../src/forgeagent/tasks/relay.py) 每次通过 SKIP LOCKED 领取一行，20 秒发送租约与 ticket 防止迟到确认。事务外发布，持久消息启用 mandatory 和 publisher confirm。未确认或不可路由保留错误，按指数退避至多间隔 60 秒。已确认但 30 秒无人领取时重发新代次。其他事件使用 Redis 通知；通知缺失时 SSE 每秒检查 PostgreSQL，事件批次最多 100 条。恢复扫描独立运行。

[Celery](../src/forgeagent/tasks/broker.py) 配置 repair、index、embed、chat、cleanup 五条隔离队列。当前只启动两个独立 fa.repair 消费进程，各 solo、并发 1、预取系数 1、延迟确认、忽略结果、worker_lost 拒绝重排。每次投递独立事件循环和数据库引擎，退出时释放。全局 2 槽，每项目 1 槽，忙时延迟 2 秒并切换代次。失联由租约回收处理，格式错误的任务信封拒绝后进入 fa.dead。人工核对消息 ID、x-death、任务状态和调度代次后再决定是否需要补发，禁止盲目重放。

每个 Worker 业务写入先校验成员、状态、尝试、事件版本、租约与执行截止。成员失权、项目归档或申请删除与触发取消同事务。清理未确认超过 60 秒记录 CLEANUP_PENDING。补丁与报告目前限合成样本，校验通过后在终态事务内直接写 PostgreSQL。独立存储发布、告警和失联容器扫描待后续阶段。

[演练脚本](../scripts/check_tasks.py) 使用专用临时栈。先停 Broker，再落两个任务，首次投递失败时检查未确认行。恢复后向无绑定路由发布，再模拟确认后未写回数据库的故障窗口。重复投递同一消息并让一个专用进程在 planned 检查点提交后退出，检查重领次数、持久调用数、最终摘要与测试结果。另用非法代次核对死信，6 账户各提交 5 个短任务检查双进程积压清空。短任务用受控失败码 SHORT_CONTROL 结束，不计入修复成功率。

## D35 · 审批和账本

审批等待上限累计 30 分钟，每次暂停记下剩余执行微秒及等待起点，恢复时使用数据库时间重新计算并受总硬期限限制。批准只分配下一调度代次，不增加失租次数。拒绝为 CANCELLED，超时为 TIMED_OUT。失权后不能批准，已批准但未领取时发现审批者不再是 Owner 则重新等待。工具记录、预算和候选不随批准重置。尝试关闭时未完成的预留标为 UNKNOWN，继续计入余额。真实费用仍需供应商账单对账。
