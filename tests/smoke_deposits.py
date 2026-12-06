"""保证金结算 + 分笔原路退款的旁白式端到端演示。

  python3 -m tests.smoke_deposits

场景：一张工坊借单由 Alice（微信 50000 分）和 Bob（支付宝 30000 分）合付
保证金 80000 分；借单含电钻（每件上限 40000）、电池（上限 20000）、延长线
（上限 20000）各一件。会员领走整套后只陆续归还：

  1. 接待员在首次授权前一次性录入：三类每件最高扣赔额 + 两条带凭据号、
     原付款来源、实收金额的付款记录；实收合计必须等于上限之和；
  2. 领用后按实际凭据序列号逐件结算：电钻首次验收合格 -> 整件留款释放
     （40000 分可退）；电池首次验收不合格 -> 进入「待最终裁定」，20000 分
     继续留款；延长线尚未收件 -> 全额继续留款；
  3. 分笔原路退款：RF-01 Alice 25000 即时成功；RF-02 Alice 10000 被模拟成
     「钱已退、回复丢失」，接待处超时后状态 unknown 但额度继续占用，
     期间超额/越凭据申请全部被拒、同申请号重发幂等、改金额 409；
     按申请重查确认成功后额度口径不变（占用转为已退）；
  4. RF-03 Bob 5000 模拟无回复 -> 重查仍 pending -> 支付侧裁定失败 ->
     接待处重查确认 failed，**额度释放**，新申请 RF-04 随即成功；
  5. 接待员对电池作唯一一次最终裁定：扣赔 8000 分（其余 12000 可退）；
     随后电池复检合格上架，已确定的裁定金额不被改变；RF-05 Bob 12000
     把裁定后释放的余额退完；
  6. 接待处与模拟支付服务双方重启、按申请同步重查：全部状态收敛，
     同一申请号重放仍是同一笔退款，支付侧无重复记录。

全程金额单位为整数分（1 元 = 100 分）。支付服务是 app.payment 的本地
模拟服务，可独立启停，不触达真实支付。
"""
import json
import os
import tempfile
import threading
import time

from app.server import WorkshopServer
from tests.helpers import Client, CounterRig, PaymentRig, free_port, make_people, seed_root

FAR = "2099-01-01T10:00:00Z"
ALICE_CRED = "WX-20261206-ALICE-0001"
BOB_CRED = "ALI-20261206-BOB-0002"


def show(title, payload):
    print(f"\n== {title}")
    print(json.dumps(payload, indent=2, ensure_ascii=False)[:2200])


def brief_deposit(d):
    """Compact, narration-friendly settlement snapshot."""
    return {
        "借单": d["loan_id"], "保证金状态": d["status"],
        "实收合计(分)": d["total_amount"], "单位": d["unit"],
        "每件上限": [{"类型": c["type_id"], "件数": c["count"],
                     "每件上限分": c["cap_per_item"], "上限合计分": c["cap_total"]}
                    for c in d["caps"]],
        "付款来源": [{"凭据号": p["credential"], "来源": p["source"],
                     "实收分": p["amount"], "已退分": p["refunded"],
                     "未决占用分": p["pending_or_unknown"],
                     "可用分": p["available"]} for p in d["payments"]],
        "逐件留款": [{"序列号": p["serial"], "类型": p["type_id"],
                      "状态": p["state"], "上限分": p["cap"],
                      "当前留款分": p["retention"], "最终扣赔分": p["deduction"],
                      "首次验收": p["first_verdict"],
                      "裁定": p["ruling"]} for p in d["pieces"]],
        "额度账": d["accounting"],
        "退款进度": [{"申请号": r["application_id"], "凭据": r["credential"],
                     "金额分": r["amount"], "接待处状态": r["status"],
                     "支付侧状态": r["payment_status"]} for r in d["refunds"]],
    }


def main():
    tmp = tempfile.mkdtemp(prefix="deposit-demo-")
    state = os.path.join(tmp, "reception.json")
    port = free_port()
    srv = WorkshopServer(("127.0.0.1", port), state)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    east = CounterRig("counter-A")
    pay = PaymentRig("pay-mock")
    c = Client(f"http://127.0.0.1:{port}")
    ce = Client(east.base)
    cp = Client(pay.base)
    print(f"接待处 HTTP : http://127.0.0.1:{port}  (状态 {state})")
    print(f"东门柜台    : {east.base}  (状态 {east.state})")
    print(f"模拟支付    : {pay.base}  (状态 {pay.state})")
    print("手动 HTTP 用法见 README「保证金结算」一节；本演示全部走真实 HTTP。")

    try:
        # ---- 世界准备：资格、柜台、模拟支付、三类器材各一件 ----
        c.post("/categories", {"id": "cat-A", "name": "电动工具"}, 201)
        make_people(c, "mei")
        seed_root(c, srv.store, "mei", "cat-A")
        c.post("/counters", {"id": "counter-A", "name": "东门",
                             "base_url": east.base}, 201)
        c.post("/payment/services",
               {"id": "pay-mock", "name": "本地模拟支付渠道",
                "base_url": pay.base}, 201)
        c.post("/payment/services/pay-mock/enable", {"enabled": True}, 200)
        c.post("/equipment/types",
               {"id": "tt-drill", "name": "电钻",
                "required_category": "cat-A"}, 201)
        c.post("/equipment/types", {"id": "tt-bat", "name": "电池"}, 201)
        c.post("/equipment/types", {"id": "tt-cord", "name": "延长线"}, 201)
        for serial, tid in (("DRILL-1", "tt-drill"), ("BAT-1", "tt-bat"),
                            ("CORD-1", "tt-cord")):
            c.post("/equipment/items",
                   {"serial": serial, "type_id": tid,
                    "counter_id": "counter-A"}, 201)

        # ---- 1. 受理借单；首次授权前一次确认保证金（两人合付） ----
        c.post("/loans", {"id": "L-DEP", "member_id": "mei",
                           "counter_id": "counter-A",
                           "items": {"tt-drill": 1, "tt-bat": 1, "tt-cord": 1},
                           "deadline": FAR}, 201)
        st, dep = c.post("/loans/L-DEP/deposit", {
            "caps": {"tt-drill": 40000, "tt-bat": 20000, "tt-cord": 20000},
            "payments": [
                {"credential": ALICE_CRED, "source": "微信支付（Alice 代付）",
                 "amount": 50000},
                {"credential": BOB_CRED, "source": "支付宝（Bob 代付）",
                 "amount": 30000},
            ]}, 201)
        show("1. 保证金确认：实收 80000 分 = 各件上限之和（40000+20000+20000）",
             brief_deposit(dep))

        # 反例：合计不等 / 凭据重复都会被拒（这里各演示一次）。
        st, bad = c.post("/loans", {"id": "L-BAD", "member_id": "mei",
                                    "counter_id": "counter-A",
                                    "items": {"tt-drill": 1},
                                    "deadline": FAR}, 201)
        st, err = c.post("/loans/L-BAD/deposit", {
            "caps": {"tt-drill": 40000},
            "payments": [{"credential": "DUP-1", "source": "x", "amount": 39999}]},
            409)
        show("1b. 校验：实收与上限合计不符 -> 409（差额在 details）",
             {"status": st, "error": err["error"], "details": err["details"]})

        # ---- 2. 沿用既有授权/领用流程整套发出，对账后按序列号建逐件账 ----
        loan = c.post("/loans/L-DEP/authorize", {}, 201)[1]
        aid = loan["rounds"][-1]["id"]
        receipt = ce.post(f"/authorizations/{aid}/pickup",
                           {"member_id": "mei"}, 201)[1]
        c.post("/counters/counter-A/sync", {}, 200)
        dep = c.get("/loans/L-DEP/deposit", 200)[1]
        show("2. 已领用：按实际凭据序列号生成三件留款线，领用后全额留款",
             {"receipt_id": receipt["id"], "serials": receipt["serials"],
              "逐件": [{"序列号": p["serial"], "状态": p["state"],
                        "留款分": p["retention"]} for p in dep["pieces"]],
              "额度账": dep["accounting"]})

        # ---- 3. 分件归还：电钻首次合格释放；电池首次不合格待裁；延长线未还 ----
        ce.post("/returns", {"id": "rk-drill", "receipt_id": receipt["id"],
                              "serial": "DRILL-1", "member_id": "mei"}, 201)
        ce.post("/returns/rk-drill/inspection",
                {"id": "insp-drill-1", "verdict": "pass",
                 "note": "夹头/转速正常"}, 201)
        ce.post("/returns", {"id": "rk-bat", "receipt_id": receipt["id"],
                              "serial": "BAT-1", "member_id": "mei"}, 201)
        ce.post("/returns/rk-bat/inspection",
                {"id": "insp-bat-1", "verdict": "fail",
                 "note": "外壳开裂、电芯鼓包"}, 201)
        # 延长线 CORD-1 不办收件：没有验收结果，继续留全额。
        c.post("/counters/counter-A/sync", {}, 200)
        dep = c.get("/loans/L-DEP/deposit", 200)[1]
        show("3. 一件可退（电钻合格释放 40000）、一件待裁（电池首次不合格，"
             "20000 仍留）、一件未还（延长线 20000 仍留）", brief_deposit(dep))

        # ---- 4. 第一笔分笔原路退款：Alice 凭据退 25000，即时成功 ----
        _, r1 = c.post("/loans/L-DEP/deposit/refunds", {
            "application_id": "RF-DEMO-01", "credential": ALICE_CRED,
            "amount": 25000, "note": "电钻已释放，先退 Alice 一部分"}, 201)
        show("4. RF-DEMO-01 原路退至 Alice 凭据 25000 分：支付成功",
             {"refund": r1["refund"], "支付侧记录": cp.get(
                 "/refunds/RF-DEMO-01", 200)[1]["status"]})

        # ---- 5. 模拟「已退钱但接待处没拿到回复」：RF-02 迟到成功 ----
        cp.post("/admin/behavior",
                {"application_id": "RF-DEMO-02", "behavior": "late_success"}, 200)
        t0 = time.time()
        _, r2 = c.post("/loans/L-DEP/deposit/refunds", {
            "application_id": "RF-DEMO-02", "credential": ALICE_CRED,
            "amount": 10000}, 201)
        waited = time.time() - t0
        dep = c.get("/loans/L-DEP/deposit", 200)[1]
        show("5. RF-DEMO-02 支付侧已成功但回复丢失：接待处超时判 unknown，"
             "10000 分继续占用额度（请求耗时 %.1fs）" % waited,
             {"退款状态": r2["refund"]["status"],
              "接待处最后错误": r2["refund"]["last_error"],
              "额度账": dep["accounting"],
              "Alice 凭据账": next(p for p in dep["payments"]
                                   if p["credential"] == ALICE_CRED)})

        # 重发同一申请号：原样返回同一笔；改成别的金额 -> 409。
        rep_status, replay = c.post("/loans/L-DEP/deposit/refunds", {
            "application_id": "RF-DEMO-02", "credential": ALICE_CRED,
            "amount": 10000}, 200)
        mut_status, mutated = c.post("/loans/L-DEP/deposit/refunds", {
            "application_id": "RF-DEMO-02", "credential": ALICE_CRED,
            "amount": 9999}, 409)
        show("5b. 申请号稳定：同号同额重发幂等返回原记录；同号改金额被拒",
             {"重发": {"status": rep_status, "idempotent": replay.get("idempotent"),
                       "refund_status": replay["refund"]["status"]},
              "改金额": {"status": mut_status, "error": mutated["error"]}})

        # 未知结果占用期间，任何会造成多退的申请都被两道额度挡住。
        blocks = []
        st, e = c.post("/loans/L-DEP/deposit/refunds", {
            "application_id": "RF-BLOCK-CRED", "credential": ALICE_CRED,
            "amount": 15001}, 409)
        blocks.append({"申请": "Alice 再退 15001（超该凭据可用 15000）",
                       "状态": st, "原因": e["error"]})
        st, e = c.post("/loans/L-DEP/deposit/refunds", {
            "application_id": "RF-BLOCK-ORDER", "credential": BOB_CRED,
            "amount": 30000}, 409)
        blocks.append({"申请": "Bob 退 30000（整单可用仅 5000）",
                       "状态": st, "额度明细": e["details"][0]})
        st, e = c.post("/loans/L-DEP/deposit/refunds", {
            "application_id": "RF-BLOCK-TINY", "credential": BOB_CRED,
            "amount": 5001}, 409)
        blocks.append({"申请": "Bob 退 5001（超整单可用 5000）",
                       "状态": st, "原因": e["error"]})
        show("5c. 结果未明期间继续占额：超额/越凭据并发式申请全部 409", blocks)

        # 按申请重查：支付侧最终结果是 succeeded -> 接待处收敛；占用转已退。
        q = c.post("/refunds/RF-DEMO-02/query", {}, 200)[1]["refund"]
        dep = c.get("/loans/L-DEP/deposit", 200)[1]
        show("5d. 按申请重查 RF-DEMO-02：迟到结果确认为成功",
             {"重查后状态": q["status"], "支付侧状态": q["payment_status"],
              "额度账": dep["accounting"],
              "说明": "unknown 与 succeeded 都占用额度，故可用余额不变；"
                      "只有 failed 才释放"})

        # ---- 6. RF-03 模拟无回复 -> 重查仍 pending -> 渠道裁定失败 -> 释放 ----
        cp.post("/admin/behavior",
                {"application_id": "RF-DEMO-03", "behavior": "silent"}, 200)
        _, r3 = c.post("/loans/L-DEP/deposit/refunds", {
            "application_id": "RF-DEMO-03", "credential": BOB_CRED,
            "amount": 5000}, 201)
        q3a = c.post("/refunds/RF-DEMO-03/query", {}, 200)[1]["refund"]
        cp.post("/admin/refunds/RF-DEMO-03/resolve",
                {"status": "failed", "reason": "模拟渠道失败：付款账户异常"}, 200)
        q3b = c.post("/refunds/RF-DEMO-03/query", {}, 200)[1]["refund"]
        dep = c.get("/loans/L-DEP/deposit", 200)[1]
        show("6. RF-DEMO-03：无回复时保持 unknown 占额；确定失败后重查转 failed，"
             "5000 分额度释放",
             {"创建即未知": r3["refund"]["status"],
              "首次重查(渠道仍pending)": q3a["status"],
              "渠道裁定失败后重查": q3b["status"],
              "额度账": dep["accounting"],
              "Bob 凭据账": next(p for p in dep["payments"]
                                 if p["credential"] == BOB_CRED)})

        # 释放出的额度立刻可被新申请使用：RF-04 Bob 5000 成功。
        _, r4 = c.post("/loans/L-DEP/deposit/refunds", {
            "application_id": "RF-DEMO-04", "credential": BOB_CRED,
            "amount": 5000}, 201)
        show("6b. 失败释放后新申请 RF-DEMO-04 成功",
             {"refund": r4["refund"]["application_id"],
              "status": r4["refund"]["status"]})

        # ---- 7. 接待员对电池作唯一一次最终裁定：扣赔 8000，其余可退 ----
        _, dep = c.post("/loans/L-DEP/deposit/pieces/BAT-1/ruling", {
            "deduction": 8000,
            "reason": "电池外壳开裂+电芯鼓包，按每件上限 20000 内裁定扣赔 8000"},
            200)
        bat = next(p for p in dep["pieces"] if p["serial"] == "BAT-1")
        show("7. 电池首次验收不合格 -> 接待员最终裁定扣赔 8000 分"
             "（上限 20000，其余 12000 释放可退；裁定只有一次）",
             {"电池件": {"状态": bat["state"], "裁定": bat["ruling"],
                         "留款分": bat["retention"],
                         "该件可退分": bat["cap"] - bat["ruling"]["deduction"],
                         "扣赔依据": bat["basis"]["inspections"]},
              "额度账": dep["accounting"]})
        st, again = c.post("/loans/L-DEP/deposit/pieces/BAT-1/ruling",
                           {"deduction": 1}, 409)
        show("7b. 重复裁定被拒（已确定金额不可改）",
             {"status": st, "error": again["error"]})

        # 复检合格并上架：旧的不合格首次结论 + 终裁仍然有效，金额不翻案。
        ce.post("/returns/rk-bat/inspection",
                {"id": "insp-bat-2", "verdict": "pass",
                 "note": "更换外壳并复检合格，上架"}, 201)
        c.post("/counters/counter-A/sync", {}, 200)
        dep = c.get("/loans/L-DEP/deposit", 200)[1]
        bat = next(p for p in dep["pieces"] if p["serial"] == "BAT-1")
        show("8. 电池复检合格上架，但终裁 8000 分不变（首次不合格触发的裁定终局）",
             {"电池件": {"收件裁决": bat["basis"]["desk_status"],
                         "验收历史": [e["verdict"] for e in bat["basis"]["inspections"]],
                         "状态": bat["state"], "最终扣赔分": bat["deduction"],
                         "当前留款分": bat["retention"]},
              "额度账": dep["accounting"]})

        # 裁定后新释放的 12000 中，Bob 凭据尚有额度，先退 12000（RF-05）。
        _, r5 = c.post("/loans/L-DEP/deposit/refunds", {
            "application_id": "RF-DEMO-05", "credential": BOB_CRED,
            "amount": 12000, "note": "电池裁定后剩余可退"}, 201)
        dep = c.get("/loans/L-DEP/deposit", 200)[1]
        show("9. RF-DEMO-05 退 Bob 12000 分（电池裁定后释放部分）",
             {"refund_status": r5["refund"]["status"], "最终额度账": dep["accounting"]})

        # 整单可退余额归零：再申请一分钱也会被整单额度挡住。
        st, e = c.post("/loans/L-DEP/deposit/refunds", {
            "application_id": "RF-FINAL-BLOCK", "credential": ALICE_CRED,
            "amount": 1}, 409)
        show("9b. 可退款项已结清（延长线 20000 仍留、电池扣赔 8000）："
             "再退 1 分也被拒", {"status": st, "error": e["error"]})

        # ---- 10. 双方重启 + 同步重查：持久化收敛、无重复退款 ----
        srv.shutdown()
        srv.server_close()
        east.stop()
        pay.stop()
        time.sleep(0.2)
        srv = WorkshopServer(("127.0.0.1", port), state)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        east.start()
        pay.start()
        c = Client(f"http://127.0.0.1:{port}")
        ce = Client(east.base)
        cp = Client(pay.base)
        report = c.post("/deposits/refunds/sync", {}, 200)[1]
        dep = c.get("/loans/L-DEP/deposit", 200)[1]
        pay_records = cp.get("/refunds", 200)[1]
        show("10. 接待处与模拟支付双双重启后：退款同步报告 + 最终结算单 + "
             "支付侧记录",
             {"退款同步报告": report,
              "最终额度账": dep["accounting"],
              "逐件最终状态": [{"序列号": p["serial"], "状态": p["state"],
                               "留款分": p["retention"], "扣赔分": p["deduction"]}
                              for p in dep["pieces"]],
              "接待处各笔退款": [(r["application_id"], r["status"], r["amount"])
                                for r in dep["refunds"]],
              "支付侧各笔退款": [(r["application_id"], r["status"], r["amount"])
                                for r in pay_records]})
        # 重启后重放 RF-01：仍是同一笔，支付侧不会多出记录。
        st, replay = c.post("/loans/L-DEP/deposit/refunds", {
            "application_id": "RF-DEMO-01", "credential": ALICE_CRED,
            "amount": 25000}, 200)
        show("10b. 重启后重放 RF-DEMO-01：幂等返回，支付侧退款记录数不变",
             {"status": st, "idempotent": replay["idempotent"],
              "支付侧记录数": len(cp.get("/refunds", 200)[1])})

        print(f"\n演示完成。状态文件保留在 {tmp}，可用 `python3 -m app.payment` "
              f"与 `python3 -m app.main` 按 README 的 HTTP 示例复跑。")
    finally:
        srv.shutdown()
        srv.server_close()
        east.stop()
        pay.stop()


if __name__ == "__main__":
    main()
