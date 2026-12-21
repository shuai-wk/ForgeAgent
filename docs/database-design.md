# 数据库设计 · 0006

[0004 迁移](../migrations/versions/0004_index.py) 启用 vector 扩展。repositories 以项目和目录标识唯一，repository_versions 以仓库和提交唯一，index_builds 以版本和代次唯一。index_batches 以构建和批次号唯一，编号 0 指协调器。code_files 在一个构建内路径唯一，code_chunks 的文件和批次通过复合外键限定到同一构建。embedding 为可空 vector(256)，只允许全部向量就绪后切换活动指针。详见[索引生命周期](rag-design.md)。

旧项目首次导入后才出现仓库。回退前停止各服务，备份六张表及对应的 import、reindex 幂等记录。降级只删除索引表，保留可能被共享的 vector 扩展。若在持久环境重新升级，须恢复配套快照与幂等数据，避免旧 ID 指向不存在的构建。仅在临时库中演练。

## 0003 可靠任务

[0003 迁移](../migrations/versions/0003_tasks.py) 新增 tasks、task_attempts、task_events、outbox_events、checkpoints 和 runner_operations。tasks 的项目与任务组合外键引用 task_budgets，保留旧版独立 CLI 的无任务账本。任务行的 seq 同时充当写版本和事件序号。一个任务最多有一条 closed 为空的尝试。事件以任务和序号为主键，分发与通知通过复合外键关联事件。操作 ID 唯一，启动与检查点关联同一个任务尝试。调度和回收时序见[状态机](task-state-machine.md)。

0002 升级无须改写历史项目。回退前停提交、Relay、扫描器与消费者，先备份并导出事件、结果和检查点。降级删除六张新表，旧表仍保留预算、调用和幂等数据。重新升级前应恢复匹配备份，不能依赖旧的幂等记录重建任务。

## 0002 身份与项目

[0002 迁移](../migrations/versions/0002_identity_projects.py) 新增 users、sessions、refresh_tokens、project_members、audit_logs 与 idempotency_records。账户一对多会话，每个会话对应一个刷新族。旧令牌仅保留摘要、使用时间和后继摘要。用户和项目联合主键约束成员唯一性。项目行锁串行化角色变更和删除申请，幂等键按项目、用户、操作分组。详见 [API](api-design.md)。

已有项目默认 active，权限版本为 1。历史试跑没有账户，升级不会自动授予任何用户旧项目权限。回退至 0001 会丢失新增身份、权限、状态和审计数据，持久环境须先备份。

## 0001 模型账本

[完整 ER 设计](forgeagent-v2.1-plan.md#data) · [SQLAlchemy 元数据](../src/forgeagent/db/schema.py) · [账本迁移](../migrations/versions/0001_model_ledger.py)

```mermaid
erDiagram
  PROJECTS ||--o{ TASK_BUDGETS : allocates
  TASK_BUDGETS ||--o{ MODEL_CALLS : reserves
  PROJECTS {
    uuid id PK
    varchar name
    int max_calls
    bigint max_tokens
    numeric max_cost
  }
  TASK_BUDGETS {
    uuid task_id PK
    uuid project_id FK
    int max_calls
    bigint max_tokens
    numeric max_cost
  }
  MODEL_CALLS {
    uuid request_id PK
    uuid project_id FK
    uuid task_id FK
    uuid logical_id
    int attempt
    varchar status
    numeric reserved_cost
    numeric actual_cost
  }
```

三个表都有非空 created_at（timestamptz，数据库时钟）。除下列可空项外均为必填。UUID 由调用方生成，金额以 USD 计，numeric(20,9)，按次向上取整。调用、Token、金额上限非负，0 表示不放行有相应消耗的请求。

| 范围 | 约束与空值 |
|---|---|
| projects | id 主键，name 为 varchar(128)。后续补充状态、权限版本与并发上限 |
| task_budgets | task_id 主键，project_id 引用 projects.id。组合键唯一。任务创建与预算写入同事务，允许既有独立试跑账本 |
| model_calls | (project_id, task_id) 组合引用上述预算，拒绝跨项目写入。request_id 为本地物理请求主键，(task_id, logical_id, attempt) 唯一，attempt 取 1～3。索引 (project_id, task_id) |
| 配置 | provider、model、prompt_version、price_version 为 varchar(128)，config_hash 为 64 位小写十六进制。无正文、密钥、完整响应 |
| 计费 | reserved_input、reserved_output 为正 int。只有 SETTLED 必填实际 input_tokens、output_tokens 和 actual_cost，其他状态三者均为空。elapsed_ms 为可空 bigint，error_code 为可空 varchar(64) |

## 写入时序

1. 在 READ COMMITTED 短事务按项目、任务顺序锁定额度行。分别汇总该项目和任务内所有物理请求。已知用量取实际值，RESERVED 与 UNKNOWN 取全额预留。任何上限不足或缺少配置均拒绝。
2. 插入 RESERVED 并提交，释放锁后发起请求。重试复用逻辑 ID，独占新请求 ID 和预留。唯一键冲突终止重复提交。
3. 只允许把自己的 RESERVED 改写一次。响应即使用于业务的 JSON 不合格，只要用量可信仍正常结算。超时、中断或用量缺失记 UNKNOWN。若进程直接退出，保留 RESERVED 并冻结额度，后续回收器须先核对在途请求，确认失联再转 UNKNOWN。对账依赖供应商明细或人工决定。
4. 本阶段按调用记录聚合，后续数据量增长后再评估累计表。pgvector 镜像已固定，向量扩展与代码索引在 0004 接入。

空库、回退和再升级见 [验收记录](progress.md)。降级 base 会删除全部业务表，仅在无持久数据的测试库演练。

## 0005 · 私有问答

[迁移](../migrations/versions/0005_chat.py) 新增 conversations、messages、message_events 和 stream_leases。会话外键固定 index_builds，项目沿版本和仓库派生。消息用会话内 position 排序，复合外键禁止跨会话引用父问题和重试来源。部分唯一索引限制同会话在途数、同回答终态数。助手消息的 due 列兼作持久投递记录，消息、幂等记录、预算、排队事件在同一事务提交。每次追加锁定消息并同步更新快照和事件。连接租约在数据库内统一计数，过期可回收。升级和回退见[部署说明](deployment.md)。

## 0006 · 修复计划和审批

[迁移](../migrations/versions/0006_agent.py) 扩展 tasks.state 约束并增加 workflow JSON 列。旧任务默认空对象，保留原检查点与报告。受控样本规模小，计划、候选、审批等待时间和工具摘要随任务行在短事务内更新。仅保存有限个候选，不适合大型仓库的差异归档。执行前备份，降级前结束所有 WAITING_APPROVAL 任务并导出新字段，仍有等待任务时数据库拒绝降级。
