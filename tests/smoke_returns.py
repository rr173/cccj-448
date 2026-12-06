"""器材逐件归还周转的旁白式端到端演示。

  python3 -m tests.smoke_returns

场景：接待处 + 东门/西门两个可独立启停的柜台。一套电钻工具（电钻 + 电池）
被会员整套领走后，分两次在不同柜台归还；演示：

  1. 异柜分次收件：电钻先回东门、电池一周后回西门，逐件从原借单未还清单移除；
  2. 断网可办：柜台离线期间登记收件与验收，重启后记录仍在，重连后接待处对账；
  3. 验收不合格入隔离、可复检，复检合格后上架；
  4. 上架后器材在收件柜台成为可借库存，经现有授权/领用流程再次发出；
  5. 重发旧记录：同 id 重报保留原结果；新借出后老凭据的迟到收件被判冲突，
     不能把器材归回上一轮，也不能释放其他借单的库存。
"""
import json
import os
import tempfile
import threading
from datetime import datetime, timedelta, timezone

from app.server import WorkshopServer
from tests.helpers import Client, CounterRig, free_port, make_people, seed_root


def show(title, payload):
    print(f"\n== {title}")
    print(json.dumps(payload, indent=2, ensure_ascii=False)[:1800])


def later(**kwargs):
    return (datetime.now(timezone.utc) + timedelta(**kwargs)).strftime(
        "%Y-%m-%dT%H:%M:%SZ")


def main():
    tmp = tempfile.mkdtemp()
    state = os.path.join(tmp, "reception.json")
    port = free_port()
    srv = WorkshopServer(("127.0.0.1", port), state)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    east = CounterRig("counter-A")
    west = CounterRig("counter-B")
    c = Client(f"http://127.0.0.1:{port}")
    ce = Client(east.base)
    cw = Client(west.base)
    print(f"接待处: http://127.0.0.1:{port}  (状态 {state})")
    print(f"东门  : {east.base}  (状态 {east.state})")
    print(f"西门  : {west.base}  (状态 {west.state})")

    try:
        # ---- 准备：资格、柜台、类型与器材（一套 = 电钻 + 电池）
        c.post("/categories", {"id": "cat-A", "name": "电动工具"}, 201)
        make_people(c, "mei")
        seed_root(c, srv.store, "mei", "cat-A")
        c.post("/counters", {"id": "counter-A", "name": "东门",
                             "base_url": east.base}, 201)
        c.post("/counters", {"id": "counter-B", "name": "西门",
                             "base_url": west.base}, 201)
        c.post("/equipment/types",
               {"id": "tt-drill", "name": "电钻", "required_category": "cat-A"}, 201)
        c.post("/equipment/types", {"id": "tt-battery", "name": "电池"}, 201)
        c.post("/equipment/items",
               {"serial": "DRILL-1", "type_id": "tt-drill",
                "counter_id": "counter-A"}, 201)
        c.post("/equipment/items",
               {"serial": "BAT-1", "type_id": "tt-battery",
                "counter_id": "counter-A"}, 201)

        # ---- 1. 现有借单整套领用（沿用既有授权/交接流程）
        c.post("/loans", {"id": "L1", "member_id": "mei",
                          "counter_id": "counter-A",
                          "items": {"tt-drill": 1, "tt-battery": 1},
                          "deadline": later(hours=2)}, 201)
        loan = c.post("/loans/L1/authorize", {}, 201)[1]
        aid = loan["rounds"][-1]["id"]
        receipt = ce.post(f"/authorizations/{aid}/pickup",
                          {"member_id": "mei"}, 201)[1]
        c.post("/counters/counter-A/sync", {}, 200)
        show("1. 会员 mei 凭授权整套领走，凭据与序列号记入借单",
             {"receipt_id": receipt["id"], "serials": receipt["serials"],
              "loan": c.get("/loans/L1", 200)[1]["state"],
              "未还清单": c.get("/loans/L1", 200)[1]["outstanding_serials"]})

        # ---- 2. 断网：接待处离线，东门仍独立运行，照样登记收件与验收
        srv.shutdown()
        srv.server_close()
        print("\n-- 断网：接待处已停；东门柜台继续独立工作，本地持久化 --")
        _, drill_in = ce.post(
            "/returns",
            {"id": "rk-drill-1", "receipt_id": receipt["id"],
             "serial": "DRILL-1", "member_id": "mei"}, 201)
        ce.post("/returns/rk-drill-1/inspection",
                {"id": "insp-drill-1", "verdict": "pass",
                 "note": "夹头正常"}, 201)
        # 柜台自身重启：从自己的状态文件恢复，收件与验收两项都还在
        east.stop()
        east.start()
        ce = Client(east.base)
        kept = ce.get("/returns/rk-drill-1", 200)[1]
        show("2. 东门离线收件+验收，柜台重启后记录仍在（本柜持久化）",
             {"intake_id": kept["id"], "latest_verdict": kept["latest_verdict"],
              "desk_status": kept["desk_status"],
              "physical_state": kept["physical_state"]})

        # ---- 3. 重连：接待处重启，对账确认原柜确实发出、收件属于该借出
        srv = WorkshopServer(("127.0.0.1", port), state)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        c = Client(f"http://127.0.0.1:{port}")
        report = c.post("/counters/counter-A/sync", {}, 200)[1]
        loan = c.get("/loans/L1", 200)[1]
        show("3. 东门对账：电钻被确认归还并上架，从未还清单移除",
             {"sync": report["returns"],
              "未还清单": loan["outstanding_serials"],
              "DRILL-1": next(i for i in c.get("/equipment/items", 200)[1]
                              if i["serial"] == "DRILL-1")})

        # ---- 4. 一周后，电池交到西门（另一柜台），先判不合格入隔离
        _, bat_in = cw.post(
            "/returns",
            {"id": "rk-bat-1", "receipt_id": receipt["id"],
             "serial": "BAT-1", "member_id": "mei"}, 201)
        cw.post("/returns/rk-bat-1/inspection",
                {"id": "insp-bat-1", "verdict": "fail",
                 "note": "外壳开裂"}, 201)
        report_b = c.post("/counters/counter-B/sync", {}, 200)[1]
        loan = c.get("/loans/L1", 200)[1]
        show("4. 西门收件、验收不合格：确认归还但留在西门隔离，未还清单已清空",
             {"sync": report_b["returns"],
              "未还清单": loan["outstanding_serials"],
              "BAT-1": next(i for i in c.get("/equipment/items", 200)[1]
                            if i["serial"] == "BAT-1"),
              "西门隔离区": cw.get("/return-stock", 200)[1]["types"]
              .get("tt-battery")})

        # ---- 5. 复检合格后上架，电池成为西门的可借库存
        cw.post("/returns/rk-bat-1/inspection",
                {"id": "insp-bat-2", "verdict": "pass",
                 "note": "更换外壳后复检合格"}, 201)
        c.post("/counters/counter-B/sync", {}, 200)
        show("5. 西门复检合格、重新上架；每件至多归一个柜台可借",
             {"BAT-1": next(i for i in c.get("/equipment/items", 200)[1]
                            if i["serial"] == "BAT-1"),
              "西门可借库存": c.get("/counters/counter-B/stock", 200)
              [1]["types"]})

        # ---- 6. 上架后再借：电钻从东门、电池从西门，经现有流程再次发出
        c.post("/loans", {"id": "L2", "member_id": "mei",
                          "counter_id": "counter-A",
                          "items": {"tt-drill": 1},
                          "deadline": later(hours=1)}, 201)
        loan2 = c.post("/loans/L2/authorize", {}, 201)[1]
        receipt2 = ce.post(
            f"/authorizations/{loan2['rounds'][-1]['id']}/pickup",
            {"member_id": "mei"}, 201)[1]
        c.post("/counters/counter-A/sync", {}, 200)
        c.post("/loans", {"id": "L3", "member_id": "mei",
                          "counter_id": "counter-B",
                          "items": {"tt-battery": 1},
                          "deadline": later(hours=1)}, 201)
        loan3 = c.post("/loans/L3/authorize", {}, 201)
        receipt3 = cw.post(
            f"/authorizations/{loan3[1]['rounds'][-1]['id']}/pickup",
            {"member_id": "mei"}, 201)[1]
        c.post("/counters/counter-B/sync", {}, 200)
        show("6. 上架器材通过现有授权/领用流程再次发出（新一轮借出）",
             {"L2_凭据": receipt2["id"], "L2_serials": receipt2["serials"],
              "L3_凭据": receipt3["id"], "L3_serials": receipt3["serials"],
              "器材账": c.get("/equipment/items", 200)[1]})

        # ---- 7. 重发旧记录：同 id 保留原结果；老凭据迟到收件判冲突
        _, redelivered = ce.post(
            "/returns",
            {"id": "rk-drill-1", "receipt_id": receipt["id"],
             "serial": "DRILL-1", "member_id": "mei"}, 200)
        # 同一 id 想换成另一件 -> 拒绝，原记录不动
        st, swapped = ce.post(
            "/returns",
            {"id": "rk-drill-1", "receipt_id": receipt["id"],
             "serial": "BAT-1", "member_id": "mei"}, 409)
        # 新借出已发生后，老凭据（第一轮 receipt）的迟到收件 -> 冲突
        ce.post("/returns",
                {"id": "rk-stale", "receipt_id": receipt["id"],
                 "serial": "DRILL-1", "member_id": "mei"}, 201)
        report = c.post("/counters/counter-A/sync", {}, 200)[1]
        show("7. 重发与代际保护：同 id 不替换、老凭据迟到记录冲突且不释放库存",
             {"同id重报保留原验收": redelivered["latest_verdict"],
              "同id换件被拒": swapped["error"],
              "sync冲突": report["returns"]["conflicts"],
              "DRILL-1仍属L2": next(i for i in c.get("/equipment/items", 200)[1]
                                    if i["serial"] == "DRILL-1"),
              "L2未还清单": c.get("/loans/L2", 200)[1]["outstanding_serials"]})

        # ---- 8. 凭据与序列号不匹配、同件重复确认 -> 冲突，不释放库存
        # 8a. 合法归还 L3 的电池（先到先确认）
        cw.post("/returns",
                {"id": "rk-bat-real", "receipt_id": receipt3["id"],
                 "serial": "BAT-1", "member_id": "mei"}, 201)
        cw.post("/returns/rk-bat-real/inspection",
                {"id": "insp-bat-real", "verdict": "pass"}, 201)
        c.post("/counters/counter-B/sync", {}, 200)
        # 8b. 凭据里根本没有该序列号 -> 冲突，实物留隔离，库存不释放
        cw.post("/returns",
                {"id": "rk-mismatch", "receipt_id": receipt3["id"],
                 "serial": "DRILL-1", "member_id": "mei"}, 201)
        # 8c. 同一件本次借出已由 rk-bat-real 确认，第二笔收件 -> 冲突
        cw.post("/returns",
                {"id": "rk-bat-dup", "receipt_id": receipt3["id"],
                 "serial": "BAT-1", "member_id": "mei"}, 201)
        report = c.post("/counters/counter-B/sync", {}, 200)[1]
        mismatch = c.get("/returns/rk-mismatch", 200)[1]
        show("8. 凭据/序列号不匹配、同件本次借出重复确认均为冲突，库存不被释放",
             {"合法归还": c.get("/returns/rk-bat-real", 200)[1]["status"],
              "不匹配记录": {"id": mismatch["id"], "status": mismatch["status"],
                            "reason": mismatch["reason"]},
              "重复确认冲突": report["returns"]["conflicts"],
              "电池仍正常上架": next(i for i in c.get("/equipment/items", 200)[1]
                                     if i["serial"] == "BAT-1")["status"],
              "西门库存账": c.get("/counters/counter-B/stock", 200)[1]["types"]})

        # ---- 9. 接待处与柜台重启、重连后逐件位置/未还/可借库存仍对得上
        srv.shutdown()
        srv.server_close()
        east.stop()
        west.stop()
        srv = WorkshopServer(("127.0.0.1", port), state)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        east.start()
        west.start()
        c = Client(f"http://127.0.0.1:{port}")
        ce = Client(east.base)
        cw = Client(west.base)
        c.post("/counters/counter-A/sync", {}, 200)
        c.post("/counters/counter-B/sync", {}, 200)
        show("9. 双方重启重连后对账收敛：借单未还清单、逐件位置、可借库存",
             {"借单": [{"id": l["id"], "state": l["state"],
                        "未还": l["outstanding_serials"]}
                       for l in c.get("/loans", 200)[1]],
              "器材账": c.get("/equipment/items", 200)[1],
              "东门库存": c.get("/counters/counter-A/stock", 200)[1]["types"],
              "西门库存": c.get("/counters/counter-B/stock", 200)[1]["types"],
              "接待处收件总数": len(c.get("/returns", 200)[1])})
        print(f"\n状态文件保留在 {tmp}，可直接查看。")
    finally:
        srv.shutdown()
        srv.server_close()
        east.stop()
        west.stop()


if __name__ == "__main__":
    main()
