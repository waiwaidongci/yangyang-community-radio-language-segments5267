# 联购结账（Joint Purchase Checkout）

一场转播的许可拆成两张时段相接的许可：单张都不能覆盖整场窗口，旧的“一条来源覆盖全窗”
校验会让各台领不到节目。联购结账把两张许可作为同一场转播的联合授权，按采购组把
全团价分摊到各台、财务按台按单扣款，并在发放前做秒粒度的连续覆盖核验——
**缺一秒授权就停发**。

实现位于 `service/domain/joint_checkout.py`，通过既有动作分派
（CLI 子命令、`POST /v1/actions/{action}`、`Application.dispatch`）暴露，
测试见 `tests/test_joint_checkout.py`，完整示例输入见 `fixtures/joint_checkout.json`。

## 业务规则

1. 每个采购组 `groups[]` 有全团价 `group_price`（整元），组内每台有自购报价
   `quote`（整元）与可选规模 `size`/`size_rank`（`small/medium/large` 或正整数，
   越小越是小台；未给规模时以更低报价代表更小台）。
2. 各台付款 `payment` 为非负整数，且组内付款之和**恰好**等于全团价。
3. 分摊按以下字典序优化（前者相同才比较后者，全部有唯一确定性兜底）：
   - 最小化组内最大超额付款 `max_i max(0, payment_i - quote_i)`，跨组取最差组；
     最优值有闭式解 `delta = max(0, ceil((group_price - Σquote) / 台数))`，
     实现用带加性代价的动态规划在全部整数解中求后续最优，并与穷举结果对拍一致。
   - 差额持平时，最小化最小规模档（小台）的合计付款；
   - 再最大化比单买便宜的台数（`payment < quote`）；
   - 最后按台号字典序取唯一方案。
4. 两张许可 `licenses[]` 为半开秒区间 `[start,end)`，事件窗 `event{start,end}`
   缺省时取许可并集边界。合并区间后逐秒核对；任何缺口进入 `coverage.gaps`，
   `coverage.complete=false`、`issuable=false`。重叠只计一次，首尾相接（`end == start`）
   视为连续。
5. 财务按每台一条扣款单入账（`joint_finance_charges`，`charge_id` 唯一），
   账单、台站行、流水与发放回执在同一个 SQLite 写事务提交。
6. 已付款且覆盖完整的台可领取全场（`scope="full-broadcast"`，授权秒数等于窗口秒数）；
   覆盖有缺口时签发动作返回 `409 authorization_gap`；台站无账单/未扣款返回
   `403 station_not_on_bill` / `station_not_paid`。

## 动作

| 动作（另有同义别名） | 用途 | 是否可凭 Idempotency-Key 重放 |
| --- | --- | --- |
| `plan-joint-checkout`（`quote-joint-checkout`、`plan-joint-purchase` 等） | 只算最优分摊与覆盖，不落账 | 否（纯计算 + 审计） |
| `joint-checkout`（`settle-joint-checkout`、`create-joint-checkout`、`pay-joint-checkout`、`checkout-joint-purchase`、`settle-joint-purchase` 等） | 分摊、开单、按单扣款、固化账单 | 是 |
| `read-joint-bill`（`read-bill`、`get-joint-bill`、`read-checkout-bill`、`bill-readback` 等） | 主键回读已固化账单（含 `?station` 行视图） | 否（始终读已提交状态） |
| `list-joint-bills` | 最近账单列表（`limit` 1–200） | 否 |
| `verify-broadcast-coverage`（`check-broadcast-authorization`、`verify-broadcast-license`、`check-license-continuity`） | 内联或按 `checkout_id` 核验秒级覆盖 | 否 |
| `issue-broadcast-program`（`claim-broadcast-program`、`deliver-broadcast-program`、`release-broadcast-program`） | 已付台领取全场，缺口即停发；同台重复签发返回同一回执 | 领域幂等 |
| `read-broadcast-entitlement`（`check-broadcast-entitlement`） | 查询某台付款与全场资格 | 否 |

HTTP 还提供便捷 REST 路由：`GET /v1/joint-checkouts`、
`GET /v1/joint-checkouts/{id}`、`GET /v1/joint-checkouts/{id}/coverage`、
`GET /v1/joint-checkouts/{id}/entitlement?station=...`、
`GET /v1/bills/{id}`、`GET /v1/joint-bills/{id}`、
`POST /v1/joint-checkouts`、`POST /v1/joint-checkouts/{id}/issue`。
通用入口仍是 `POST /v1/actions/{action}`，响应信封为
`{"result": ..., "replayed": bool}`。

## 请求示例

```json
{
  "checkout_id": "co-harbor-weekend-001",
  "event": {"event_id": "harbor-weekend", "start": 0, "end": 7200},
  "licenses": [
    {"license_id": "license-part-1", "start": 0, "end": 3600, "price": 400},
    {"license_id": "license-part-2", "start": 3600, "end": 7200, "price": 420}
  ],
  "groups": [
    {
      "group_id": "north-coast-group",
      "group_price": 640,
      "stations": [
        {"station_id": "jia-fm", "quote": 100, "size": "small"},
        {"station_id": "yi-fm", "quote": 200, "size": "medium"},
        {"station_id": "bing-fm", "quote": 300, "size": "large"}
      ]
    }
  ]
}
```

字段名同时接受常见别名与中文键（`全团价`、`自购报价`、`规模`、`许可`、`组`、`台` 等），
时间接受整数秒、数字字符串与 ISO-8601；也接受顶层单组形状（直接给 `stations` 与
`group_price`）以及 `quotes: {台号: 报价}` 映射。

命令行：

```sh
python3 -m service --db state/jc.sqlite3 plan-joint-checkout \
  --input fixtures/joint_checkout.json
python3 -m service --db state/jc.sqlite3 joint-checkout \
  --input fixtures/joint_checkout.json --request-id co-001
python3 -m service --db state/jc.sqlite3 read-joint-bill \
  --json '{"checkout_id":"co-harbor-weekend-001"}'
python3 -m service --db state/jc.sqlite3 issue-broadcast-program \
  --json '{"checkout_id":"co-harbor-weekend-001","station_id":"jia-fm"}'
```

HTTP：

```sh
curl -fsS http://127.0.0.1:8080/v1/actions/joint-checkout \
  -H 'Content-Type: application/json' -H 'Idempotency-Key: co-001' \
  --data @fixtures/joint_checkout.json
curl -fsS http://127.0.0.1:8080/v1/bills/co-harbor-weekend-001
```

## 并发、幂等与回读时延

- 每个写动作在 `Application` 的 `BEGIN IMMEDIATE` 事务内执行；同一
  `Idempotency-Key`（CLI `--request-id`）的并发/重试由 `service_receipt`
  回执表去重，16 次四线程同键调用只执行一次、只产生一组扣款。
- 业务单号 `checkout_id` 是第二道去重：不同请求键重复提交同一单号且条款一致时
  直接回读已固化账单，不新增流水；同号不同条款返回 `409 checkout_conflict`。
  四席各结各的单（不同 `checkout_id`）则全部独立入账，总额一致。
- 账单回读是主键查询 + 读取结账时固化的响应 JSON，读路径不重算优化；
  连接启用 WAL 与 `synchronous=NORMAL`。四线程 40 次回读的 p95 远低于
  150 ms（本机稳态约 5–15 ms）。

## 错误码

| 状态 | code | 触发 |
| --- | --- | --- |
| 400 | `invalid_json` / `invalid_length` / `unsupported_media_type` 等 | 传输或 JSON 格式问题 |
| 404 | `unknown_action` / `bill_unknown` / `station_not_on_bill` | 动作或账单/台站不存在 |
| 409 | `request_conflict` / `checkout_conflict` / `state_conflict` / `authorization_gap` | 同键不同载荷、同单号不同条款、约束冲突、授权缺秒停发 |
| 403 | `station_not_paid` / `station_not_on_bill` | 未付款台领取全场 |
| 422 | `invalid_action_input` | 金额非整元、缺字段、重复台站、区间倒序等业务参数非法 |
| 503 | `database_busy` | SQLite 短暂锁冲突，可重试 |
