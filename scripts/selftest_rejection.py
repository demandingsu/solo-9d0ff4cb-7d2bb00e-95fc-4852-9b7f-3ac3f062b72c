#!/usr/bin/env python3
"""退单登记修复的端到端自测脚本（对已启动的 API 发真实 HTTP 请求）。

覆盖：
1. /docs 与 OpenAPI 可访问，含 /orders 台账端点；
2. 批量退单：前序换箱保留、退单登记（单号/项数/原因）、后续停止、
   退单后同号单笔/批量重提均报 409 单号冲突，台账始终一条；
3. 单笔退单沿用旧回包格式，台账留 rejected，同号重提 409；
4. 同号并发：8 笔同合法载荷恰 1 笔确认、其余 409；
5. 多轮“批量退单 vs 单笔确认”同号碰撞：每号台账恰一条终局，
   绝不出现一笔退单 + 另一笔确认成功的双终局。

用法：
    python scripts/selftest_rejection.py [base_url] [--rounds N]
默认 base_url=http://127.0.0.1:8000，--rounds 默认 12。

退出码 0 表示全部断言通过。仅依赖 httpx（测试环境已安装）。
"""
from __future__ import annotations

import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import httpx

BASE = "http://127.0.0.1:8000"
ROUNDS = 12
args = sys.argv[1:]
_i = 0
while _i < len(args):
    a = args[_i]
    if a == "--rounds":
        _i += 1
        if _i < len(args):
            ROUNDS = int(args[_i])
    elif a.startswith("--"):
        pass  # 未知选项忽略
    else:
        BASE = a
    _i += 1

TS = str(time.time_ns())[-10:]
passed = 0
failed = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global passed, failed
    if cond:
        passed += 1
        print(f"  PASS  {name}")
    else:
        failed += 1
        print(f"  FAIL  {name}  {detail}")


def ledger(client: httpx.Client, order_no: str):
    rows = client.get("/orders", timeout=15).json()
    return [r for r in rows if r["order_no"] == order_no]


def main() -> int:
    print(f"== 目标服务: {BASE}（轮次 {ROUNDS}，时间戳 {TS}） ==")
    with httpx.Client(base_url=BASE, timeout=20) as c:
        h = c.get("/healthz")
        check("GET /healthz == 200", h.status_code == 200, h.text)
        docs = c.get("/docs")
        check("GET /docs == 200 且为 Swagger 页面",
              docs.status_code == 200 and "swagger" in docs.text.lower(),
              f"{docs.status_code}")
        spec = c.get("/openapi.json").json()
        for path in ("/orders/confirm", "/batch", "/orders", "/boxes"):
            check(f"OpenAPI 含路径 {path}", path in spec.get("paths", {}))

        # ---------- 场景 1：批量退单全链路 ----------
        print("\n[场景1] 批量退单登记 + 前序保留/后续停止 + 同号锁定")
        box = f"ST{TS}"
        r = c.post("/boxes/register", json={
            "box_no": box, "old_box_no": box, "length_cm": 100})
        check("登记测试箱", r.status_code == 201, r.text)

        br_no = f"BR-{TS}"
        r = c.post("/batch", json={"operations": [
            {"type": "move", "move": {
                "src_box_no": box, "start_cm": 30, "end_cm": 70,
                "new_box_no": f"{box}-B2"}},
            {"type": "confirm_order", "confirm_order": {
                "order_no": br_no,
                "items": [
                    {"old_box_no": box, "start_cm": 0, "end_cm": 10},
                    {"old_box_no": box, "start_cm": 20, "end_cm": 80}]}},
            {"type": "register", "register": {
                "box_no": f"{box}-B3", "old_box_no": f"{box}-B3",
                "length_cm": 5}},
        ]})
        check("批量 HTTP 200（回包格式不变）", r.status_code == 200, r.text)
        b = r.json()
        check("failed_at == 1（退单笔）", b.get("failed_at") == 1, str(b))
        check("executed/results 长度 == 2（后续笔未执行）",
              b.get("executed") == 2 and len(b["results"]) == 2, str(b))
        check("前序换箱笔 ok=true", b["results"][0]["ok"] is True)
        rej = b["results"][1]
        check("退单笔 ok=false", rej["ok"] is False, str(rej))
        check("批量回报含单号/项数/冲突项/原因",
              rej.get("order_no") == br_no and rej.get("item_count") == 2
              and rej.get("conflict_item") == 2 and bool(rej.get("reason")),
              str(rej))

        rows = ledger(c, br_no)
        check("台账恰一条该单号记录", len(rows) == 1, str(rows))
        if rows:
            check("台账状态 rejected 且 item_count=2、原因非空",
                  rows[0]["status"] == "rejected"
                  and rows[0]["item_count"] == 2 and bool(rows[0]["reason"]),
                  str(rows[0]))

        boxes = {x["box_no"]: x for x in c.get("/boxes").json()}
        check("前序箱位变更保留（B2 存在、B3 未创建）",
              f"{box}-B2" in boxes and f"{box}-B3" not in boxes,
              str(sorted(boxes)))
        b1_cur = sorted((s["cur_start_cm"], s["cur_end_cm"])
                        for s in boxes[box]["segments"])
        check("原箱余段坐标照旧 [(0,30),(70,100)]",
              b1_cur == [(0, 30), (70, 100)], str(b1_cur))
        q = c.get("/query", params={"old_box_no": box,
                                    "start_cm": 0, "end_cm": 100}).json()["rows"]
        check("退单未耗用任何实物（无 consumed 行）",
              all(x["kind"] == "intact" for x in q), str(q))

        r2 = c.post("/orders/confirm", json={
            "order_no": br_no,
            "items": [{"old_box_no": box, "start_cm": 0, "end_cm": 5}]})
        check("退单后原单号单笔重提 -> 409 单号冲突",
              r2.status_code == 409 and "冲突" in r2.json().get("detail", ""),
              f"{r2.status_code} {r2.text}")
        r3 = c.post("/batch", json={"operations": [
            {"type": "confirm_order", "confirm_order": {
                "order_no": br_no,
                "items": [{"old_box_no": box, "start_cm": 0, "end_cm": 5}]}},
            {"type": "register", "register": {
                "box_no": f"{box}-B4", "old_box_no": f"{box}-B4",
                "length_cm": 1}}]})
        b3 = r3.json()
        check("同号再走批量 -> 该笔冲突且停止（failed_at=0，仅 1 结果）",
              r3.status_code == 200 and b3.get("failed_at") == 0
              and len(b3["results"]) == 1
              and b3["results"][0]["ok"] is False
              and "冲突" in b3["results"][0].get("error", ""), str(b3))
        check("冲突重提后台账仍恰一条 rejected",
              len(ledger(c, br_no)) == 1)
        check("冲突批量的后续 register 未执行（B4 不存在）",
              f"{box}-B4" not in {x["box_no"] for x in c.get("/boxes").json()})

        # ---------- 场景 2：单笔退单旧格式 ----------
        print("\n[场景2] 单笔退单沿用现有回包格式并登记")
        sr_no = f"SR-{TS}"
        r = c.post("/orders/confirm", json={"order_no": sr_no, "items": [
            {"old_box_no": box, "start_cm": 0, "end_cm": 20},
            {"old_box_no": box, "start_cm": 15, "end_cm": 30}]})
        check("单笔重叠退单 -> 400", r.status_code == 400, r.text)
        body = r.json()
        check("回包键集合仍为 order_no/status/reason/conflict_item",
              set(body) == {"order_no", "status", "reason", "conflict_item"},
              str(body))
        check("回包内容为 rejected/conflict_item=2/原因含重叠",
              body.get("order_no") == sr_no and body.get("status") == "rejected"
              and body.get("conflict_item") == 2 and "重叠" in body.get("reason", ""),
              str(body))
        rows = ledger(c, sr_no)
        check("台账一条 rejected(item_count=2)",
              len(rows) == 1 and rows[0]["status"] == "rejected"
              and rows[0]["item_count"] == 2, str(rows))
        r = c.post("/orders/confirm", json={
            "order_no": sr_no,
            "items": [{"old_box_no": box, "start_cm": 0, "end_cm": 10}]})
        check("同号重提 -> 409", r.status_code == 409, f"{r.status_code}")

        # ---------- 场景 3：8 并发同号合法载荷 ----------
        print("\n[场景3] 8 并发同号、同合法载荷：恰 1 确认，其余 409")
        dup_no = f"DUP-{TS}"
        n = 8
        barrier = threading.Barrier(n)

        def burst(_):
            barrier.wait()
            return c.post("/orders/confirm", json={
                "order_no": dup_no,
                "items": [{"old_box_no": box, "start_cm": 10, "end_cm": 20}]},
                timeout=30)

        with ThreadPoolExecutor(max_workers=n) as pool:
            resp = list(pool.map(burst, range(n)))
        codes = sorted(r.status_code for r in resp)
        check("状态码分布 = 1×200 + 7×409",
              codes == [200] + [409] * (n - 1), str(codes))
        check("所有 409 均提示单号冲突",
              all("冲突" in r.json().get("detail", "")
                  for r in resp if r.status_code == 409))
        rows = ledger(c, dup_no)
        check("台账恰一条 confirmed",
              len(rows) == 1 and rows[0]["status"] == "confirmed", str(rows))
        q = c.get("/query", params={"old_box_no": box,
                                    "start_cm": 0, "end_cm": 100}).json()["rows"]
        consumed = [x for x in q if x["kind"] == "consumed"]
        check("实物仅耗用一次 [10,20)",
              len(consumed) == 1
              and (consumed[0]["old_start_cm"], consumed[0]["old_end_cm"]) == (10, 20),
              str([(x["order_no"], x["old_start_cm"], x["old_end_cm"])
                   for x in consumed]))

        # ---------- 场景 4：多轮 批量退单 vs 单笔确认 同号碰撞 ----------
        print(f"\n[场景4] {ROUNDS} 轮“批量退单 vs 单笔确认”同号并发碰撞")
        rc_box = f"RC{TS}"
        r = c.post("/boxes/register", json={
            "box_no": rc_box, "old_box_no": rc_box, "length_cm": 200})
        check("登记并发专用箱(200cm)", r.status_code == 201, r.text)

        dist = {"rejected": 0, "confirmed": 0}
        for rnd in range(ROUNDS):
            order = f"RC-{TS}-{rnd}"
            barrier = threading.Barrier(2)
            span = rnd * 12

            def batch_reject():
                barrier.wait()
                return c.post("/batch", json={"operations": [
                    {"type": "confirm_order", "confirm_order": {
                        "order_no": order,
                        "items": [{"old_box_no": rc_box,
                                   "start_cm": 150, "end_cm": 220}]}}]},
                    timeout=30)

            def single_confirm():
                barrier.wait()
                return c.post("/orders/confirm", json={
                    "order_no": order,
                    "items": [{"old_box_no": rc_box,
                               "start_cm": span, "end_cm": span + 6}]},
                    timeout=30)

            with ThreadPoolExecutor(max_workers=2) as pool:
                f_batch = pool.submit(batch_reject)
                f_single = pool.submit(single_confirm)
                rb = f_batch.result()
                rs = f_single.result()

            check(f"round {rnd}: 无 5xx",
                  rb.status_code < 500 and rs.status_code < 500,
                  f"batch={rb.status_code} single={rs.status_code}")
            bop = rb.json()["results"][0]
            rows = ledger(c, order)
            check(f"round {rnd} {order}: 台账恰一条终局", len(rows) == 1, str(rows))
            if len(rows) != 1:
                continue
            status = rows[0]["status"]
            dist[status] += 1
            if status == "rejected":
                check(f"round {rnd}: 退单结局 -> 批量回报退单且单笔 409",
                      bop["ok"] is False and bop.get("order_no") == order
                      and bool(bop.get("reason")) and rs.status_code == 409
                      and "冲突" in rs.json().get("detail", ""),
                      f"bop={bop} single={rs.status_code} {rs.text}")
            else:
                check(f"round {rnd}: 确认结局 -> 单笔 200 且批量报冲突",
                      rs.status_code == 200 and bop["ok"] is False
                      and "冲突" in bop.get("error", ""),
                      f"bop={bop} single={rs.status_code} {rs.text}")

        q = c.get("/query", params={"old_box_no": rc_box,
                                    "start_cm": 0, "end_cm": 200}).json()["rows"]
        check("并发箱总长度守恒 200cm",
              sum(x["length_cm"] for x in q) == 200,
              str(sum(x["length_cm"] for x in q)))
        consumed = [x for x in q if x["kind"] == "consumed"]
        check(f"耗用条数 == 单笔先赢轮数 {dist['confirmed']}",
              len(consumed) == dist["confirmed"],
              f"consumed={len(consumed)} dist={dist}")
        print(f"\n  碰撞结局分布：批量退单先登记 {dist['rejected']} 轮，"
              f"单笔确认先登记 {dist['confirmed']} 轮；全部轮次均无双重终局。")

    print(f"\n==== 自测结果：{passed} 通过，{failed} 失败 ====")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
