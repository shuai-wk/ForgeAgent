# 身份、项目、任务、代码检索和问答 API · D9～D36

前缀 `/v1`，JSON。示例中的 ID 为占位符。完整字段和类型见本地 `/docs`。默认仅本机演示，不向公网开放。项目写操作在事务内先锁项目再重新检查成员。修改成员、归档和删除申请均递增 permission_version，同事务写审计。

## 会话

- `POST /auth/register` 与 `POST /auth/login` 接收 `{"username":"alice","password":"<10 至 128 字符>"}`。用户名为 3～48 位英文字母、数字或下划线、点、短横线，按小写保存。仅演示配置开放注册，成功返回 201 与 `{"id":"<uid>","username":"alice"}`。未知账户、错误密码和已禁用账户的登录失败均返回 401。
- CLI 登录不带 Origin，返回 `{"user_id":"<uid>","access_token":"<jwt>","refresh_token":"<opaque>","expires_in":900,"token_type":"bearer"}`。访问使用 `Authorization: Bearer <jwt>`，刷新使用 `POST /auth/refresh` 和 `{"refresh_token":"<opaque>"}`。
- 浏览器 `POST /auth/login?browser=true` 校验 Origin，返回 `{"user_id":"<uid>","expires_in":900,"csrf":"<nonce>"}`。仅通过 Secure、HttpOnly、SameSite=Strict Cookie 下发访问和刷新凭据。刷新 Cookie 只发往刷新路径。浏览器后续写入带相同 Origin 与 X-CSRF-Token，刷新不带请求体。`GET /auth/me` 返回 user_id 和浏览器对应的 csrf。
- 访问最长 15 分钟，刷新族绝对有效期 7 天。刷新锁定会话，一次轮换后旧值重用将撤销整个会话，包括并发刷新刚签发的凭据。多标签页同时刷新可能需要重新登录。`POST /auth/logout` 返回 `{"ok":true}`，撤销当前会话。数据库逐次查验会话和用户，角色不写入 JWT。

## 项目

| 请求 | 示例与语义 |
|---|---|
| POST /projects | `{"name":"demo"}` → 201，创建者为 Owner，初始模型预算为零 |
| GET /projects?limit=20 | `{"items":[{"id":"<pid>","name":"demo","status":"active","role":"Owner"}],"has_more":false,"next_cursor":null}` |
| GET /projects/{pid} | 详情另含 permission_version 和 permissions，manage、delete、repair、import 表达角色与状态允许的动作。已接入离线任务和受控导入 |
| PATCH /projects/{pid} | Owner 发送 `{"name":"new"}` 改名或 `{"archive":true}` 归档。归档后只允许读取与申请删除 |
| GET /projects/{pid}/members | 同上分页，成员项为 `{"id":"<uid>","username":"bob","role":"Viewer"}`。追加 /{uid} 读取单项 |
| POST /projects/{pid}/members | Owner 发送 `{"username":"bob","role":"Developer"}` → 201，返回成员 id 和 role |
| PATCH 或 DELETE /projects/{pid}/members/{uid} | Owner 发送 `{"role":"Viewer"}` 或无体移除。移除后 role 为 null。最后一位 Owner 降级或移除返回 409 |
| DELETE /projects/{pid} | Owner 带 Idempotency-Key 和 `{"confirm_name":"demo"}` → 202，`{"cleanup_id":"<id>","status":"pending"}`。同用户、项目、操作、键和参数重放返回原 ID，异参冲突 409。项目进入 deleting，记录持续保留。D41 接入实际清理 |

列表按 UUID 升序，默认 20，最多 100。将 next_cursor 作为 cursor 传回，同一签名游标不可跨用户或项目使用。非成员访问项目返回 404，已知项目内权限不足返回 403。Developer 和 Viewer 均能读取成员，不能管理项目。Developer 在活动项目另有导入和修复权限。

## 失败与限流

错误示例为 `{"code":"RATE_LIMIT","message":"请求过于频繁","request_id":"<uuid>","retryable":true}`。429 带 Retry-After 秒数。入口按连接来源共享注册与登录额度 20 次/分钟，普通接口按用户 120 次/分钟，已授权项目路径另按项目 600 次/分钟。Redis Lua 使用服务端时间连续补充令牌。Redis 不可用时拒绝登录注册，普通访问仍检查 PostgreSQL，不依赖缓存授权。

成员和会话直接读库。符号元数据缓存先检查项目访问权，再按项目、版本、构建代次、权限版本和符号摘要分键。命中保留 30～39 秒，缺失保留 5 秒。进程内合并同键请求，最多 8 个并行缓存回源。无权限结果不入缓存。符号缓存由合成加载器验证。阶段 4 检索从 PostgreSQL 读取固定构建，不共享用户查询缓存。

## 离线修复任务

登录后在项目页点「提交库存修复」，或向 `POST /v1/projects/{pid}/tasks` 发送下列 JSON。鉴权和 CSRF 规则同上。另附 `Idempotency-Key: demo-001`，键允许 1～100 个字母、数字、下划线、点或短横线。

```json
{
  "revision": "83fff35db75b3f1b7102757d68caa92bf0c7bce5",
  "instruction": "修复同一订单重复取消时库存被多次退回的问题，保留首次取消行为。",
  "test_profile": "inventory-pytest-v1"
}
```

- 首次写入和同参重放均返回 202 与 `{"task_id":"<uuid>"}`。同项目同用户同键异参返回 409，未登记的参数组合返回 422。也允许清单中的 normal_revision 做未复现对照。Viewer 不能提交。归档或删除中禁止新建。
- `GET /v1/projects/{pid}/tasks?state=RUNNING&limit=20` 返回游标分页列表，省略 state 可查全部可见状态。Owner 访问全项目，Developer 仅本人。无权查看具体任务返回 404。
- `GET /v1/tasks/{id}` 返回 state、phase、attempt、seq、deadline、calls、can_cancel、error、report、patch_hash 和 patch 等。成功报告包含各步测试结论和工作区摘要，补丁是纯文本。页面以 textContent 展示。
- `POST /v1/tasks/{id}/cancel` 无请求体，返回当前状态，如 `{"state":"CANCELLING"}`。已终态请求保留原结论。运行中先阻止新操作，清理后取消。
- `GET /v1/tasks/{id}/events` 返回 text/event-stream，可带 `Last-Event-ID: 5`，只返回 seq 大于 5 的事件。超出当前序号返回 410。每批重新检查会话和权限。事件名称为 task，心跳为 SSE 注释。终态发送完关闭。断开后重新读取不触发执行。

```text
id: 6
event: task
data: {"task_id":"<uuid>","seq":6,"state":"RUNNING","phase":"verified","attempt":1,"actor":null,"request_id":"<uuid>","created_at":"2026-12-21T07:30:00+00:00","version":1}

```

## 受控仓库、索引和搜索

接口使用 /v1 前缀。登录后 GET /catalog 列出可导入的 catalog_id、revision 和 snapshot。Owner、Developer 可以在活动项目导入、重建和切换代次。成员均可读取已发布代码和检索，跨项目返回 404。只接受固定提交，不收路径、URL 或上传文件。

| 方法及路径 | 输入与返回 |
|---|---|
| POST /projects/{pid}/repositories | 带 Idempotency-Key，发送 `{"catalog_id":"shipping","revision":"e47d4625dbc327610769b1d8a8677894d1efe1aa"}`，返回 202 和 `{"task_id":"<build>","repository_id":"<rid>","version_id":"<vid>","generation":1}`。键冲突 409，未登记 422 |
| GET /projects/{pid}/repositories | 分页列仓库、当前版本和活动代次。首次发布前 current_version 为空 |
| GET /repositories/{rid}/versions | 分页列版本各代次，含 revision、state、active、latest、manifest、count、reused 和 error |
| POST /repositories/{rid}/reindex | 带 Idempotency-Key，发送 `{"revision":"<已导入提交>","full":false}`，返回与导入相同的 202 结构 |
| GET /index-builds/{task_id} | 索引任务专用详情，含每批尝试号和输出数。BUILDING 构建中，READY 可查询，SUPERSEDED 已由新构建替代，FAILED 保留原因 |
| POST /versions/{vid}/activate/{generation} | 无请求体。切换到指定已发布代次，返回 version_id 和 generation。可用于回退 |
| GET /versions/{vid}/files?generation=1 | 分页文件树，返回文件 ID、路径、摘要和解析降级标记。省略代次时使用活动指针 |
| GET /versions/{vid}/files/{fid}?generation=1&start=11&end=15 | 返回固定提交、代次、行区间、总行数和原文 text。以 1 起算，最多 200 行。跨代文件 ID 返回 404 |
| POST /projects/{pid}/search | 发送 `{"version_id":"<vid>","generation":1,"question":"Parcel.units","top_k":5}`。question 最长 512 字符，top_k 为 1～20，默认 5。无可用活动索引时返回 409 |

搜索响应包含 version_id、generation、revision、mode、elapsed_ms 和 items。命中项包含 file_id、path、symbol、first_line、last_line、first_column、text、syntax、imports、score、ranks 与 related。ranks 按命中通道返回从 1 起的名次。mode 为 hybrid 或 lexical_only。需要稳定引用时始终传回原版本、代次和文件 ID，不能通过当前指针猜测旧引用。

## 个人会话与事件 · D26～D30

以下接口统一以 `/v1` 开头。项目成员含 Viewer 均可提问，只有会话本人且仍为项目成员才能读取。跨账号、跨项目、撤权后均返回 404。归档停止写入。

| 方法和路径 | 行为 |
|---|---|
| POST /projects/{pid}/conversations | version_id 必填，generation 默认该版本当前发布代次，title 可选。返回固定构建及提交 |
| GET /projects/{pid}/conversations | 当前成员的私有会话，分页 |
| GET /conversations/{cid}/messages | 依 position 正序返回消息和 thread，支持 limit 和签名 cursor |
| POST /conversations/{cid}/messages | question 为 1～512 字符，要求 Idempotency-Key，返回 202 和 message_id |
| GET /messages/{mid} | 助手回答快照，含 seq、正文、引用、上下文选择和用量 |
| POST /messages/{mid}/cancel | 显式停止，已提交正文保留 |
| POST /messages/{mid}/retry | 仅 INCOMPLETE，要求新幂等键，新回答关联原问题和旧回答 |
| GET /messages/{mid}/draft | 限有修复权限且引用库存 cancel 的完整回答。只返回登记参数、来源和引用，确认后页面另行提交固定任务 |

每会话至多一条在途，每用户至多两条在途、每分钟 20 条新回答。相同键和参数返回原 ID，异参冲突返回 409。疑似密钥返回 422。过滤为启发式，不应输入真实秘密。

`GET /messages/{mid}/events` 以 answer 事件发送进度、引用、增量、用量、错误和 end。数据带 message_id、seq、kind、created_at、payload、version。任务与消息流均优先使用 Last-Event-ID，未提供时读取 after。越界或下一条已清理返回 410，重新读取快照。终态已读返回 204。心跳间隔约 15 秒，单次发送超时 10 秒。到期前约 30 秒发送 reauth 并关闭，页面共享刷新请求，失败回登录。每用户共享 3 个连接名额，全局 60 个。

## 异步修复 · D36

创建任务的请求新增可选 require_approval、source_message_id。来源必须是本人的完整库存回答、同项目同提交且有 cancel 引用。服务冻结消息 ID、引用和构建代次，模型输入仍仅使用登记内容。可选题目见[样本表](../eval/repair-cases.json)。以下路径以 /v1/tasks/{id} 开头。

| 请求 | 行为 |
|---|---|
| POST /approval | Owner 传 version、plan_hash、approve，必须与等待中的计划及检查点一致。重复、过期或不匹配返回 409 |
| GET /steps | 计划与受限工具元数据 |
| GET /patches、GET /patches/{number} | 候选清单与单版累计 diff，含父编号、变更规模和失败摘要 |
| GET /artifacts/patch、GET /artifacts/report | 仅成功任务可下载补丁。终态可下载报告，响应带长度、文件名和 X-Content-SHA256 |
| POST /reverify | 仅已发布的成功任务可发起。绑定原补丁哈希，新任务有独立 ID 和报告 |
| POST /rerun | 重新申请执行预算，保留父任务标识和审批选项 |

两个派生接口均需 Idempotency-Key，返回 202 和 task_id。复用原任务及目标项目授权。Viewer 无权操作。任务详情中的 workflow 展示来源、审批、计划和工具记录，不直接暴露复测内部冻结副本。

## 阶段 8 · 任务详情与健康检查

提交任务的响应保持 task_id，幂等重放不受请求追踪 ID 变化影响。任务详情新增 timeline、costs、expired 和可空的 trace_id。费用用十进制美元字符串表示，held 只含待结算与未知用量的预留。搜索返回 rerank.mode 和 elapsed_ms，超时与繁忙时保留原融合结果。GET /v1/health/ready 检查 0007 结构版本和 Redis，返回 200 或 503。代理禁止外部访问 /internal/metrics。部署和演练范围见[阶段 8 登记](phase8.md)。

## 阶段 7 · 运行指标和产物

Owner 调用 `GET /v1/projects/{pid}/metrics` 获取 states、recovery 和 unknown_calls。按当前项目聚合，不提供提示、模型原文、文件名或本地路径。成员权限不足返回 403，非成员返回 404。终态产物过期返回 410，任务详情仍可读但隐藏正文；本地卷内容不匹配返回 409，缺失或不可用返回 503。删除中的任务拒绝读取。清理完成后项目成员关系移除，原请求不能重新访问。
