# 数据库设计 · 0001

[完整 ER 设计](forgeagent-v2.1-plan.md#data) 中，任务平台、成员、仓库版本和索引尚未建表。本次先落地网关有实际读写的部分。PostgreSQL 为唯一业务库，asyncpg 驱动。定义见 [SQLAlchemy 元数据](../src/forgeagent/db/schema.py) 和 [迁移](../migrations/versions/0001_model_ledger.py)。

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
| task_budgets | task_id 主键，project_id 引用 projects.id。组合键唯一。当前由受信测试初始化，为 D14 接入 tasks 预留组合外键，迁移前清查缺失任务的历史行 |
| model_calls | (project_id, task_id) 组合引用上述预算，拒绝跨项目写入。request_id 为本地物理请求主键，(task_id, logical_id, attempt) 唯一，attempt 取 1～3。索引 (project_id, task_id) |
| 配置 | provider、model、prompt_version、price_version 为 varchar(128)，config_hash 为 64 位小写十六进制。无正文、密钥、完整响应 |
| 计费 | reserved_input、reserved_output 为正 int。只有 SETTLED 必填实际 input_tokens、output_tokens 和 actual_cost，其他状态三者均为空。elapsed_ms 为可空 bigint，error_code 为可空 varchar(64) |

## 写入时序

1. 在 READ COMMITTED 短事务按项目、任务顺序锁定额度行。分别汇总该项目和任务内所有物理请求。已知用量取实际值，RESERVED 与 UNKNOWN 取全额预留。任何上限不足或缺少配置均拒绝。
2. 插入 RESERVED 并提交，释放锁后发起请求。重试复用逻辑 ID，独占新请求 ID 和预留。唯一键冲突终止重复提交。
3. 只允许把自己的 RESERVED 改写一次。响应即使用于业务的 JSON 不合格，只要用量可信仍正常结算。超时、中断或用量缺失记 UNKNOWN。若进程直接退出，保留 RESERVED 并冻结额度，后续回收器须先核对在途请求，确认失联再转 UNKNOWN。对账依赖供应商明细或人工决定。
4. 本阶段按调用记录聚合，后续数据量增长后再评估累计表。pgvector 镜像已固定，向量扩展与索引在 D20 接入。D14 前复核任务外键、幂等记录、活动尝试部分唯一索引、事件和检查点版本约束。

空库、回退和再升级见 [验收记录](progress.md)。当前没有上一发行版。降级 base 会删除三个表及其中全部记录，仅在无持久数据的测试库演练。
