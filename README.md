# DAO 配捐财务复核演练（FastAPI + SQLite）

单轮离线演练服务：录入捐赠人、项目、正整数代币捐赠额和整数配捐预算，
按确定性规则计算项目权重、按比例分款、发放领取回执，并支持财务撤捐后的
复算（重新公示）而**不阻塞其他项目在旧公示上继续领款**。

另有**联捐（joint donation）**流程：捐赠人在首版公示前为项目登记承诺
（正整数代币金额 + 至少需要几位其他捐赠人），财务按项目和结单号批量兑现，
系统自动找出"人人都达到门槛"的最大承诺集合。

所有金额与权重都是整数，全程没有任何浮点运算。

## 快速启动

```bash
docker compose up --build
```

- `ledger`：HTTP 服务，监听 `8000`，SQLite 落在命名卷 `ledger-data`（容器内
  `/data/matching.sqlite3`）。
- `demo`：等 `ledger` 健康检查通过后执行 `python -m app.demo_client`，
  通过真实 HTTP 走完整场景，并对每一步结果做断言，全部通过时输出
  `DEMO OK: all assertions passed.`。
- `pledge-ledger` / `pledge-demo`：联捐流程的**独立**账本（命名卷
  `pledge-data`）与演示 `python -m app.demo_pledges`，通过时输出
  `PLEDGE DEMO OK: all assertions passed.`。单独使用卷是为了让联捐产生的
  捐赠不改变原演示中断言的精确分款数字。

查看演示输出：

```bash
docker compose logs demo
docker compose logs pledge-demo
```

只跑服务、手动调用：

```bash
docker compose up -d ledger
curl -s localhost:8000/health
```

重置账本（会删除持久化卷，属破坏性操作，请确认后再执行）：

```bash
docker compose down -v
```

本地不装 Docker 时可用：

```bash
pip install -r requirements.txt
MATCHING_DB=/tmp/matching.sqlite3 uvicorn app.main:app --port 8000
python -m app.demo_client
```

## 计算规则

1. **捐赠合计**：同一捐赠人捐给同一项目的多笔金额先求和。
2. **捐赠人取值**：`floor(sqrt(合计 * 10^6))`，用 `math.isqrt` 精确向下取整。
3. **项目权重**：该项目所有**不同捐赠人**取值两两相乘（无序对，不包含自乘），
   乘积求和。只有一个捐赠人的项目权重为 0。
4. **分款**：`预算 * 权重 // 总权重` 向下取整；尾差按余数从大到小逐个补 1，
   余数相同按项目号升序。总权重为 0 时不分配，预算全部留存。
5. **复算后的新公示**：只使用"生效时尚未发出的预算"（`预算 - 已发回执合计`），
   只分给"从未领过款"的项目，权重按撤捐后的有效捐赠重算，规则同 4。

金额以十进制 TEXT 存库、在 Python 中做任意精度整数运算，因此超出 SQLite
64 位整数范围的大额也不会被截断；写入时校验必须为正整数。

## 联捐规则（承诺与结单）

1. **登记承诺**：首版公示**之前**，捐赠人可为每个项目登记一条承诺，含正整数
   代币 `amount` 和非负整数 `min_others`（至少需要几位**其他**捐赠人）。
   同一捐赠人对同一项目同时只能有一条 `open` 承诺（部分唯一索引保证）；
   已兑现的承诺留档，不阻止再登记新承诺。
2. **候选池（按身份去重）**：每次结单时，把"该项目仍有有效（未撤捐）捐赠的人"
   与"持有未兑现承诺的人"取并集，按 `donor_id` 去重。
3. **最大可行集合（迭代剥离）**：反复剔除所有 `min_others` 大于
   "当前池内除自己外人数"的承诺，直到稳定。剩余承诺即**唯一的最大**人人达标
   集合。同批承诺可以互相凑足人数，自己永远不计入自己的人头。阈值闭包问题的
   剥离结果与剔除顺序无关，实现按承诺 id 升序确定地打破平局。
4. **兑现**：为每条入选承诺插入一条普通 `donations` 记录（带 `pledge_id` 与
   `settlement_id` 溯源），承诺置为 `fulfilled`。这些捐赠是普通有效捐赠，
   **计入首版配捐权重**，也可在项目领款前按既有规则被财务撤捐。
5. **未达标者留待下次**：未入选承诺保持 `open`，原样进入后续结单；若本轮无人
   达标，结单记为 `empty` 并返回空名单（空结单同样落库，结单号同样幂等）。
6. **以入账瞬间为准**：整个计算与写入在一个 `BEGIN IMMEDIATE` 事务内完成，
   计算期间其他请求仍可捐赠、撤捐或发布首版；本单只看到事务开始时已提交的
   有效捐赠和未兑现承诺。
7. **首版抢先生效**：一旦首版公示已发布，新承诺登记和新结单一律 `409
   first_publication_locked` 整单退回、账面不变；但**已办结**的结单号仍可重放，
   取回原清单。
8. **结单号幂等**：`(project_id, settlement_id)` 唯一。同项目重送已办结单号 →
   返回原清单（HTTP 200，`replayed: true`），名单是结单当时的持久化快照，
   不受后续结单影响；同一单号用于别的项目 → `409 settlement_id_in_use`。

## 状态模型

- **公示（publication）**：每次 `POST /publications` 生成一个递增 `version`。
  同一时刻只有一个 `open` 公示，新公示会把上一个置为 `closed`。
  回执把 `version` 记死在上面——这就是领款用的"版号"。
- **撤捐（revocation）**：财务可撤掉一笔捐赠，前提是**该项目从未领过款**。
  撤捐后该项目进入 `suspended`，直到下一次公示生效；全局
  `pending_revocations` 计数 > 0 时视为"复算期间"。
- **复算期间**：只有 `suspended` 项目暂停领款；其他未领款项目仍可凭原公示
  版号正常领款。已领过款的项目本来就不再有可领额度。
- **回执**：`receipts` 表以 `(project_id, version)` 唯一。同项目带**原版号**
  重送已办妥的请求 → 返回原回执（HTTP 200，`replayed: true`）；其他版号
  已关闭 / 不存在的请求 → `409 stale_version`。

## 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/health` | 健康检查 |
| GET | `/finance` | 预算、已付、未花、当前公示、复算状态、被暂停项目 |
| GET | `/donors` | 捐赠人列表（名称仅作标识，不参与算术） |
| POST | `/donors` | `{"name": "..."}` |
| GET | `/projects` | 项目列表及各自公示金额、版号、权重、可领状态 |
| POST | `/projects` | `{"name": "..."}` |
| GET | `/projects/{id}` | 单项目：公示额、版号、权重、是否已领、`claimable` |
| POST | `/donations` | `{"donor_id", "project_id", "amount"}`，amount 正整数 |
| POST | `/donations/{id}/revoke` | 财务撤捐；触发该项目的复算暂停 |
| POST | `/budget` | `{"amount": int}`，只可设置一次 |
| POST | `/publications` | 生成下一版公示（v1 分全部预算；v2+ 需有撤捐） |
| GET | `/publications` | 所有公示（含每项目权重与金额） |
| GET | `/publications/{version}` | 单版公示 |
| POST | `/projects/{id}/claim` | `{"version": int}`；成功 201，回执重放 200 |
| GET | `/receipts/{id}` | 取回执 |
| POST | `/projects/{id}/pledges` | `{"donor_id", "amount", "min_others"}`；登记联捐承诺（首版前） |
| GET | `/projects/{id}/pledges` | 该项目全部承诺（含 open / fulfilled 状态） |
| POST | `/projects/{id}/settlements` | `{"settlement_id": str}`；按结单号兑现，成功 201，重放 200 |
| GET | `/projects/{id}/settlements` | 该项目全部结单及各自的兑现 / 待兑现清单 |

错误统一为 `{"error": "<code>", "detail": "..."}`。主要错误码：
`project_suspended`、`stale_version`、`no_positive_allocation`、
`project_already_paid`、`already_revoked`、`no_recalculation_pending`、
`budget_already_set`、`invalid_amount`（pydantic 校验失败为 422）、
联捐相关的 `pledge_already_open`、`first_publication_locked`、
`settlement_id_in_use`、`invalid_settlement_id`、`invalid_min_others`。

## 数据模型（SQLite）

- `donors`、`projects(suspended)`、`donations(revoked_at)`：捐赠账本，撤捐不删行，
  只是打上 `revoked_at` 时间戳，便于审计复算。
- `publications(version, available, total_weight, allocated, retained, status)`：
  每版公示的预算来源与去向，`allocated + retained == available` 恒成立。
- `allocations(version, project_id, weight, amount)`：该版每个项目的权重与金额快照。
- `receipts(project_id, version, amount)`：领款回执，`UNIQUE(project_id, version)`。
- `pledges(project_id, donor_id, amount, min_others, status, fulfilled_at)`：
  联捐承诺；部分唯一索引保证每个捐赠人对每个项目至多一条 `open` 承诺。
- `settlements(id, project_id, status, pool_size)`：结单，
  `UNIQUE(project_id, id)`；`status` 为 `settled` 或 `empty`，`pool_size`
  记录入账时去重后的候选池人数。
- `settlement_items(settlement_id, pledge_id, donation_id)`：本单兑现的承诺与
  对应新捐赠的映射。
- `settlement_pending(settlement_id, pledge_id)`：本单时刻仍未达标、留待下次
  的承诺快照，保证重放返回的是当时的原清单。
- `donations` 另增可空列 `pledge_id`、`settlement_id`：标记由承诺兑现产生的
  捐赠来源（旧库启动时自动 `ALTER TABLE` 迁移，历史数据不受影响）。
- `settings`：`budget`、`pending_recalc`。

写操作在 `BEGIN IMMEDIATE` 事务里串行化，撤捐 / 公示 / 领款 / 结单之间不会
出现竞态；结单的候选池读取与捐赠写入在同一事务内，看到的是入账瞬间的一致快照。

## 测试

```bash
pip install pytest httpx
python -m pytest -q tests
```

覆盖：整数开方向下取整、单捐赠人零权重、两两乘积、先取整后按余数补差、
零权重留存预算、同余数按项目号升序、完整"领款—撤捐—暂停—其他项目继续领款—
新版公示"—回执重放与过期请求、已领款项目禁止撤捐、整数校验；联捐侧覆盖
迭代剥离算法（同批互相达标、级联坍塌、身份去重、有效捐赠占池位、零阈值）、
HTTP 全流程（登记 / 重复拒绝 / 空名单留待下次 / 撤捐缩小候选池 / 结单重放 /
跨项目单号冲突 / 首版后整单退回但重放仍可用 / 兑现捐赠计入首版权重）与并发结单。

## 演示脚本（`app/demo_client.py`）

合成 4 个捐赠人、7 个项目、18 笔捐赠（含同人同项目多笔以验证求和），预算
`1,000,000`：

1. v1 分款：p1..p7 = 200954 / 61645 / 258517 / 57661 / 92463 / 145167 / 183593。
2. p1、p2、p4、p5 领款。
3. 财务撤掉 d1→p3 的那笔 20 代币捐赠，p3 暂停。
4. 复算期间：p3 领款被 `409 project_suspended` 拒绝；p6 仍按 v1 成功领款。
5. v2 只花未发出的 442110，只分给从未领款的 p3、p7，按撤捐后权重得
   170567 / 271543，留存 0。
6. p3、p7 领 v2；p1 带 v1 原版号重送 → 原回执（200, replayed）；p3 带 v1
   → 409 stale_version。
7. 最终 `paid == 1,000,000`，`unspent == 0`，复算状态结束。

## 联捐演示脚本（`app/demo_pledges.py`）

在独立账本上演示规格点名的两个关键场景。启动 `ledger` 后可打开
`http://localhost:8000/docs`（Swagger UI）按下列步骤手工点按，四个联捐接口
都在 `/projects/{id}/pledges` 与 `/projects/{id}/settlements` 下：

1. **同批互相达标**：a、b、c 各承诺 100 代币、各需 2 位"其他"捐赠人，且没有
   任何普通捐赠——三条承诺只有凑在同一结单里才互相满足，`BATCH-1` 一次兑现
   三条并生成三笔普通捐赠。d 承诺需 4 位其他人而池中只有 3 位，被剥离并保持
   `open`；随后 `BATCH-EMPTY` 记录空名单、d 留待下次。
2. **新人补位后兑现遗留承诺**：e 以一笔 25 的普通捐赠加入，池变为 5 人，
   `BATCH-2` 兑现 d 的遗留承诺。
3. **首版抢先生效**：另一项目登记承诺后发布首版；此后新承诺与新结单都被
   `409 first_publication_locked` 整单退回，而 `BATCH-1` 重放仍返回原清单；
   联捐项目因承诺兑现产生了 5 位不同捐赠人的有效捐赠，首版权重为正、分到配捐。

## 已知边界（余项）

- **"复算期间其他项目按原公示领款"与"新公示只分给从未领过的项目"**：演示按
  字面执行。因此复算期间若其他未领款项目抢先领了 v1，它就会退出 v2 的分配
  池，v2 只覆盖剩下的项目，未发预算相应变小。这是规格的直接推论，不是缺陷；
  若业务上希望"复算窗口内冻结一切领款"，需要改成全局暂停，与原文相反。
- 预算只能设置一次；如需调整须新建账本（单轮演练的简化）。
- 无鉴权、无 HTTPS、单 SQLite 写者：定位是离线单轮演练，不是生产部署。
- 同一捐赠人可重复录入为不同 `donor_id`（名称只是标签，不做去重），
  这会影响权重——符合"不同捐赠人"按 ID 判定的字面含义；联捐候选池的身份
  去重同样按 `donor_id` 进行。
- 联捐承诺只在首版公示前开放：首版发布后未兑现的 `open` 承诺永久保留在账上，
  但不再有结单能处理它们（新结单一律退回）；当前没有修改或主动撤销承诺的接口，
  承诺一经登记只能通过结单兑现或留存。
- 结单号是调用方提供的幂等键，服务只校验非空与长度（1–100），不负责编号规则。
- 本环境无 Docker 守护进程，Compose 已静态审阅（健康检查、依赖顺序、独立卷、
  非 root 用户）但未在此沙箱实际 `docker compose up`；应用与两个演示脚本均已用
  uvicorn + 真实 HTTP 实测，联捐演示另做了并发结单与旧库迁移验证。
