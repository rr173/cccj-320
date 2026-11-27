# 公共图书馆自助终端会话控制后端

Python + FastAPI + SQLite 的会话控制后端。**只做会话编排，不直接控制硬件**；
大屏、小屏、盲文键盘都是通过同一套 HTTP 接口接入的「介质（medium）」。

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

## 目录结构

```
app/
  database.py   SQLite 连接、WAL 配置、表结构与三种内置介质
  security.py   令牌生成/哈希、UTC 时间
  flow.py       流程模型与有向图校验、流程持久化
  engine.py     全部会话状态机（事务、可见性投影、交接、撤回、结束）
  schemas.py    HTTP 请求模型（extra=forbid）
  api/routes.py FastAPI 路由
  main.py       应用工厂
tests/          39 个测试：图校验、可见性、交接、撤回、生命周期、并发与压力
examples/       示例流程 JSON
```

## 运行

```bash
pip install -r requirements.txt
# 可选环境变量
export KIOSK_DB_PATH=/tmp/kiosk.db        # 默认 ./kiosk.db
export KIOSK_HANDOFF_TTL=300              # 交接确认有效期（秒）
uvicorn app.main:app --reload
# 交互式文档：http://127.0.0.1:8000/docs
```

登记示例流程：

```bash
curl -X POST localhost:8000/api/admin/flows \
  -H 'content-type: application/json' \
  --data @examples/library_flow.json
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
| `POST /api/sessions/{id}/end` | 结束动作 | 三个凭证头 |

## 测试

```bash
PYTHONPATH=. pytest tests/ -q
```

覆盖：图校验 9 项、可见性投影、交接全分支（未确认/错码/过期/能力不足/
occ 漂移/并发确认）、撤回剪枝与汇合重答、结束可见性、
重复/晚到请求拒绝，以及多线程压力测试与数据库不变量校验。

## 明确的边界与取舍

- 不做认证体系：会话凭证即本人证明，由起始介质当面交付；生产部署应置于
  TLS 之后并给管理端加鉴权。
- 不做硬件控制：介质能力由登记数据 `private_capable` 表达。
- 过期处理采用惰性过期（读/写时判定），不依赖后台定时任务。
- 令牌明文只在生成它的那个响应里出现；数据库仅存哈希，丢失后只能凭会话
  凭证在焦点介质上换发新输入令牌，旧令牌随即失效。
