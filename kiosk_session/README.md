# 公共图书馆自助终端会话控制后端

Python + FastAPI + SQLite 的会话控制后端。**只做会话编排，不直接控制硬件**；
大屏、小屏、盲文键盘都是通过同一套 HTTP 接口接入的「介质（medium）」。
在此之上提供**图书预约取书**：多分馆占位提议 + 到馆扫码，在一次结束动作里
同时结束会话、核销预约并借出副本。

## 需求对应的设计要点

### 1. 有向步骤图，边由已确认的选择值决定

工作人员通过 `POST /api/admin/flows` 登记流程（见 `examples/library_flow.json`）。
每个步骤声明可选 `choices`，每条边用 `on_value` 引用某个步骤上的一个选择值；
校验规则（`app/flow.py`）：

- 边的 `on_value` 必须是源步骤已声明的选择值，且同一源步骤上不能重复；
- 每个选择值都必须能沿一条边走出去，否则登记失败；
- 所有步骤必须从起点可达；终止步骤（`terminal: true`）不能有出边，且至少存在一个；
- 终止步骤不允许带选项，只能执行结束动作。

### 2. 两种可见性，同一套投影过滤

每个步骤要么是 `parallel`（所有介质可同时呈现），要么是 `private`（只可在
持有私人凭证的介质上呈现）。提示、选项、答值、进度详情、交接/超时回执全部走
同一个投影函数（`engine._public_state` / `engine._full_state`）：

- 非焦点介质或缺少会话凭证时：私密步骤只返回
  `{"kind": "private_step", "requires_private_capable_medium": true}`，
  不带步骤 id、标题、提示、选项或任何答值；进度里的私密条目同样脱敏；
- 只有「当前焦点介质 + 正确会话凭证」才拿得到完整内容和答值；
- 公共屏走入私密步骤的确认会在写入前被拒绝（`MEDIUM_NOT_CAPABLE`），
  必须先把会话交接给盲文类介质。

### 3. 带凭证确认的介质交接（唯一写入焦点）

- 当前焦点调用 `POST /api/sessions/{id}/handoffs` 生成交接请求。请求体
  **只含会话 id、当前出现次（occ）、短时效确认码和介质 id，不含任何步骤/答值**；
- 目标介质的用户用**同一会话凭证 + 确认码**调 `POST /api/handoffs/confirm`；
- 确认前旧端焦点完全不受影响，仍可回答/撤回；
- 交接记录带 `occ`：若会话已推进到新出现次，旧交接确认返回 `OCC_MOVED`
  并被标记 `superseded`，不能夺走焦点；
- 确认码错误返回 403；超过 TTL（默认 300 秒，`KIOSK_HANDOFF_TTL` 可调）
  惰性过期，返回 `HANDOFF_EXPIRED`，旧端输入令牌仍有效；
- 目标介质无法呈现当前私密步骤时返回 `TARGET_NOT_CAPABLE`，**焦点不移动**，
  待确认交接保持有效，用户可改选另一个可用介质；
- 确认成功后焦点唯一转移，并轮换输入令牌；旧介质即使拿到新令牌也过不了焦点校验。

### 4. 撤回历史答案：剪下游、保共享、再到达必须重答

`POST /api/sessions/{id}/revocations`（body 给目标 `occ`）：

- 目标答案与其出现次标记为 `withdrawn/revoked`，之后所有出现次及提交结果
  一并撤回；撤回点之前、两个分支共享的确认**不抹除**；
- 目标步骤以**全新出现次号**重新进入（occ 单调递增，永不复用），
  因此即使图走回同一个步骤，也必须在新出现次重新获取答复；
- 结束动作未执行前，撤回与接续可反复发生；已撤回的答案不能再撤回（409）；
- 撤回私密步骤的答案要求当前焦点具备私密呈现能力，否则拒绝。

### 5. 结束动作与结束后的可见性

- 结束只能由当前焦点、针对当前出现次、在终止步骤上触发；
- 结束后公共端只读得到可公开结束标记 `public_end_marker`；
- 私密回执 `private_end_receipt` 只在凭会话凭证重连时返回，
  未携带凭证的请求永远看不到；
- 结束时轮换输入令牌，任何晚到的写请求都会失败。

### 6. 并发、晚到请求与令牌模型

两类持票凭证（数据库只存 SHA-256 哈希）：

| 令牌 | 作用域 | 轮换时机 |
|---|---|---|
| `X-Session-Token`（会话凭证） | 整次会话，证明本人身份 | 不轮换，只在创建响应里明文出现一次 |
| `X-Input-Token`（输入令牌） | 当前焦点 + 当前出现次 | 每次回答、撤回、交接确认、结束后轮换 |

所有写接口都在单个 `BEGIN IMMEDIATE` 事务内完成「检查 + 变更」，
SQLite WAL 的写锁把并发请求串行化：竞争失败的一方拿到 409，
不会出现部分写入。旧端的旧输入令牌因此无法改写新出现次
（`STALE_INPUT_TOKEN` / `OCC_MISMATCH` / `NOT_FOCUS`）。
`tests/test_stress.py` 用 10~12 线程的高强度竞争验证了这一点，
并在事后校验数据库不变量（出现次连续、当前出现次恒为 pending、
每个已答出现次恰好一条有效答案等）。

### 7. 图书预约取书（多分馆占位 + 到馆扫码核销）

读者不必先猜哪家分馆有书：提交书目和**按偏好排列的可取分馆**，服务端在库存
之间做占位提议；到馆后在柜机扫一册书，即可在一次结束动作里同时结束会话、
核销预约并借出副本。

#### 7.1 库存、副本与占位额度

- 馆员用 `POST /api/admin/copies` 登记带**唯一册码**（`item_code`）的实体副本，
  副本记录所属 `branch_id`；册码在目录生命周期内唯一（重复登记返回 409）。
- 某一分馆的「可提议额度」= 该分馆 `available` 副本数 − 该分馆的**有效占位**数。
  有效占位指已确认且未过期的预约；已借出的副本（`on_loan`）不在额度内。
- 浪费的额度会因**惰性过期**在下次读写该书目时自动释放：到期即不可取，不依赖
  馆员清理；释放后立即参与重新分配。
- 占位提议**不承诺具体册码**：确认时只锁定该分馆的一个额度（内部记录一册
  用于审计），取书时允许扫描该分馆**任一**同书目在库副本。

#### 7.2 分配规则（`engine._match_reservations`）

对每个书目，把「等待中」的读者与分馆的可用副本做二分图匹配，按以下优先级：

1. **覆盖尽可能多的读者**（最大基数匹配）；
2. 能覆盖同样多人时，**按服务端收件先后**（`queue_seq`，创建时分配、永不重排）
   优先覆盖队首第一个有区别的请求——增广路径只会挤占更晚的读者；
3. 确定覆盖集合后，再按同一顺序**尽量满足每位读者的分馆偏好**：在保持最大
   覆盖的前提下，让最早读者的偏好优先，各自落到其偏好序列中尽可能靠前的分馆。

例：甲早到、接受东馆和西馆，乙晚到、只接受东馆，两馆各一册 → 甲得西馆、乙得
东馆（覆盖 2 人优先于满足甲的第一偏好）。`tests/test_reservations.py`
覆盖了该示例、队列公平与偏好优先等场景。

未确认的提议可随库存和队列变化改派；每次改派都会写入新的提议行、作废旧提议
（见 7.3）。

#### 7.3 确认必须对应当前提议

`POST /api/reservations/{id}/confirm`（`X-Reservation-Token`，可选 body 字段
`proposal_id` 钉住所看到的那一条提议）：

- 分馆不变且提议未被中断时有效；
- **取消提议或改派后旧提议即失效**，即使库存变化后又改回原分馆也不行——每次
  改派都会生成新的 `proposal_id`；
- 确认成功后保留该分馆一册额度至取书、取消或取书期限届满，期间不再参与改派。

取书期限自确认时刻起算，由服务端配置 `KIOSK_PICKUP_TTL`（秒，默认 86400），
落库到 `proposal.expires_at`；查询与处理请求时都会先做惰性过期，因此腾出的额度
不依赖任何后台清理。

#### 7.4 结束时预约取书

馆员可用 `POST /api/admin/media/{medium_id}/branch` 登记柜机所属分馆。公开柜机
不必绑定；一旦带上 `pickup` 结束，其 `branch_id` 才参与校验。

`POST /api/sessions/{id}/end` 的 body 可带 `pickup`：

```json
{ "occ": 7, "pickup": {
    "reservation_id": "...", "reservation_token": "...", "item_code": "E-0001" } }
```

只有当**柜机分馆、预约状态、副本**三者吻合时才同时结束会话、核销预约并借出：
柜机已绑定且与副本所在分馆一致、预约处于有效确认且未过期、副本属同一书目且在库、
册码存在。任一项不符都以 4xx 拒绝，**取书失败不结束会话**，可在同一会话改扫正确
副本或正确柜机重试。校验使用**实际发起结束请求的柜机**（而非会话焦点历史），
因此会话交接后会按实际结束端的归属校验。

成功时在同一事务内：副本 `available→on_loan`、写入借阅记录、预约 `fulfilled`，
并在会话的私密收据中加入 `loan_receipt`。借阅回执遵守现有私密可见性——只在
凭会话凭证重连时返回，未带凭证的请求（含公共屏）看不到；**未带 `pickup` 的普通
结束保持原有行为与响应形状**。

#### 7.5 归还与后台账台

- `POST /api/admin/returns`：登记归还，必须给出**实际归还分馆**；副本随之前往该
  分馆并重新可借，归还记录保留 `return_branch`。
- `POST /api/admin/loans`：馆员后台账台借出，遵守同样的占位与唯一借出约束。

#### 7.6 并发保证

确认、取消、到期重分配、扫码核销与归还全部在单个 `BEGIN IMMEDIATE` 事务内完成
「检查 + 变更」，因此不会出现超额占位、重复借出、或「只结束会话却没有借阅记录」。
`tests/test_reservation_stress.py` 用多线程反复建单/确认/取消/取书/归还，并在事后
校验不变量：每分馆有效占位 ≤ 副本数、每预约至多一条有效提议、每册至多一条未归还
借阅、每条 `claimed` 提议恰有一条借阅记录。

### 8. 分馆盘点（照常借还下的在库清点）

馆员按分馆开盘，在借还业务不中断的情况下扫描馆内实物；扫描的是**架上的册**，
不是借还请求。整套流程：开盘 → 扫册码 → 结盘看差异 → 确认处置 →（日后）登记找回。

#### 8.1 冻结的盘点对象与在库事件流

- `POST /api/admin/inventories`（body 给 `branch_id`）开盘。对象集在开盘事务内
  一次性冻结：**开盘那一刻该分馆 `available` 且在馆的册**；开盘后才入库（归还/
  找回）的册不会补进本单，扫到会以 `NOT_INVENTORY_OBJECT` 拒绝。
- 同一分馆同时只允许一张 `open` 盘点单（重复开盘返回 `INVENTORY_ALREADY_OPEN`）；
  不同分馆互不影响，可并行各开各的。
- 表 `stock_event` 追加记录每册进出「该馆可借库存」的全部事件
  （`entered/left`，原因含 `return/checkout/marked_missing/recovered`），
  自增 `event_id` 与时间无关，因此同一毫秒内的连续事务也能正确判定先后。
  盘点单保存开盘时的事件高水位 `base_event_id`。

#### 8.2 扫描规则

`POST /api/admin/inventories/{id}/scans`（body 给 `item_code`）：

- 只有「本单对象 **且** 开盘后从未离开过该馆可借库存」的册才记为有效扫描；
  开盘后被借出过（或被另一轮盘点标缺）的册即使后来还回原馆，也返回
  `COPY_CIRCULATED`，不能再成为有效扫描；
- 重复扫描不重复计数：首次返回 201，重复返回 200 且 `scan.duplicate=true`；
- 册码不存在返回 `COPY_NOT_FOUND`；已结盘的单不再接收扫描
  （`INVENTORY_NOT_OPEN`）。

#### 8.3 结盘：固定的每册结果

`POST /api/admin/inventories/{id}/close` 对每个冻结对象计算一次结果并落库
（`inventory_line.result`），之后不再随借还改写：

| 结果 | 判定 |
|---|---|
| `circulated` 已流转 | 开盘后至少离开过一次该馆可借库存——无论是否扫到、是否后来回到原馆 |
| `seen` 已见 | 从未离开且扫到 |
| `shortage` 短缺 | 从未离开且没扫到 |

结盘后扫描一律拒绝；重复结盘直接返回**首次**生成的报告（同一 `closed_at`），
不重新计算。`GET /api/admin/inventories/{id}` 可随时读取整单及计数。

#### 8.4 复核处置（确认整张报告）

`POST /api/admin/inventories/{id}/dispose` 由馆员确认整张结盘报告。每个短缺册在
同一事务内独立判定：

- 仍处于开盘以来**同一次连续在库期间**（开盘基线后没有任何库存事件）的短缺册
  转为缺册：副本置 `missing`、写入 `marked_missing` 处置记录、追加 `left` 事件，
  并立即从可借库存剔除；
- 期间借还过、被其他盘点先标缺、已借出或已转馆的册**跳过并在处置回执
  `skipped` 中逐条说明原因**，不影响同单其他册；
- 处置可晚于下一张单的开盘或结盘再做；重复确认返回首次回执，不再次处置
  （同册至多一条 `marked_missing`）。

#### 8.5 缺册与找回

- 缺册立即不算可借库存：柜机取书与馆员后台出借都拒绝（`COPY_MISSING`），
  归还接口也不能让它复活（只能走找回）。
- 已有**已确认**的预约保留原分馆与取书期限，即使实物暂时少于承诺；缺册不能
  支撑新提议——标缺/找回后按现有分配规则（`_sync_title`）重跑等待队列，
  已确认的占位不受影响，剩余可借实物仍可兑现该馆相符的有效预约。
- `POST /api/admin/recoveries` 找回：必须在**原馆**扫描实物，并引用使这册转为
  缺册的那一条处置记录（`copy.current_disposition_id`）。旧处置记录不能解除
  另一轮缺册（`DISPOSITION_SUPERSEDED`）；找回后副本恢复 `available`、追加
  `entered/recovered` 事件并重新参与分配。
- `GET /api/admin/dispositions/{id}` 可查处置记录；`GET /api/admin/inventories`
  可按分馆列出全部盘点单。

#### 8.6 并发与数据兼容

扫描、借还、结盘、处置、找回与预约请求全部在单个 `BEGIN IMMEDIATE` 事务内完成
「检查 + 变更」，由 SQLite 写锁串行化，按服务端实际生效先后判定：不会出现库存
已变而预约仍能确认旧提议，也不会出现借出与标缺同时占用同一册。旧数据库通过
`init_db` 自动迁移（重建带 `missing` 状态的 `copy` 表、补齐库存事件），已有
副本、借阅、预约、会话数据全部保留。

### 9. 分馆馆藏调拨（封装箱、中转接力与拒收退回）

馆员把分馆之间的馆藏调拨纳入同一后端。调拨以**封装箱**为单位：起运馆按册码
登记装箱和行程，行程可以直达或经过**一个中转馆**；目的馆签收后逐册核对，
接收的册入目的馆可借库存，拒收的册由目的馆另行退回起运馆。完整馆员接口说明见
[`docs/transfer_api.md`](docs/transfer_api.md)。

#### 9.1 登记不占库存，首次发交全箱校验

- `POST /api/admin/transfers` 按箱号登记起运馆、目的馆、可选的一个中转馆和
  册码清单。登记只落装箱清单与行程，**不改册状态、不占库存**；同一册允许同时
  出现在多张未发交的装箱单上。
- `POST /api/admin/transfers/{box_code}/dispatch` 首次发交时做**全有或全无**
  校验：箱内每册仍在起运馆 `available`，且发交后各受影响书目剩余可借册数仍能
  覆盖该馆**有效已确认预约**（先惰性过期）。任一册不满足整箱拒绝，不会只移动
  其余册；原有预约的分馆与期限不变。
- 首次发交起箱内各册置 `in_transfer` 并写 `left/transfer` 库存事件；从首次发交
  到最终验收或退货入库，途中和馆内待验的册都不属于任何分馆的可借库存。

#### 9.2 逐段交接回执，签收才转移保管责任

- 起运馆与中转馆每次发交都生成该段 `transfer_receipt`（初始 `open`），指定
  接收馆凭**当段回执**对整箱签收（`.../receipts/{id}/sign`）后才取得保管责任。
- 中转馆只交接**封箱**，不拆箱入库；直达或中转接力的最后一段由目的馆签收后
  进入 `at_destination`。回执 `open` 时保管责任仍在发交馆。
- 签收是一次性的：对已签收回执的重复请求读回原回执，不再移动实物。

#### 9.3 一次开箱确认与拒收退货

- 目的馆 `POST .../unboxing` 按箱逐册核对，每册必须登记为 `accepted` 或
  `rejected`、且清单与装箱清单完全一致，才能一次确认开箱结果。
- 接收册进目的馆可借库存（`entered/transfer`）并参与预约重分配；拒收册仍由
  目的馆保管、仍不计入可借库存，须经**退货段**发交回起运馆。
- 起运馆签收退货回执后，`POST .../return-confirm` 凭退货回执核对**全部**拒收册，
  清单相符才重新入库；箱子随之 `closed`，每册留下 `accepted`/`returned` 的
  最终去向，可凭箱号在 `GET /api/admin/transfers/{box_code}` 重读。

#### 9.4 全程校验、幂等与并行

- 别箱册码、错馆、错段或册码清单不符的请求一律拒绝（`ITEM_LIST_MISMATCH`、
  `WRONG_BRANCH`、`TRANSFER_WRONG_SEGMENT` 等），不推进调拨。
- 同一册不得同时处在两单已发交但尚未入库的调拨中（`COPY_ALREADY_IN_TRANSFER`）；
  `in_transfer` 的册不能借出、取书或归还（`COPY_IN_TRANSFER`），同一册的调拨与
  借出只有一个成功。
- 已办理的签收、开箱结果、退货入库均不可变：迟到或重复请求读回原结果或被明确
  拒绝，不再移动实物、不改原结果。
- 调拨与借还、预约、盘点并行：真正出入库时预约按原规则更新；盘点依据
  `stock_event` 仍能区分本次在库期间与调拨前的在库期间，拒收册即使很快回到
  原馆，原盘点单也判为 `circulated`。旧库经 `init_db` 自动加宽 `copy.status`
  与 `stock_event.reason` 的约束并补齐调拨表，既有数据全部保留。

## 目录结构
```
app/
  database.py   SQLite 连接、WAL 配置、表结构、旧库迁移与三种内置介质
  security.py   令牌生成/哈希、UTC 时间
  flow.py       流程模型与有向图校验、流程持久化
  errors.py     共享的 ApiError
  engine.py     会话状态机 + 预约/取书引擎（事务、可见性投影、分配算法）
  inventory.py  分馆盘点引擎（开盘/扫描/结盘/处置/找回、库存事件流）
  transfer.py   分馆调拨引擎（装箱/逐段回执/签收/开箱/拒收退回）
  schemas.py    HTTP 请求模型（extra=forbid）
  api/routes.py FastAPI 路由
  main.py       应用工厂
tests/          130+ 个测试：图校验、可见性、交接、撤回、生命周期、预约分配、
                取书核销、并发与压力、分馆盘点全流程与旧库迁移、
                分馆调拨全流程/接力/拒收退回/并发与旧库迁移
examples/       示例流程 JSON
docs/           馆员接口说明（含调拨接口 transfer_api.md）
```

## 运行

```bash
pip install -r requirements.txt
# 可选环境变量
export KIOSK_DB_PATH=/tmp/kiosk.db        # 默认 ./kiosk.db
export KIOSK_HANDOFF_TTL=300              # 交接确认有效期（秒）
export KIOSK_PICKUP_TTL=86400             # 确认后的取书期限（秒）
uvicorn app.main:app --reload
# 交互式文档：http://127.0.0.1:8000/docs
```

登记示例流程：

```bash
curl -X POST localhost:8000/api/admin/flows \
  -H 'content-type: application/json' \
  --data @examples/library_flow.json
```

完整预约→取书流程可运行示例（需先启动服务）：

```bash
python examples/reservation_pickup_demo.py
```

其最小 curl 序列：

```bash
# 馆员：分馆 / 柜机归属 / 书目 / 副本
curl -X POST localhost:8000/api/admin/branches \
  -H 'content-type: application/json' -d '{"branch_id":"east","name":"East"}'
curl -X POST localhost:8000/api/admin/media/screen_large/branch \
  -H 'content-type: application/json' -d '{"medium_id":"screen_large","branch_id":"east"}'
curl -X POST localhost:8000/api/admin/titles \
  -H 'content-type: application/json' -d '{"title_id":"dune","title":"Dune"}'
curl -X POST localhost:8000/api/admin/copies \
  -H 'content-type: application/json' \
  -d '{"item_code":"E-DUNE-1","title_id":"dune","branch_id":"east"}'

# 读者：预约（返回 reservation_token 与当前提议）
curl -X POST localhost:8000/api/reservations \
  -H 'content-type: application/json' \
  -d '{"title_id":"dune","preferred_branches":["east","west"]}'
# 确认当前提议（令牌同上，来自预约响应）
curl -X POST localhost:8000/api/reservations/$RID/confirm \
  -H "X-Reservation-Token: $RTOKEN" \
  -H 'content-type: application/json' -d "{\"reservation_token\":\"$RTOKEN\"}"

# 到柜机结束会话并取书（会话三个凭证头不变，body 增加 pickup）
curl -X POST localhost:8000/api/sessions/$SID/end \
  -H "X-Medium-Id: screen_large" -H "X-Session-Token: $STOKEN" \
  -H "X-Input-Token: $ITOKEN" -H 'content-type: application/json' \
  -d "{\"occ\":$OCC,\"pickup\":{\"reservation_id\":\"$RID\",\"reservation_token\":\"$RTOKEN\",\"item_code\":\"E-DUNE-1\"}}"

# 归还：登记实际归还分馆
curl -X POST localhost:8000/api/admin/returns \
  -H 'content-type: application/json' \
  -d '{"item_code":"E-DUNE-1","return_branch":"west"}'
```

## 主要接口

| 方法/路径 | 说明 | 所需凭证头 |
|---|---|---|
| `POST /api/admin/flows` | 登记/替换流程图 | — |
| `POST /api/admin/media` | 登记介质（声明 `private_capable`） | — |
| `GET  /api/media` | 介质清单 | — |
| `POST /api/sessions` | 开始会话，返回会话凭证与首个输入令牌 | — |
| `GET  /api/sessions/{id}` | 查状态（按介质/凭证自动投影） | `X-Medium-Id`，可选 `X-Session-Token` |
| `POST /api/sessions/{id}/input-token` | 凭证重连，换发当前出现次输入令牌 | `X-Medium-Id`、`X-Session-Token` |
| `POST /api/sessions/{id}/answers` | 确认选择并沿边推进 | 三个凭证头 |
| `POST /api/sessions/{id}/revocations` | 撤回历史答案 | 三个凭证头 |
| `POST /api/sessions/{id}/handoffs` | 发起交接 | 三个凭证头 |
| `POST /api/handoffs/confirm` | 目标端凭凭证+确认码接管 | `X-Session-Token` |
| `GET  /api/handoffs/{id}/receipt` | 交接/超时回执（不含步骤内容） | `X-Session-Token` |
| `POST /api/sessions/{id}/end` | 结束动作（可选 `pickup` 预约取书） | 三个凭证头 |
| `POST /api/admin/branches` | 登记分馆 | — |
| `POST /api/admin/media/{medium_id}/branch` | 登记柜机所属分馆 | — |
| `POST /api/admin/titles` | 登记书目 | — |
| `POST /api/admin/copies` | 登记实体副本（唯一册码 + 分馆） | — |
| `POST /api/admin/returns` | 登记归还（含实际归还分馆） | — |
| `POST /api/admin/loans` | 馆员后台账台借出 | — |
| `POST /api/admin/inventories` | 分馆盘点开盘（冻结当时在库可借册） | — |
| `GET  /api/admin/inventories` | 盘点单清单（可按 `branch_id` 过滤） | — |
| `GET  /api/admin/inventories/{id}` | 盘点单详情与结盘报告 | — |
| `POST /api/admin/inventories/{id}/scans` | 扫描架上实物册码（重复扫描幂等） | — |
| `POST /api/admin/inventories/{id}/close` | 结盘，固定每册结果（重复读取首次结果） | — |
| `POST /api/admin/inventories/{id}/dispose` | 确认整张报告，短缺转缺册（幂等） | — |
| `POST /api/admin/recoveries` | 原馆扫描找回缺册，引用对应处置记录 | — |
| `GET  /api/admin/dispositions/{id}` | 查询处置记录 | — |
| `POST /api/admin/transfers` | 登记调拨箱（装箱清单 + 直达/中转行程，不占库存） | — |
| `GET  /api/admin/transfers` | 调拨箱清单（可按 `status`/`branch_id` 过滤） | — |
| `GET  /api/admin/transfers/{box_code}` | 凭箱号查保管方、下一步与各册最终去向 | — |
| `POST /api/admin/transfers/{box_code}/dispatch` | 发交下一段（前进段/退货段），生成交接回执 | — |
| `POST /api/admin/transfers/receipts/{id}/sign` | 接收馆凭当段回执签收整箱（幂等） | — |
| `GET  /api/admin/transfers/receipts/{id}` | 重读交接回执 | — |
| `POST /api/admin/transfers/{box_code}/unboxing` | 目的馆一次确认开箱逐册接收/拒收 | — |
| `POST /api/admin/transfers/{box_code}/return-confirm` | 起运馆核对拒收册并重新入库 | — |
| `POST /api/reservations` | 提交预约（书目 + 偏好分馆序列），返回预约凭证 | — |
| `GET  /api/reservations/{id}` | 查看提议/状态/队列位置 | `X-Reservation-Token` |
| `POST /api/reservations/{id}/confirm` | 确认当前提议（可带 `proposal_id`） | `X-Reservation-Token` |
| `POST /api/reservations/{id}/cancel` | 取消预约（幂等） | `X-Reservation-Token` |

## 测试

```bash
PYTHONPATH=. pytest tests/ -q
```

覆盖：图校验 9 项、可见性投影、交接全分支（未确认/错码/过期/能力不足/
occ 漂移/并发确认）、撤回剪枝与汇合重答、结束可见性、
重复/晚到请求拒绝；预约分配（最大覆盖、队列公平、偏好优先、改派失效、
惰性过期、并发确认/取消）、取书核销（分支/过期/错册/双借、交接后按实际柜机
校验、回执私密性）、归还与后台借出；以及多线程压力测试与数据库不变量校验。

## 明确的边界与取舍

- 不做认证体系：会话凭证、预约凭证即本人证明，由起始介质/提交端当面交付；
  生产部署应置于 TLS 之后并给管理端加鉴权。
- 不做硬件控制：介质能力由登记数据 `private_capable` 表达，柜机与分馆的对应
  由登记数据 `medium_branch` 表达。
- 过期处理采用惰性过期（读/写时判定），不依赖后台定时任务；取书期限、交接
  TTL 同理。
- 令牌明文只在生成它的那个响应里出现（会话凭证、输入令牌、预约凭证）；
  数据库仅存哈希。
- 预约取书不承诺具体册码：内部记录的副本仅作审计，取书接受同分馆任一在库
  同书目副本。
- 未绑定分馆的柜机可正常提供普通会话，但不能执行预约取书。
- 令牌明文只在生成它的那个响应里出现；数据库仅存哈希，丢失后只能凭会话
  凭证在焦点介质上换发新输入令牌，旧令牌随即失效。
