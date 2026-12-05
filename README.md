# 工坊实作与资格服务

一个只用 Python 标准库实现的本地 JSON HTTP 服务，供社区工坊排工位、记录实作、确认资格、补证并追踪证据链。

```
python3 -m app.main            # http://127.0.0.1:8765, 状态存到 data/workshop.json
python3 -m app.main --port 9000 --state /tmp/w.json
```

启动时从 `--state` 指向的 JSON 文件恢复（不存在则从空状态开始），每次写请求成功后原子落盘。时间一律用 ISO-8601（`2026-01-01T09:00:00Z`），返回时统一为 UTC `...Z`。

测试：`python3 -m unittest discover -s tests -t .`（29 个用例）
演示：`python3 -m tests.smoke` 会打印一段完整的多段监护、追溯失效、补证、恢复的流程。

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

## 目录

```
app/util.py      时间解析、格式化、区间工具
app/store.py     状态、查找、JSON 落盘与载入
app/evaluate.py  证据引擎：时间窗口、可用性、覆盖、独立性
app/quals.py     签发、链检查、级联、support 重算
app/api.py       各接口的处理函数
app/http.py      路由表
app/server.py    HTTP 收发、错误映射、持久化钩子
app/main.py      命令行入口
tests/           单元与端到端用例，smoke 演示
```

## 已知边界

- 单进程内存状态 + 文件落盘（写临时文件后 fsync 再原子 rename），适合工坊单机。未做跨进程/多线程写锁；`ThreadingHTTPServer` 下并发写请求仍应串行发起。
- "尚未执行"用学员在该步骤的首个完成记录判定；若需允许学员重做同一工位，需要显式重开班次，这一层未做。
- 追溯作废后不允许 `restore`，按题意只能重新签发新的资格。
