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

## 联购结账

联购结账子系统（分组整元分摊、按单扣款、秒级授权覆盖、已付台领取全场）见
[JOINT_CHECKOUT.md](JOINT_CHECKOUT.md)。主动作包括 `plan-joint-checkout`（只算分摊）、
`joint-checkout`（结账扣款，声明可重放）、`read-joint-bill`（账单回读）、
`verify-broadcast-coverage`（两张许可的秒级覆盖）、`issue-broadcast-program`
（签发全场，缺一秒返回 409 `authorization_gap`）与
`read-broadcast-entitlement`；均注册了若干同义动作名。

另有便捷只读路由 `GET /v1/joint-checkouts`、`GET /v1/joint-checkouts/{id}`、
`GET /v1/joint-checkouts/{id}/coverage`、
`GET /v1/joint-checkouts/{id}/entitlement?station=…`、`GET /v1/bills/{id}`，
以及 `POST /v1/joint-checkouts`、`POST /v1/joint-checkouts/{id}/issue`。
