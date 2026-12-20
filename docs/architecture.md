# 阶段 0 架构与边界

FastAPI 只提供进程存活检查。模型网关是异步库，调用方传请求、固定配置、输出类型及账本，模型适配器无数据库访问权。Alembic 只连接本机专用测试库。受信开发脚本分别预构建镜像和验证库存题，应用进程未连接 Docker。测试库、容器、模型各自使用独立凭据边界。

```mermaid
flowchart LR
  Service[受信调用方] --> Gateway
  Gateway --> Replay[固定 JSON]
  Gateway -->|显式授权| Provider[兼容聊天接口]
  Gateway --> Ledger[账本协议]
  Ledger --> PG[(PostgreSQL)]
  Admin[受信开发脚本] --> Docker[固定镜像]
  Docker --> Visible[可见套件]
  Docker --> Hidden[独立验收]
```

**范围**　开放式问题可分析和定位。自动修复只接受已登记的缺陷，或用户确认匹配的固定测试配置。缺少固定提交、可复现目标、预期失败类别和独立判据时，只能给建议。正常对照全部通过时应报告未复现。后续会话转任务仅复制确认需求、版本、引用及主动选择的材料，不复制私有历史或内部摘要。

**后续接入**　任务服务负责授权、状态、事件与 Outbox。Worker 只能通过服务提交有租约保护的结果。Runner 独立验证签发记录，模型只提供结构化建议。Redis 只加速，数据库决定事实。生产拓扑与交付顺序见基线 §2、§12。

[决策记录](adr/0001-phase0.md) · [数据库](database-design.md) · [状态机](task-state-machine.md) · [隔离边界](sandbox-security.md)
