# 任务状态与恢复契约

D2 设计审查，D14 前复核。当前没有任务调度器。状态决定执行权，phase 记录进度，图快照、消息确认、容器状态都不能直接修改任务结论。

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
