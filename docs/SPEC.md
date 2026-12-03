# 公益字幕跨语校对接口与数据说明

无障碍字幕协调员查询公益短片字幕复校请求时，使用 `POST /api/find-cues`。可以在调用之前查看 `GET /healthz` 和 `GET /routes`。

## 查询契约

```json
{
  "at": 1796176800,
  "request": "replay-normal",
  "query": "找 proofread",
  "facts": {
    "source_lang": "en",
    "target_lang": "yue",
    "available": [
      "transcript",
      "timing"
    ],
    "min_seconds": 20,
    "require_credit": true
  },
  "limit": 6
}
```

`request` 是同一身份下的幂等键。`at` 使用 UTC Unix 秒，省略时取当前时间。`limit` 范围为 1 至 20。已验证身份可通过 `follows` 指向自己的上一条请求，查询词「还有呢」会沿用原问题，并读取当前词典、目录与授权。相同请求键不能用于不同的输入。批量查询发送到 `POST /api/find-cues/batch`，请求体为 `{"queries":[...]}`，最多 24 条，整批使用同一个发布版号。

| 请求字段 | JSON 类型 | 示例 |
|---|---|---|
| `source_lang` | 字符串 | `"en"` |
| `target_lang` | 字符串 | `"yue"` |
| `available` | 字符串数组 | `["transcript", "timing"]` |
| `min_seconds` | 整数 | `20` |
| `require_credit` | 布尔 | `true` |

查询也接受 ` 目标语=值`，可直接提供 `target_lang`。同一字段在两处给值时必须一致。

## 写入和发布

| 路由 | 关键字段 | 处理 |
|---|---|---|
| `POST /api/import` | `batch`, `rows` | 暂存待发布记录，返回通过数与隔离行。 |
| `POST /api/publish` | `expected`, `batch` 或 `aliases` | 对发布头做版本比较，生成新快照。 |
| `POST /api/rollback` | `expected`, `target` | 保留持续撤回标记与缩小后的授权范围。 |
| `POST /api/signals` | `event`, `target`, `kind`, `revision`, `at`, `data` | 按目标修订号写入实时事件，重试使用原事件键。 |
| `GET /api/state` | 操作员身份 | 查看版本历史和近期响应汇总。 |

发布响应的 `impact` 下用 `language_chain_backlog` 展示本版业务目录。运行状态的 `traffic.cue_revisions` 汇总近期查询中实际出具的结果和拒绝原因。

来源行具有 `key`、`revision`、`label`、`body`、`market`、`group`、`opens`、`closes`、`audience`、`tags` 和领域专用的 `fields`。词典条目包括 `term`、`target`、`locale`、`from`、`until` 与 `priority`。增量撤单只提交 `key`、`revision` 和 `withdraw: true`。时间窗口采用左闭右开。

## 检索与响应

本服务使用 `词项有序覆盖与倒排` 文本检索和 `prefix` 辅助路径。每路先确定名次，再加总 `1 / (28 + rank)`。无权限和已停用记录不进入倒排集合。授权变动以当前时间和请求时间中较晚的时间核验，特征观测仍读取请求时点。每个返回结果附业务判定理由、来源和对象修订号。`metrics.considered` 等于 `eligible + withheld`，`rendered` 受结果数量上限约束。

`status=insufficient_evidence` 表示没有可返回的业务结果。常见请求错误包括 `OBJECT_REQUIRED`、`REQUEST_ID_CONFLICT`、`EDITION_ADVANCED`。写请求和读取发布状态要求配置的操作员令牌，匿名查询只能使用读者权限，不能承接其他查询的会话上下文。

## 语链配额片单

`POST /api/find-cues` 在 M5 业务裁决之后，由 `revision_claim/quota.py` 按语言链配额编排可认领片单。语言链取记录 `fields` 中的 `(source_lang, previous_lang, target_lang)`：请求事实固定首尾两端（`source_lang`/`target_lang`），中间的 `previous_lang` 即接力语；走小语种中转的片就是接力语落在 `chain_quota.minority_relays` 或配额规则标记 `minority` 的链。

配额策略放在 `configs/catalog.json` 的 `chain_quota` 段，单次查询也可在请求消息顶层携带 `quota` 对象覆盖（覆盖字段优先；`rules` 整体替换配置规则）：

| 字段 | 含义 |
|---|---|
| `enabled` | 是否启用配额编排；`false` 时退回 M5 裁决序取前 `limit` 条的旧行为。 |
| `shortfall` | 某条链没有合格片或填不满配额时：`hold` 留空（空位计入剩余名额），`crossfill` 由全局优先级候选跨链补位。 |
| `rules` | `{source_lang?, target_lang?, relay, slots, minority?}` 配额规则；端点缺省表示对当前请求端点生效。规则中出现但无合格片的链也会出现在核算单里。 |
| `relay_quotas` | `{relay: slots}` 简写，与 `rules` 二选一（`rules` 缺省时读取）。 |
| `minority_reserve` | 未显式配额的小语种接力链自动保留的末席数（默认 1，设 0 关闭）。 |
| `match_weight` / `work_weight` / `urgency_weight` | 出单全局优先级 = 匹配证据（秩融合分归一）×权重 + 复核字幕秒数归一×权重 + 字幕密度×到期压力×权重；三者权重和须为正。 |
| `urgency_window_seconds` / `density_reference_cues_per_second` | 急片判定窗口与字幕密度（段/秒）饱和参考。 |

响应新增 `chain_quota`（与别名 `quota_sheet` 同对象）：

* `chains[]`：每条语链的 `language_chain`、`relay`、`minority_relay`、`quota`、`qualified`（M5 合格候选数）、`reserved_filled`（配额自留席填入数）、`issued`（最终入单数）、`remaining`（该链配额未自填名额，无配额为 `null`）。
* `issued` / `remaining_slots`：片单实际条数与前排剩余名额；`hold` 下另有 `held_quota_slots`（配额留空数），`crossfill` 下有 `crossfill_slots`。
* `sheet_order`：最终出单 key 序；`candidate_order`：M5 合格候选按全局优先级的序；`recall_order`：倒排+辅助路径秩融合召回的原始名次；`withheld`：各处置原因对应的退出 key（含 `CUE_REVIEW_ALREADY_CLAIMED`）。
* 每行 `rows[].quota` 给出 `language_chain`、`relay`、`minority_relay`、`sheet_score`、`priority_parts`、`urgency`（密度/到期数值）、`quota_slots` 与 `quota_origin`；行顶层 `score` 与 `sheet_score` 同源，随 `rank` 单调不增。

不变量：配额只决定候选是否入单，入单后一律按全局优先级排序，配额保留席不会插到更高分的片之前，因此不会出现低匹配片反超高度匹配急片的排序倒挂。已被在途认领（`CUE_REVIEW_ALREADY_CLAIMED`）、停用、过期或越权的片在 M5 即进入 `withheld`，不进入 `candidate_order`/`sheet_order`；片源改版发布新版号后，倒排索引（按版号指纹缓存重建）、裁决与配额出单都基于同一新版号现算，三处同步改判。非法 `quota`（如未知 `shortfall`、越界 `slots`、非对象）返回 400 与 `QUOTA_*` 错误码。
