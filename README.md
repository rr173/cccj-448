# 工坊实作与资格服务

一个只用 Python 标准库实现的本地 JSON HTTP 服务，供社区工坊排工位、记录实作、确认资格、补证并追踪证据链。

```
python3 -m app.main            # http://127.0.0.1:8765, 状态存到 data/workshop.json
python3 -m app.main --port 9000 --state /tmp/w.json
```

启动时从 `--state` 指向的 JSON 文件恢复（不存在则从空状态开始），每次写请求成功后原子落盘。时间一律用 ISO-8601（`2026-01-01T09:00:00Z`），返回时统一为 UTC `...Z`。

借用柜台是独立服务，可单独启停（见下文「器材套件借用」）：

```
python3 -m app.counter --counter-id counter-A --port 9101 --state data/counter-A.json
```

测试：`python3 -m unittest discover -s tests -t .`（69 个用例）
演示：`python3 -m tests.smoke` 会打印一段完整的多段监护、追溯失效、补证、恢复的流程。
借用演示：`python3 -m tests.smoke_loans` 打印授权、断网交接、重连对账、取消、到期、换柜的完整流程。
归还演示：`python3 -m tests.smoke_returns` 打印异柜分次收件、断网持久化、验收隔离复检、上架再借、重发旧记录冲突与重启收敛的完整流程。

---

## 核心模型

| 概念 | 说明 |
| --- | --- |
| **类别 (category)** | 技能类别（如 `cat-A`）。可登记其步骤序列与"等效工位"对。 |
| **步骤 (step)** | 固定顺序、固定技能类别、固定所需监护资格、固定时长（`duration_minutes` 必填，可加 `min_minutes`/`max_minutes` 区间）。 |
| **工位 (station)** | 属于某类别，`risk_level` 为 `low`/`high`。只有低风险工位可直接做实作。 |
| **人 (person)** | 学员与师傅都是同一人登记表里的记录；学员取得资格后可当师傅。 |
| **实作记录 (record)** | 一次学员做某步骤的单次执行。可分多段，每段一名监护师傅；段首尾相接。 |
| **资格 (qualification)** | 某人某类别的签发结果。带状态事件、支撑记录、支撑来源与"可被自身证据证明"的派生状态。 |
| **补证 (evidence)** | 在场第二人对某段实作的独立监护确认（须提交 + 确认，二者都会校验独立性）。 |

### 关键规则如何落地

1. **步骤顺序**：签发时按 `order` 检查所选实作的连续执行不重叠；`prerequisites` 亦然。提前/逆序排工直接 409。
2. **一名师傅同时只看一名学员**：即使两个低风险工位同时空着也一样——`/sessions` 与 `/switch` 都会检查师傅已有段的开放区间，交叉即 409。
3. **换师傅**：`POST /sessions/{id}/switch` 追加新段，旧段保留，结束时间由 `/finish` 统一封口。
4. **主工位故障可移**：`POST /sessions/{id}/move` 仅当该步骤"尚未执行"时允许（该学员此步骤无任何完成记录即视为未执行），且目标须在类别 `equivalents` 中登记为等效。移动**不重写已记录的段**，只记 `moves` 并改当前工位。
5. **资格在工作期间变化**：资格状态按时间点回放（`status_events`）。撤销/暂停只影响暂停之后的监护；暂停前已完成的实作仍有效。**追溯无效**（`/invalidate` 可指定 `since`）则从该时刻起再无有效窗口。
6. **补证**：`POST /records/{rid}/evidence` 提交，`/confirm` 确认。第二人必须：
   - 该段内确实在场（`present: true`）；
   - 在整段确认区间内持有该类别的**当时**有效资格（后来取得的不算）；
   - 该区间内未在监护其他学员（交叉即拒）；
   - 不是该实作的学员本人，也不是这段的监护师傅本人；
   - 其资格支撑不能反过来依赖正在补证的资格（防互相作证闭环）。
7. **签发**：`POST /guardians/{gid}/qualifications` 要求该类别**全部**步骤都有有效实作且顺序合规。
8. **质疑与暂停**：派生状态（`status`）在证据不再成立时变为 `challenged` 且 `suspect: true`，该资格不再可用于发起新的监护。
9. **级联**：`/invalidate` 与 `/reverify` 会定向传播——仅当下游资格的实作在其支撑资格失效后"不再有有效证明"时才被质疑；历史实作与签发记录本身不删改。
10. **补回证后恢复**：`POST /qualifications/{qid}/restore` 在补证使证据重新成立后恢复；恢复会按当前证据重算 `support`。**被追溯作废的原始签发不能靠 restore 复活**，只能重新签发。

---

## 接口

### 元数据
| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/health` | 存活检查 |
| POST | `/categories` | `{id?, name, equivalents?}` |
| GET | `/categories` · `/categories/{cid}` | 列表 / 详情 |
| POST | `/categories/{cid}/curriculum` | 发布步骤：`{steps:[{id?, title, required_category?, duration_minutes?, min_minutes?, max_minutes?, prerequisites?}], equivalents?:[[station,station]]}` |
| POST | `/stations` | `{id, name, category, risk_level?}` |
| GET | `/stations` | 列表 |

### 人与师傅
| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/people` | `{id?, name}` |
| GET | `/people` · `/people/{pid}` | 详情含资格与实作 |
| POST | `/guardians` | `{id?, name}`，可与已有 `people` 复用同一 id |
| GET | `/guardians` | 已登记师傅 |

### 实作
| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/sessions` | `{student_id, step_id, station_id, guardian_id, start?}` |
| POST | `/sessions/{id}/switch` | `{guardian_id, at?}`（封口旧段、开新段） |
| POST | `/sessions/{id}/move` | `{station_id, at?}` |
| POST | `/sessions/{id}/finish` | `{end?}`（默认现在） |
| POST | `/sessions/{id}/abort` | `{reason?}` |
| GET | `/sessions` · `/sessions/{id}` | 列表 / 详情 |

### 资格
| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/guardians/{gid}/qualifications` | `{category_id}` 签发 |
| GET | `/guardians/{gid}/qualifications` · `/qualifications/{qid}` | |
| POST | `/qualifications/{qid}/suspend` | `{reason}` 仅影响以后 |
| POST | `/qualifications/{qid}/reinstate` | 基础仍成立时解除暂停 |
| POST | `/qualifications/{qid}/invalidate` | `{reason, since?}` 追溯作废 |
| POST | `/qualifications/{qid}/restore` | 补证后由质疑恢复 |
| GET | `/trace/{qid}` | 逐步证据、缺口、来源、支撑链、依赖者 |

### 补证与维护
| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/records/{rid}/evidence` | `{witness_id, start, end, present, statement, confirm?}` |
| GET | `/records/{rid}/evidence` | |
| POST | `/evidence/{eid}/confirm` · `/evidence/{eid}/reject` | |
| POST | `/reverify` | 重新评估全库，返回被改变者 |
| GET | `/audit` | 审计日志 |

错误一律返回 `{"error": "...", "details": [...]}`，状态码 400/404/409/405/500。

---

## 器材套件借用（接待处 + 柜台）

接待处（本服务）受理套件借单并授权给指定借用柜台；柜台是**可独立启停的本地服务**，各自持久化。柜台与接待处之间断网时，已收到授权的柜台仍能核对领取人与截止时间并办理整套交接；恢复通信后双方按授权、取消、结果三类消息对账，消息可重复、延迟、乱序抵达。

### 模型

| 概念 | 说明 |
| --- | --- |
| **器材类型 (equipment type)** | 可要求会员持有某类**可用资格**（`required_category` 指向上文的技能类别）。 |
| **器材 (item)** | 按序列号登记在**一个**柜台，属于一种类型；状态 `available` → `on_loan`，逐件归还后验收合格回 `available`（在收件柜台重新上架）、未验收/不合格为 `quarantine`（隔离可复检）。 |
| **柜台 (counter)** | 登记 `base_url` 的独立服务；接待处按 `inventory_version` 随授权推送器材清单快照。 |
| **借单 (loan order)** | 会员、柜台、各类型件数、领用截止时间。状态：`open`（无未结清授权）→ `authorized`（有未结清授权轮次）→ `fulfilled`（已交接，终态）。 |
| **授权轮次 (round)** | 一次针对某柜台的授权，携带截止时间、件数与清单快照。只能以**实际交接**或**柜台确认未交接且已关闭**（取消/到期）结清。 |
| **凭据 (receipt)** | 整套实际发出的序列号一起记入；办不成则一件不出。 |

### 协议要点（断网安全如何实现）

1. **授权时检查**：接待处在授权瞬间检查会员资格（每种要求资格的类型）与该柜台可用库存（总数 − 已借出 − 未结清预留），通过才建轮次并预留库存；同一件器材不会同时算给两单。
2. **柜台自治**：柜台只认**自己收到**的授权。领取时核对领取人与截止时间（**恰在截止时刻不得首次领用**，须严格早于）；整套序列号一次记入凭据，缺一件则整单不出。重试同一授权返回**原凭据**，不重复发放；已完成的交接在截止后仍可重查。
3. **取消与领取竞速**：以指定柜台先确认的结果为准。柜台已交接则取消失败（接待处随即按交接结清）；柜台先确认取消则授权关闭，之后的领取被拒。
4. **接待处不擅自结清**：接待处时钟走过截止时刻**不**释放库存、不结清轮次，只显示 `pending_verification: true`（待核实）；柜台已交接未传回时同样如此——这批库存不会再次允诺给别人，同单也不能换柜。柜台确认「从未交接且授权已关闭（取消或到期）」后才释放。
5. **换柜**：旧柜台确认未交接后，同单才能开新授权轮次（可换柜台），新轮次重新检查资格与库存。一张借单最多实际交接一次。
6. **乱序与重发**：授权、取消在柜台侧幂等；取消先于授权到达会留下墓碑，迟到的授权不会复活；清单快照按 `inventory_version` 单调应用。资格变化只影响接待处之后发出的授权，旧授权只按柜台收到的取消与原截止时间处理。
7. **对账**：`POST /counters/{cid}/sync` 先补发未送达的授权/取消，再拉取柜台全部授权状态结清；双方重启后重发即可收敛到一致的状态与库存。

### 接待处接口（借用）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/equipment/types` | `{id?, name, required_category?}` 登记器材类型 |
| GET | `/equipment/types` | 列表 |
| POST | `/equipment/items` | `{serial, type_id, counter_id}` 按序列号登记到柜台 |
| GET | `/equipment/items` | 列表（含 `status`、`on_loan_by`） |
| POST | `/counters` | `{id?, name, base_url}` 登记柜台服务地址 |
| GET | `/counters` · `/counters/{cid}/stock` | 柜台列表 / 分类型库存账（total/on_loan/reserved/available 及预留来源） |
| POST | `/counters/{cid}/sync` | 与该柜台对账：补发未送达消息、拉取状态结清，返回报告与最新库存 |
| POST | `/loans` | `{id?, member_id, counter_id, items:{type:count}, deadline}` 受理借单 |
| GET | `/loans` · `/loans/{lid}` | 借单列表 / 详情（轮次、凭据、`pending_verification`） |
| POST | `/loans/{lid}/authorize` | `{counter_id?}` 开新授权轮次（默认借单柜台；换柜传新柜台），尽量立即送达 |
| POST | `/loans/{lid}/cancel` | 请求取消当前轮次（未结清前重复调用幂等） |
| POST | `/loans/{lid}/sync` | 与该借单当前柜台对账 |

### 柜台服务接口

```
python3 -m app.counter --counter-id counter-A --port 9101 --state data/counter-A.json
```

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/health` | 存活检查（含柜台 id） |
| POST | `/authorizations` | 接收授权（幂等；含清单快照与 `inventory_version`；地址不符或内容冲突即 409） |
| GET | `/authorizations` · `/authorizations/{aid}` | 柜台视角的授权状态（接待处对账拉取用） |
| POST | `/authorizations/{aid}/cancel` | 接收取消（幂等；未知授权留墓碑，迟到授权不再生效） |
| POST | `/authorizations/{aid}/pickup` | `{member_id, at?}` 办理整套交接；重试返回原凭据 |
| GET | `/stock` · `/audit` | 柜台本地库存视图 / 审计日志 |

### 本地演示（断网与重连）

```
# 终端 1：接待处            # 终端 2：柜台 A
python3 -m app.main --port 8765 --state /tmp/desk.json
python3 -m app.counter --counter-id counter-A --port 9101 --state /tmp/counterA.json
```

```
# 登记柜台、类型（电钻需 cat-A 资格）、器材
curl -X POST :8765/counters -d '{"id":"counter-A","name":"东门","base_url":"http://127.0.0.1:9101"}'
curl -X POST :8765/equipment/types -d '{"id":"tt-drill","name":"电钻","required_category":"cat-A"}'
curl -X POST :8765/equipment/items -d '{"serial":"DRILL-1","type_id":"tt-drill","counter_id":"counter-A"}'
# 受理借单并授权（会员 mei 须先在现有服务中持有 cat-A 可用资格）
curl -X POST :8765/loans -d '{"id":"L1","member_id":"mei","counter_id":"counter-A","items":{"tt-drill":1},"deadline":"2027-01-01T10:00:00Z"}'
curl -X POST :8765/loans/L1/authorize            # → 记下 rounds[0].id，如 auth-0007
# 断网：停掉接待处（Ctrl-C）。柜台仍可交接：
curl -X POST :9101/authorizations/auth-0007/pickup -d '{"member_id":"mei"}'   # → 凭据
curl -X POST :9101/authorizations/auth-0007/pickup -d '{"member_id":"mei"}'   # → 同一凭据
# 重连：重启接待处后对账
curl -X POST :8765/counters/counter-A/sync       # → settled: handed_over
curl :8765/loans/L1                              # → fulfilled，含凭据
```

`python3 -m tests.smoke_loans` 把上述流程（含取消挂起、到期结清、换柜）自动完整演一遍。

---

## 器材逐件归还周转（收件柜台 + 接待处裁决）

会员把一套工具分件归还：今天把电钻交到东门、下周把附件交到西门都可以。**任一已登记柜台**都能凭「原领用凭据编号 + 器材序列号」逐件收件；柜台断网时收件与验收仍可办理，两项都落在柜台自己的状态文件里，重启后可查。接待处在对账时才做权威裁决，并把裁决结果和最新清单推回柜台。

### 模型与状态

| 概念 | 说明 |
| --- | --- |
| **收件记录 (intake)** | 柜台对一件实物的一次收件，带**稳定标识**（柜台生成 `intake-<柜台>-<序号>`，也可由调用方指定 `id`）。重发同一标识保留原记录与验收历史；同一标识改指另一件直接 409，原记录不动。 |
| **验收事件 (inspection)** | `pass`/`fail`，同样带稳定标识、可重发幂等。不合格的实物留在收件柜**隔离区**，可反复复检；复检合格后才上架。 |
| **裁决状态（接待处）** | `pending`（先到的收件，等发放结果补到）/ `confirmed`（确认原柜确实发出、且该件属于本次借出）/ `conflict`（凭据与序列号不匹配，或同一件本次借出已被另一笔收件确认；或新借出后老凭据的迟到记录）/ `shelved`（确认且验收合格，已在收件柜上架，归还结束）。 |
| **未还清单** | 借单按件维护。一件只要有 `confirmed`/`shelved` 的收件就从原借单未还清单移除——**即使验收不合格、仍在隔离**。 |
| **器材代次** | 每件器材记下当前借出的凭据号 `loan_receipt_id`。新借出发生后，老凭据的迟到/重复收件、验收、领用结果与柜台清单都不能把它归回上一轮，也不能释放其他借单的库存（裁决为 `stale_generation` 冲突）。 |

### 关键规则如何落地

1. **逐件确认、互不阻塞**：同一套的其他件没还，不影响已还件验收上架。
2. **接待处两条件才计已还**：① 原柜台确实在该凭据（授权轮次的交接收据）上发出了这个序列号；② 本次收件引用的凭据与该件匹配。两条件未齐（发放结果还没对账到）时收件保持 `pending`，不动器材账、不释放库存。
3. **冲突不释放库存**：凭据/序列号不匹配、同件本次借出已由另一笔收件确认，都判 `conflict`，实物留收件柜隔离，未还清单不减少。
4. **合格才进可借库存**：只有「收件确认 + 验收合格」才把器材在**收件柜台**计为 `available`，可被现有授权/领用流程再次发出；不合格是 `quarantine`，不计可借。每件任何时刻至多归一个柜台可借。
5. **幂等与代际安全**：收件与验收都按稳定标识幂等；裁决两阶段（先结构判冲突，再在有效申请里取首个获胜者），已确认记录永久占住该件的获胜槽。
6. **重启重连收敛**：柜台重启读自己的状态文件（收件+验收都在）；接待处重启后 `sync` 拉取全部收件重裁，并回推裁决与按 `inventory_version` 单调应用的清单快照。

### 柜台服务接口（归还）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/returns` | `{id?, receipt_id, serial, member_id?}` 登记一件收件（断网可办，幂等；同 id 换件 409） |
| GET | `/returns` · `/returns/:iid` | 本柜收件列表 / 详情（含验收历史、`physical_state`、接待处裁决 `desk_status`） |
| POST | `/returns/:iid/inspection` | `{id?, verdict:"pass"\|"fail", note?, at?}` 登记验收；不合格可复检，已上架/冲突件拒办 |
| POST | `/returns/:iid/desk-status` | 接待处回推裁决（`pending`/`confirmed`/`conflict`/`shelved`），单调不翻案 |
| POST | `/inventory` | 接待处推送该柜权威清单快照，按 `inventory_version` 单调应用 |
| GET | `/return-stock` | 收件侧实物视图：`shelf`（可借）/`quarantine`/`held_pending`/`awaiting_inspection`/`awaiting_shelving` 分桶 |

### 接待处接口（归还）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/returns` · `/returns/:iid` | 全库收件裁决列表 / 详情 |
| GET | `/loans/:lid/returns` | 该借单逐件 `outstanding` 未还清单与关联收件 |
| GET | `/loans/:lid` | 现含 `outstanding_serials` 与 `returned_serials`（每件收件柜、验收结果、状态） |
| GET | `/equipment/items` | 现含 `loan_receipt_id`（当前代次凭据）与 `available_at`（可借柜台）；状态新增 `quarantine` |
| GET | `/counters/:cid/stock` | 分类型账新增 `quarantine`，`available = total − on_loan − reserved − quarantine` |
| POST | `/counters/:cid/sync` | 对账报告新增 `returns` 段：收件入库、确认/冲突/待核/上架、裁决回推与清单推送结果 |

### 本地 HTTP 操作示例（异柜分次归还）

```
# 柜台 A（东门）离线收到电钻并验收合格（接待处不可达也能办）
curl -X POST :9101/returns -d '{"id":"rk-drill-1","receipt_id":"rcpt-auth-0007","serial":"DRILL-1","member_id":"mei"}'
curl -X POST :9101/returns/rk-drill-1/inspection -d '{"id":"insp-1","verdict":"pass"}'
# 重连后接待处对账：确认+上架，电钻从 L1 未还清单移除、成为东门可借库存
curl -X POST :8765/counters/counter-A/sync
# 一周后电池交到西门柜台 B，先判不合格入隔离
curl -X POST :9102/returns -d '{"id":"rk-bat-1","receipt_id":"rcpt-auth-0007","serial":"BAT-1","member_id":"mei"}'
curl -X POST :9102/returns/rk-bat-1/inspection -d '{"verdict":"fail","note":"外壳开裂"}'
curl -X POST :8765/counters/counter-B/sync      # 确认归还但 quarantine，未还清单已清空
curl -X POST :9102/returns/rk-bat-1/inspection -d '{"verdict":"pass","note":"复检合格"}'
curl -X POST :8765/counters/counter-B/sync      # 上架，电池成为西门可借库存
curl :8765/loans/L1                              # outstanding_serials 为空
```

`python3 -m tests.smoke_returns` 自动演示：断网收件+柜台重启、异柜分次归还、不合格隔离与复检、上架后经现有流程再借、重发同 id/老凭据迟到记录的冲突结果，以及双方重启重连后的对账收敛。

---

## 目录

```
app/util.py      时间解析、格式化、区间工具
app/store.py     状态、查找、JSON 落盘与载入
app/evaluate.py  证据引擎：时间窗口、可用性、覆盖、独立性
app/quals.py     签发、链检查、级联、support 重算
app/api.py       各接口的处理函数
app/loans.py     器材借用（接待处侧）：借单、授权轮次、库存账、与柜台对账
app/returns.py   逐件归还（接待处侧）：收件入库、两阶段裁决、未还清单、隔离与上架、代际保护
app/counter.py   借用柜台服务：独立持久化、离线交接/收件/验收、幂等与乱序安全
app/http.py      路由表
app/server.py    HTTP 收发、错误映射、持久化钩子
app/main.py      命令行入口
tests/           单元与端到端用例，smoke 与 smoke_loans 演示
```

## 已知边界

- 单进程内存状态 + 文件落盘（写临时文件后 fsync 再原子 rename），适合工坊单机。未做跨进程/多线程写锁；`ThreadingHTTPServer` 下并发写请求仍应串行发起。
- "尚未执行"用学员在该步骤的首个完成记录判定；若需允许学员重做同一工位，需要显式重开班次，这一层未做。
- 追溯作废后不允许 `restore`，按题意只能重新签发新的资格。
- 接待处到柜台的投递是"请求时尽力送达 + sync 补发"，没有后台重传线程；断网期间的未送达消息在下次 `sync` 时补发。与现有服务一致，柜台领取请求里的 `at` 时间由调用方提供（默认取本机当前时间）。
- 器材只登记不注销。借出后状态为 `on_loan`；逐件归还后，验收合格转 `available`（在收件柜台可借）、未验收或不合格转 `quarantine`（留收件柜隔离、可复检）。归还裁决在 `sync` 时收敛，没有后台进程。
