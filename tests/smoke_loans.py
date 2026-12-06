"""器材套件借用的旁白式端到端演示（含断网与重连）。

  python3 -m tests.smoke_loans

场景：接待处（现有资格服务）+ 两个可独立启停的柜台服务。演示授权、
断网期间柜台照常交接、重连后对账、取消挂起、到期结清与换柜。
"""
import json
import os
import tempfile
import threading
import time
from datetime import datetime, timedelta, timezone

from app.server import WorkshopServer
from tests.helpers import Client, CounterRig, free_port, make_people, seed_root


def show(title, payload):
    print(f"\n== {title}")
    print(json.dumps(payload, indent=2, ensure_ascii=False)[:1600])


def later(**kwargs):
    return (datetime.now(timezone.utc) + timedelta(**kwargs)).strftime(
        "%Y-%m-%dT%H:%M:%SZ")


def main():
    tmp = tempfile.mkdtemp()
    state = os.path.join(tmp, "reception.json")
    port = free_port()
    srv = WorkshopServer(("127.0.0.1", port), state)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    c = Client(f"http://127.0.0.1:{port}")
    rig_a = CounterRig("counter-A")
    rig_b = CounterRig("counter-B")
    ca, cb = Client(rig_a.base), Client(rig_b.base)
    print(f"接待处: http://127.0.0.1:{port}  (状态 {state})")
    print(f"柜台A : {rig_a.base}  (状态 {rig_a.state})")
    print(f"柜台B : {rig_b.base}  (状态 {rig_b.state})")

    try:
        # ---- 准备：资格、柜台、器材类型与器材
        c.post("/categories", {"id": "cat-A", "name": "电动工具"}, 201)
        make_people(c, "mei", "bo")
        seed_root(c, srv.store, "mei", "cat-A")  # mei 持有 cat-A 资格
        c.post("/counters", {"id": "counter-A", "name": "东门柜台",
                             "base_url": rig_a.base}, 201)
        c.post("/counters", {"id": "counter-B", "name": "西门柜台",
                             "base_url": rig_b.base}, 201)
        c.post("/equipment/types",
               {"id": "tt-drill", "name": "电钻", "required_category": "cat-A"}, 201)
        c.post("/equipment/types", {"id": "tt-battery", "name": "电池"}, 201)
        for s in ("DRILL-1", "DRILL-2"):
            c.post("/equipment/items",
                   {"serial": s, "type_id": "tt-drill", "counter_id": "counter-A"}, 201)
        for s in ("BAT-1", "BAT-2"):
            c.post("/equipment/items",
                   {"serial": s, "type_id": "tt-battery", "counter_id": "counter-A"}, 201)
        c.post("/equipment/items",
               {"serial": "DRILL-9", "type_id": "tt-drill", "counter_id": "counter-B"}, 201)

        # ---- 1. 受理借单并授权（在线，立即送达柜台）
        _, l1 = c.post("/loans", {"id": "L1", "member_id": "mei",
                                  "counter_id": "counter-A",
                                  "items": {"tt-drill": 1, "tt-battery": 1},
                                  "deadline": later(hours=1)}, 201)
        _, l1 = c.post("/loans/L1/authorize", {}, 201)
        show("1. L1 已授权并送达柜台A（库存被预留）",
             {"loan": {"state": l1["state"], "round": l1["rounds"][0]["state"]},
              "stock": c.get("/counters/counter-A/stock", 200)[1]["types"]})
        aid = l1["rounds"][0]["id"]

        # ---- 2. 断网：停掉接待处，会员直接到柜台领取
        srv.shutdown()
        srv.server_close()
        print("\n-- 断网：接待处已停止，柜台A 继续独立工作 --")
        _, receipt = ca.post(f"/authorizations/{aid}/pickup", {"member_id": "mei"}, 201)
        show("2. 柜台A 断网中完成整套交接（序列号写入凭据）", receipt)
        _, again = ca.post(f"/authorizations/{aid}/pickup", {"member_id": "mei"}, 200)
        show("重试领取返回原凭据，不重复发放", {"same": again == receipt})

        # ---- 3. 重连：接待处重启（读自己的状态文件），对账后结清
        srv = WorkshopServer(("127.0.0.1", port), state)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        print("\n-- 重连：接待处重启 --")
        show("3. 接待处尚不知情：借单仍 authorized，库存仍被占用",
             {"loan": c.get("/loans/L1", 200)[1]["state"],
              "stock": c.get("/counters/counter-A/stock", 200)[1]["types"]["tt-drill"]})
        _, report = c.post("/counters/counter-A/sync", {}, 200)
        show("sync 后结清为已交接，器材标记 on_loan",
             {"settled": report["settled"],
              "loan": c.get("/loans/L1", 200)[1]["state"],
              "stock": report["stock"]["tt-drill"]})

        # ---- 4. 取消遇到断网：挂起待核实，重连后由柜台确认结清
        c.post("/loans", {"id": "L2", "member_id": "mei", "counter_id": "counter-A",
                          "items": {"tt-battery": 1}, "deadline": later(hours=1)}, 201)
        c.post("/loans/L2/authorize", {}, 201)
        rig_a.stop()
        print("\n-- 断网：柜台A 已停止 --")
        _, l2 = c.post("/loans/L2/cancel", {}, 200)
        show("4. 取消无法送达：借单待核实，库存不释放",
             {"state": l2["state"],
              "pending_verification": l2["pending_verification"],
              "stock": c.get("/counters/counter-A/stock", 200)[1]["types"]["tt-battery"]})
        rig_a.start()
        print("\n-- 重连：柜台A 恢复 --")
        _, report = c.post("/counters/counter-A/sync", {}, 200)
        show("柜台确认未交接（cancelled），库存释放",
             {"settled": report["settled"],
              "stock": report["stock"]["tt-battery"]})

        # ---- 5. 到期：接待处时钟不能代替柜台确认
        c.post("/loans", {"id": "L3", "member_id": "mei", "counter_id": "counter-A",
                          "items": {"tt-battery": 1}, "deadline": later(seconds=3)}, 201)
        c.post("/loans/L3/authorize", {}, 201)
        time.sleep(3.5)
        _, l3 = c.get("/loans/L3", 200)
        show("5. 截止时间已过，接待处单方面不能结清（仍待核实）",
             {"state": l3["state"], "pending_verification": l3["pending_verification"]})
        _, report = c.post("/counters/counter-A/sync", {}, 200)
        show("柜台确认 expired 后才结清并释放库存",
             {"settled": report["settled"]})

        # ---- 6. 换柜：旧柜台确认未交接后，重新授权到柜台B
        c.post("/loans", {"id": "L4", "member_id": "mei", "counter_id": "counter-A",
                          "items": {"tt-drill": 1}, "deadline": later(hours=1)}, 201)
        c.post("/loans/L4/authorize", {}, 201)
        c.post("/loans/L4/cancel", {}, 200)  # 柜台在线，立即结清
        _, l4 = c.post("/loans/L4/authorize", {"counter_id": "counter-B"}, 201)
        aid4 = l4["rounds"][-1]["id"]
        _, receipt4 = cb.post(f"/authorizations/{aid4}/pickup",
                              {"member_id": "mei"}, 201)
        c.post("/counters/counter-B/sync", {}, 200)
        show("6. 换柜到 counter-B 并完成交接",
             {"rounds": [{"round": r["round"], "counter": r["counter_id"],
                          "state": r["state"]} for r in
                         c.get("/loans/L4", 200)[1]["rounds"]],
              "receipt": receipt4["serials"]})

        # ---- 7. 双方对账
        show("7. 对账：接待处视角",
             {"loans": [{"id": l["id"], "state": l["state"]}
                        for l in c.get("/loans", 200)[1]],
              "stock_A": c.get("/counters/counter-A/stock", 200)[1]["types"]})
        show("对账：柜台A 视角",
             {"auths": [{"id": a["id"], "state": a["state"],
                         "reason": a["close_reason"]}
                        for a in ca.get("/authorizations", 200)[1]],
              "stock": ca.get("/stock", 200)[1]["types"]})
        print(f"\n状态文件保留在 {tmp}，可直接查看。")
    finally:
        srv.shutdown()
        srv.server_close()
        rig_a.stop()
        rig_b.stop()


if __name__ == "__main__":
    main()
