# HTTP 接口

| 方法 | 路径 | 响应 |
| --- | --- | --- |
| GET | /health | 数据库就绪状态与 WAL 模式 |
| GET | /v1/actions | 可执行的业务动作名 |
| POST | /v1/actions/{action} | 执行 JSON 对象并返回 result 及 replayed |
| GET | /v1/audit?limit=25 | 最近已提交动作，limit 可取 1–100 |

POST 请求使用 application/json 和固定 Content-Length，最多 256 KiB。错误返回
`{"error":{"code":"…","message":"…"}}`。400 表示请求格式错误，404 表示路由或动作
不存在，409 表示状态冲突，422 表示业务参数非法，503 表示暂时不可用。

只有明确声明可重放的动作才使用 Idempotency-Key。业务读取始终重新读取状态或权限。
审计接口只返回动作、时间和输入摘要。

`locate-closure-notice` 的 `decision.state` 在公告有效期内为 `closure_notice_found`（带原文引文）；到访小时到达窗口结束端点后为 `notice_expired`，只返回 `window`、`reason` 与 `last_valid_at`/`last_valid_hour`，不再返回过期原文；最新公告被撤下时为 `notice_withdrawn`，返回撤下原因与区间。原文核对走 `inspect-notice-original`；已签发副本通过 `read-evidence-copy` 读回签发时冻结的原文。

清理动作 `cleanup-campus-public-notices` 以请求体中的 `cleanup_id` 为业务幂等键：同键同输入重试返回同一 `receipt` 且不新增处置行（结果中 `replayed=true`），同键不同输入返回 409 `cleanup_conflict`。回读使用 `read-notice-disposition` 或 `list-notice-dispositions`。
