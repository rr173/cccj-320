# 分馆馆藏调拨（transfer）馆员接口说明

本说明描述在现有会话/预约/借还/盘点后端上新增的**分馆之间馆藏调拨**能力。
调拨以**封装箱（box）**为单位，行程可直达或经**一个中转馆**接力；目的馆
开箱后可逐册接收或拒收，拒收册经退货段退回起运馆重新入库。所有接口都是
馆员后台接口（`/api/admin/...`），与借还、预约、盘点并行运行。

## 1. 状态与责任模型

### 1.1 箱子状态机（`transfer_box.status`）

| 状态 | 含义 | 当前保管方 |
|---|---|---|
| `registered` | 已按册码登记装箱与行程，**未发交**，册仍在起运馆架上 | 起运馆 |
| `in_transit` | 某一段交接已生成，可能在途（回执未签收）或已由中转馆签收 | 见下「保管责任」 |
| `at_destination` | 目的馆已签收最后一段前进回执，等待开箱确认 | 目的馆 |
| `returning` | 存在拒收册，退货段已生成，拒收册在退回途中 | 回执签收前为目的馆，签收后为起运馆 |
| `at_origin` | 起运馆已签收退货回执，等待核对重新入库 | 起运馆 |
| `closed` | 终态：每册都有最终结果（接收或退回） | — |

### 1.2 保管责任（由交接回执推导）

每次发交生成一条**当段交接回执**（`transfer_receipt`，初始 `open`）。
- 回执 `open`：保管责任仍在**发交馆**（`from_branch`）；
- 指定接收馆（`to_branch`）凭**该段回执**签收整箱后，回执变 `signed`，
  保管责任才转移到接收馆。中转馆只交接封箱，不拆箱入库。
- 接口返回的 `custodian_branch` 即当前保管方，`next_action` 即下一步
  应由哪个馆（`actor_branch`）办理什么动作。

### 1.3 册的库存状态

- 登记装箱**不改变**册状态、不占库存；
- **首次发交成功**起，箱内各册 `copy.status` 置 `in_transfer`，并写
  `stock_event(left, transfer)`；从此时到目的馆接收或起运馆退货入库前，
  这些册**不属于任何分馆的可借库存**；
- 目的馆接收：`available` 且 `branch_id` 改为目的馆，写
  `stock_event(entered, transfer)`；
- 拒收册保持 `in_transfer`，由目的馆保管，直到起运馆退货入库才恢复
  `available` 并写 `stock_event(entered, transfer)`。
- 盘点的 `stock_event` 事件流因此能区分「本次在库期间」与「调拨前在库
  期间」，即使拒收册很快退回原馆，原盘点单也会判为 `circulated`。

## 2. 接口一览

| 方法/路径 | 作用 |
|---|---|
| `POST /api/admin/transfers` | 按册码登记装箱与行程（不占库存） |
| `GET  /api/admin/transfers/{box_code}` | **凭箱号**查保管方、下一步、各册最终结果 |
| `GET  /api/admin/transfers` | 列出调拨箱（可按 `status`、`branch_id` 过滤） |
| `POST /api/admin/transfers/{box_code}/dispatch` | 发交下一段（前进段或退货段），生成回执 |
| `POST /api/admin/transfers/receipts/{receipt_id}/sign` | 接收馆凭当段回执签收整箱 |
| `GET  /api/admin/transfers/receipts/{receipt_id}` | 重读交接回执 |
| `POST /api/admin/transfers/{box_code}/unboxing` | 目的馆一次确认开箱逐册结果 |
| `POST /api/admin/transfers/{box_code}/return-confirm` | 起运馆核对拒收册并重新入库 |

## 3. 各接口请求与规则

### 3.1 登记装箱 `POST /api/admin/transfers`

```json
{
  "box_code": "BOX-001",
  "origin_branch": "east",
  "destination_branch": "west",
  "transit_branch": "mid",
  "item_codes": ["E-1", "E-2"]
}
```

- `transit_branch` 可省略（直达）；给出时必须与起运、目的两馆都不同，
  全程至多一个中转馆。起运馆与目的馆必须不同。
- 册码清单不能为空、不能重复；每册必须存在、当前属于起运馆。
- 登记本身**不占库存、不改册状态**。同一册允许同时出现在多张已登记
  （未发交）的装箱单上；究竟哪箱真正带走，由首次发交的全箱校验决定。
- 箱号重复返回 `409 TRANSFER_BOX_EXISTS`。

### 3.2 发交 `POST /api/admin/transfers/{box_code}/dispatch`

```json
{ "from_branch": "east", "to_branch": "mid" }
```

- **首次发交（registered → in_transit）是全箱、全有或全无校验**：
  1. 箱内每册仍 `available` 且在起运馆；
  2. 发交后，起运馆每个受影响书目剩余的可借册数仍 ≥ 该馆**有效已确认
     预约**数（先做惰性过期，过期占位不计）。
  任一不满足整箱拒绝（`COPY_NOT_AVAILABLE` / `HOLDS_NOT_COVERED` /
  `COPY_ALREADY_IN_TRANSFER`），**不会只移动其余册**。原有预约的分馆与
  期限不变。
- 后续段：只有当前保管馆能发交，且 `to_branch` 必须等于行程的下一段；
  错段 `TRANSFER_WRONG_SEGMENT`、错馆 `WRONG_BRANCH`。
- 当前段回执未签收不能再发交（`RECEIPT_NOT_SIGNED`）。
- 开箱后若有拒收册，对同一接口发交 `from=目的馆, to=起运馆` 即生成
  **退货段**回执（`kind=return`）。
- 成功返回新的箱视图，内含新生成的 `open` 回执。

### 3.3 签收 `POST /api/admin/transfers/receipts/{receipt_id}/sign`

```json
{ "signing_branch": "mid" }
```

- 只有回执指定的 `to_branch` 能签收（否则 `WRONG_BRANCH`），且是对
  **整箱**签收；签收后保管责任转移。
- 中转馆签收后箱子保持封箱（`in_transit`），只能继续转发；目的馆
  签收后进入 `at_destination`。
- **幂等**：对已 `signed` 的回执由原接收馆重复签收，返回原回执与原
  `signed_at`，不再次移动实物。

### 3.4 开箱确认 `POST /api/admin/transfers/{box_code}/unboxing`

```json
{
  "branch_id": "west",
  "decisions": [
    {"item_code": "E-1", "decision": "accepted"},
    {"item_code": "E-2", "decision": "rejected"}
  ]
}
```

- 仅目的馆（`at_destination`）可办；清单必须与装箱清单**完全一致**
  （不多、不少、无别箱册码），每册恰好一行，取值 `accepted`/`rejected`，
  否则 `ITEM_LIST_MISMATCH` / `DUPLICATE_ITEM_IN_BOX`。
- 一次确认整箱结果：接收册进目的馆可借库存并参与预约重分配；拒收册仍
  由目的馆保管、仍不计入任何可借库存，须走退货段。
- 全部接收则箱子 `closed`；有拒收则 `returning`。
- **只此一次**：重复开箱一律 `409 UNBOXING_ALREADY_CONFIRMED`，原结果
  不可更改。

### 3.5 退货入库 `POST /api/admin/transfers/{box_code}/return-confirm`

```json
{ "branch_id": "east", "item_codes": ["E-2"] }
```

- 仅起运馆可办，且退货回执必须已签收（否则 `RECEIPT_NOT_SIGNED`）。
- 清单必须恰好等于本箱全部待处理拒收册（`ITEM_LIST_MISMATCH`）。
- 确认后各拒收册在起运馆恢复 `available`、写 `entered/transfer` 事件并
  参与预约重分配，箱子置 `closed`，每册 `final_outcome=returned`。
- 重复确认返回 `409 RETURN_ALREADY_CONFIRMED`。

### 3.6 凭箱号查询 `GET /api/admin/transfers/{box_code}`

返回关键字段：

```json
{
  "box_code": "BOX-001",
  "origin_branch": "east",
  "destination_branch": "west",
  "transit_branch": "mid",
  "status": "in_transit",
  "custodian_branch": "mid",
  "next_action": {"action": "dispatch", "actor_branch": "mid",
                  "to_branch": "west"},
  "items": [
    {"item_code": "E-1", "title_id": "t1", "open_decision": null,
     "final_outcome": null}
  ],
  "accepted": [], "rejected": [], "returned": [],
  "receipts": [ {"receipt_id": "...", "segment_seq": 1, "kind": "forward",
                 "from_branch": "east", "to_branch": "mid",
                 "status": "signed", "signed_at": "..."} ],
  "unboxing": { "...": "开箱后才出现" }
}
```

终态时：`accepted` 列出已入目的馆的册，`returned` 列出已退回起运馆的册，
每册的 `final_outcome` 为 `accepted` 或 `returned`。

## 4. 与既有业务的并行规则

- **预约**：首次发交只校验不击穿起运馆有效已确认预约，确认预约的分馆与
  期限保持不变；真正出库/入库时按原规则对等待队列做惰性过期与重分配。
- **借还**：`in_transfer` 的册不能借出、柜机取书或登记归还
  （`COPY_IN_TRANSFER`）；同一册的调拨与借出只有一个成功。
- **盘点**：调拨进出都写 `stock_event`，开盘后的在册是否曾离开可借库存
  据此判定；快速退回的拒收册仍记为 `circulated`。
- **并发**：每个写操作都是单个 `BEGIN IMMEDIATE` 事务，SQLite 写锁串行化
  「检查 + 变更」，因此同一册不可能同时处于两单已发交未入库的调拨，也
  不可能出现箱内只移动部分册。
- **迟到/重复请求**：回执签收、开箱结果、退货入库都不可变；重复请求要么
  读回原结果，要么被明确拒绝，绝不会再次移动实物或改写原结果。

## 5. 主要错误码

| 错误码 | 含义 |
|---|---|
| `TRANSFER_BOX_NOT_FOUND` / `TRANSFER_RECEIPT_NOT_FOUND` | 箱号/回执不存在 |
| `TRANSFER_BOX_EXISTS` | 箱号已登记 |
| `COPY_NOT_FOUND` / `WRONG_BRANCH` / `WRONG_TITLE` | 册不存在或分馆不符 |
| `SAME_BRANCH` / `EMPTY_BOX` / `DUPLICATE_ITEM_IN_BOX` | 登记/清单参数非法 |
| `COPY_NOT_AVAILABLE` / `COPY_IN_TRANSFER` / `COPY_ALREADY_IN_TRANSFER` | 册不可发交或已在调拨中 |
| `HOLDS_NOT_COVERED` | 发交会击穿起运馆有效已确认预约 |
| `RECEIPT_NOT_SIGNED` / `TRANSFER_WRONG_SEGMENT` / `TRANSFER_NOT_DISPATCHABLE` | 段次/回执状态不符 |
| `ITEM_LIST_MISMATCH` | 开箱或退货清单与装箱/拒收清单不符 |
| `UNBOXING_ALREADY_CONFIRMED` / `RETURN_ALREADY_CONFIRMED` / `BOX_NOT_AT_DESTINATION` | 状态机不允许或结果已定 |
| `INVALID_BOX_STATUS` / `INVALID_UNBOXING_DECISION` | 查询/决策取值非法 |
