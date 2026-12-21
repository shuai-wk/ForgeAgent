# 阶段 6 架构与边界

FastAPI 提供[账户、项目、成员 API](api-design.md)和本机工作台。Jinja2 输出页面，使用原生 Fetch 和 CSS 更新局部内容。当前未引入 HTMX 和 Tailwind。身份和权限由 PostgreSQL 决定，Redis 用于令牌桶和授权后的符号缓存。项目页异步提交三类受控修复，任务服务与 PostgreSQL 决定执行权，RabbitMQ 负责唤醒，Celery 执行离线图。模型适配器无数据库访问权。独立 CLI 回放用进程内计数，任务回放和授权试跑使用 PostgreSQL 预留与结算。Runner 子进程独占任务容器的控制路径，不继承模型和测试库凭据。进程间使用双向匿名管道，适用于一个受信本地调用方。尚未实现操作系统账号级权限分离。

```mermaid
flowchart LR
  UI[项目工作台] --> API[FastAPI / TaskService]
  API --> PG
  PG --> Relay --> RabbitMQ --> Worker[Celery Worker]
  RabbitMQ --> Index[索引协调器] --> PG
  RabbitMQ --> Embed[离线向量批次] --> PG
  API --> Search[混合检索] --> PG
  Worker --> PG
  Worker --> Service[LangGraph]
  Scan[扫描器] --> PG
  Relay --> Redis --> API
  Service --> Gateway
  Gateway --> Replay[固定 JSON]
  Gateway -->|显式授权| Provider[兼容聊天接口]
  Gateway --> Ledger[账本协议]
  Ledger --> PG[(PostgreSQL)]
  Service -->|私有管道| Runner
  Runner --> Docker[固定镜像]
  Docker --> Visible[可见套件]
  Docker --> Behavior[行为观测]
  Behavior --> Judge[Runner 外部比对]
```

**范围**　[代码索引与检索](rag-design.md) 只读固定快照。个人会话固定到已发布构建。Relay 分别向索引、向量、修复和问答队列发布标识，两个独立 fa.chat 进程执行离线生成。问答使用 PostgreSQL 事件补读，不依赖 Redis 通知。浏览器仅订阅结果，关闭页面不影响生成。自动修复只接受已登记的缺陷，或用户确认匹配的固定测试配置。缺少固定提交、可复现目标、预期失败类别和独立判据时，只能给建议。正常对照全部通过时应报告未复现。会话转任务固定本人已确认的登记需求与版本，记录来源消息、代次和引用，不复制私有历史。Worker 在每次尝试启动本地 MCP stdio 工具服务，使用独立管道向 Runner 请求测试。

**执行边界**　任务服务负责授权、状态、事件与 Outbox。Worker 只能通过服务提交有租约保护的结果。Runner 独立验证签发记录，模型只提供结构化建议。Redis 只加速，数据库决定事实。生产拓扑与交付顺序见基线 §2、§12。

[决策记录](adr/0001-phase0.md) · [数据库](database-design.md) · [状态机](task-state-machine.md) · [隔离边界](sandbox-security.md)
