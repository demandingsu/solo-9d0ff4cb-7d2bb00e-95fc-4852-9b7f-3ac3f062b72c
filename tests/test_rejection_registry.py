"""退单登记修复的回归自测。

覆盖任务报告的两个缺陷：
1. 批量中某张取样单被业务退回后，orders 台账没有 rejected 记录，
   原单号还能再走单笔确认成功；
2. 同号重提 / 并发办理时可能一笔退单、另一笔确认成功，台账出现两种终局。

测试分两层：
- TestClient 层：批量退单留痕、前序笔保留、后续停止、同号重提 409、
  退单回包格式不变、批量按前序操作后的状态判断本单；
- 真实 uvicorn + 多线程层：同一单号并发提交（有效 / 无效载荷、
  批量与单笔碰撞），断言台账恰一条终局记录、其余提交均报单号冲突。
"""
import os
import socket
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

REPO_ROOT = Path(__file__).resolve().parents[1]


# ---------- TestClient 层 ----------

@pytest.fixture()
def client(tmp_path, monkeypatch):
    db_path = tmp_path / "reject.db"
    monkeypatch.setenv("CORE_DB_PATH", str(db_path))
    from app.core.db import init_db
    from app.main import app

    init_db(str(db_path))
    with TestClient(app) as c:
        yield c


def _register(client, box_no="B1", old_box_no="B1", length=100):
    r = client.post("/boxes/register", json={
        "box_no": box_no, "old_box_no": old_box_no, "length_cm": length})
    assert r.status_code == 201, r.text
    return r.json()


def _ledger(client, order_no):
    rows = client.get("/orders").json()
    return [r for r in rows if r["order_no"] == order_no]


def test_batch_rejection_is_recorded_and_same_number_locked(client):
    """批量退单必须登记单号/项数/原因；前序箱位变更保留、后续停止；
    退单后原单号再提（即使载荷合法）一律 409 单号冲突。"""
    _register(client)  # B1 [0,100)

    r = client.post("/batch", json={"operations": [
        # 前序笔：把 [30,70) 搬到 B2（办成的箱位变更，必须保留）
        {"type": "move", "move": {
            "src_box_no": "B1", "start_cm": 30, "end_cm": 70,
            "new_box_no": "B2", "reverse": False}},
        # 退单笔：第 1 项在 B1 可切，第 2 项 [20,80) 跨 B1/B2 必退
        {"type": "confirm_order", "confirm_order": {
            "order_no": "BR-BATCH-1",
            "items": [
                {"old_box_no": "B1", "start_cm": 0, "end_cm": 10},
                {"old_box_no": "B1", "start_cm": 20, "end_cm": 80},
            ]}},
        # 后续笔：不应执行
        {"type": "register", "register": {
            "box_no": "B3", "old_box_no": "B3", "length_cm": 5}},
    ]})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["failed_at"] == 1
    assert body["executed"] == 2
    assert len(body["results"]) == 2
    assert body["results"][0]["ok"] is True
    rej = body["results"][1]
    assert rej["ok"] is False
    # 批量回报携带结构化退单信息（旧字段 error 仍在）
    assert rej["order_no"] == "BR-BATCH-1"
    assert rej["item_count"] == 2
    assert rej["conflict_item"] == 2
    assert rej["reason"] and "第 2 项" in rej["reason"]
    assert rej["error"] == rej["reason"]

    # 台账：恰一条 rejected，单号/项数/原因齐全
    rows = _ledger(client, "BR-BATCH-1")
    assert len(rows) == 1
    assert rows[0]["status"] == "rejected"
    assert rows[0]["item_count"] == 2
    assert rows[0]["reason"] and "第 2 项" in rows[0]["reason"]

    # 前序笔的箱位变更保留：B1 余段 [0,30)/[70,100)，B2 持有 [30,70)
    boxes = {b["box_no"]: b for b in client.get("/boxes").json()}
    assert set(boxes) == {"B1", "B2"}  # B3 未执行
    b1_cur = sorted((s["cur_start_cm"], s["cur_end_cm"])
                    for s in boxes["B1"]["segments"])
    assert b1_cur == [(0, 30), (70, 100)]
    b2 = boxes["B2"]["segments"]
    assert len(b2) == 1 and (b2[0]["cur_start_cm"], b2[0]["cur_end_cm"]) == (0, 40)

    # 退单笔自身未耗用任何实物：旧箱全程仍为 intact（B2 段是搬移不是耗用）
    q = client.get("/query", params={"old_box_no": "B1",
                                     "start_cm": 0, "end_cm": 100}).json()
    assert all(row["kind"] == "intact" for row in q["rows"])
    assert client.get("/query", params={
        "old_box_no": "B1", "start_cm": 0, "end_cm": 100}).json()["rows"] \
        and not [r for r in q["rows"] if r["kind"] == "consumed"]

    # 原单号拿去单笔确认（换成完全合法的载荷）-> 409 单号冲突
    r2 = client.post("/orders/confirm", json={
        "order_no": "BR-BATCH-1",
        "items": [{"old_box_no": "B1", "start_cm": 0, "end_cm": 5}]})
    assert r2.status_code == 409, r2.text
    assert "冲突" in r2.json()["detail"]

    # 同号再走批量 -> 该笔冲突、批量仍 200 且停止；台账不新增
    r3 = client.post("/batch", json={"operations": [
        {"type": "confirm_order", "confirm_order": {
            "order_no": "BR-BATCH-1",
            "items": [{"old_box_no": "B1", "start_cm": 0, "end_cm": 5}]}},
        {"type": "register", "register": {
            "box_no": "B4", "old_box_no": "B4", "length_cm": 1}}]})
    assert r3.status_code == 200
    b3 = r3.json()
    assert b3["failed_at"] == 0
    assert b3["results"][0]["ok"] is False
    assert "冲突" in b3["results"][0]["error"]
    assert len(b3["results"]) == 1  # 后续 register 未执行
    assert set(b for b in [x["box_no"] for x in client.get("/boxes").json()]) \
        == {"B1", "B2"}
    assert len(_ledger(client, "BR-BATCH-1")) == 1


def test_single_rejection_keeps_legacy_body_and_locks_number(client):
    """单笔退单回包格式不变；台账留 rejected；同号重提 409。"""
    _register(client, length=50)
    payload = {"order_no": "O-RJ", "items": [
        {"old_box_no": "B1", "start_cm": 0, "end_cm": 20},
        {"old_box_no": "B1", "start_cm": 15, "end_cm": 30}]}
    r = client.post("/orders/confirm", json=payload)
    assert r.status_code == 400
    body = r.json()
    # 沿用既有结构化回包格式（键集合不变）
    assert set(body) == {"order_no", "status", "reason", "conflict_item"}
    assert body == {
        "order_no": "O-RJ", "status": "rejected",
        "reason": body["reason"], "conflict_item": 2}
    assert "重叠" in body["reason"]

    rows = _ledger(client, "O-RJ")
    assert len(rows) == 1 and rows[0]["status"] == "rejected"
    assert rows[0]["item_count"] == 2 and rows[0]["reason"]

    # 同号重提（即使修正为合法区间）-> 409
    r2 = client.post("/orders/confirm", json={
        "order_no": "O-RJ",
        "items": [{"old_box_no": "B1", "start_cm": 0, "end_cm": 10}]})
    assert r2.status_code == 409
    assert len(_ledger(client, "O-RJ")) == 1
    # 被退的重叠单没有留下耗用
    q = client.get("/query", params={"old_box_no": "B1",
                                     "start_cm": 0, "end_cm": 50}).json()
    assert all(row["kind"] == "intact" for row in q["rows"])


def test_batch_order_judged_on_state_after_preceding_operations(client):
    """批内本单必须按前序操作办完后的箱位/耗用判断：
    前序确认制造缺口后，压住缺口的后单退单并登记；
    前序调头换箱后，后单回报新箱坐标。"""
    # 情形一：前序耗用 [10,20)，后单 [15,25) 压住已耗用缺口 -> 退单
    r = client.post("/batch", json={"operations": [
        {"type": "register", "register": {
            "box_no": "B1", "old_box_no": "B1", "length_cm": 100}},
        {"type": "confirm_order", "confirm_order": {
            "order_no": "O-PRE", "items": [
                {"old_box_no": "B1", "start_cm": 10, "end_cm": 20}]}},
        {"type": "confirm_order", "confirm_order": {
            "order_no": "O-GAP", "items": [
                {"old_box_no": "B1", "start_cm": 15, "end_cm": 25}]}},
        {"type": "register", "register": {
            "box_no": "B9", "old_box_no": "B9", "length_cm": 1}},
    ]})
    body = r.json()
    assert body["failed_at"] == 2
    assert body["results"][1]["ok"] is True  # O-PRE 前序确认办成
    gap = body["results"][2]
    assert gap["ok"] is False and gap["order_no"] == "O-GAP"
    assert gap["item_count"] == 1 and gap["conflict_item"] == 1
    assert "已耗用" in gap["reason"] or "连续切取" in gap["reason"]

    ledger = {x["order_no"]: x for x in client.get("/orders").json()}
    assert ledger["O-PRE"]["status"] == "confirmed"
    assert ledger["O-PRE"]["item_count"] == 1
    assert ledger["O-GAP"]["status"] == "rejected"
    assert ledger["O-GAP"]["reason"]
    assert "B9" not in {b["box_no"] for b in client.get("/boxes").json()}
    consumed = [x for x in client.get("/query", params={
        "old_box_no": "B1", "start_cm": 0, "end_cm": 100}).json()["rows"]
        if x["kind"] == "consumed"]
    assert [(c["order_no"], c["old_start_cm"], c["old_end_cm"])
            for c in consumed] == [("O-PRE", 10, 20)]

    # 情形二：前序整箱调头搬到 R1，后单按办完后的箱位映射回报
    r = client.post("/batch", json={"operations": [
        {"type": "register", "register": {
            "box_no": "B2", "old_box_no": "B2", "length_cm": 100}},
        {"type": "move", "move": {
            "src_box_no": "B2", "start_cm": 0, "end_cm": 100,
            "new_box_no": "R1", "reverse": True}},
        {"type": "confirm_order", "confirm_order": {
            "order_no": "O-AFTER-MOVE", "items": [
                {"old_box_no": "B2", "start_cm": 10, "end_cm": 25}]}},
    ]})
    body = r.json()
    assert body["failed_at"] is None, body
    item = body["results"][2]["result"]["items"][0]
    assert item["box_no"] == "R1"
    assert (item["cur_start_cm"], item["cur_end_cm"]) == (75, 90)
    assert item["orientation"] == "reverse"
    assert client.get("/orders").json() and any(
        o["order_no"] == "O-AFTER-MOVE" and o["status"] == "confirmed"
        for o in client.get("/orders").json())


def test_batch_internal_duplicate_order_number_conflicts(client):
    """同一批内两张单同号：第一张终局，第二张报冲突并停止。"""
    _register(client)
    r = client.post("/batch", json={"operations": [
        {"type": "confirm_order", "confirm_order": {
            "order_no": "SAME-IN-BATCH",
            "items": [{"old_box_no": "B1", "start_cm": 0, "end_cm": 10}]}},
        {"type": "confirm_order", "confirm_order": {
            "order_no": "SAME-IN-BATCH",
            "items": [{"old_box_no": "B1", "start_cm": 20, "end_cm": 30}]}},
    ]})
    body = r.json()
    assert body["failed_at"] == 1
    assert body["results"][0]["ok"] is True
    assert body["results"][1]["ok"] is False
    assert "冲突" in body["results"][1]["error"]
    rows = _ledger(client, "SAME-IN-BATCH")
    assert len(rows) == 1 and rows[0]["status"] == "confirmed"


# ---------- 真实 uvicorn 并发层 ----------

def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    db_dir = tmp_path_factory.mktemp("reject-conc")
    db_path = db_dir / "reject_conc.db"
    port = _free_port()
    env = os.environ.copy()
    env["CORE_DB_PATH"] = str(db_path)
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app",
         "--host", "127.0.0.1", "--port", str(port), "--log-level", "warning"],
        cwd=str(REPO_ROOT), env=env,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    base = f"http://127.0.0.1:{port}"
    deadline = time.time() + 25
    while time.time() < deadline:
        try:
            if httpx.get(base + "/healthz", timeout=1).status_code == 200:
                break
        except httpx.TransportError:
            time.sleep(0.2)
    else:
        proc.terminate()
        out = proc.stdout.read() if proc.stdout else ""
        pytest.fail(f"server did not start:\n{out}")
    yield base
    proc.terminate()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()


@pytest.fixture()
def fresh_box(server):
    box = "D" + str(time.time_ns())[-8:]
    r = httpx.post(server + "/boxes/register", json={
        "box_no": box, "old_box_no": box, "length_cm": 100}, timeout=10)
    assert r.status_code == 201, r.text
    return box


def _ledger_http(server, order_no):
    return [o for o in httpx.get(server + "/orders", timeout=10).json()
            if o["order_no"] == order_no]


def test_concurrent_same_number_valid_payload_one_confirms_rest_conflict(
        server, fresh_box):
    """8 个并发同号、同合法载荷：恰 1 笔 200 确认，其余全部 409 冲突，
    台账恰一条 confirmed。"""
    box = fresh_box
    order_no = f"{box}-DUP-OK"
    n = 8
    barrier = threading.Barrier(n)

    def submit(_):
        barrier.wait()
        return httpx.post(server + "/orders/confirm", json={
            "order_no": order_no,
            "items": [{"old_box_no": box, "start_cm": 10, "end_cm": 20}]},
            timeout=20)

    with ThreadPoolExecutor(max_workers=n) as pool:
        responses = list(pool.map(submit, range(n)))

    codes = sorted(r.status_code for r in responses)
    assert codes.count(200) == 1, [(r.status_code, r.text) for r in responses]
    assert codes.count(409) == n - 1, [(r.status_code, r.text) for r in responses]
    assert all("冲突" in r.json()["detail"]
               for r in responses if r.status_code == 409)
    rows = _ledger_http(server, order_no)
    assert len(rows) == 1
    assert rows[0]["status"] == "confirmed" and rows[0]["item_count"] == 1
    # 实物只耗用一次 10cm
    rows_q = httpx.get(server + "/query", params={
        "old_box_no": box, "start_cm": 0, "end_cm": 100}, timeout=10).json()["rows"]
    consumed = [r for r in rows_q if r["kind"] == "consumed"]
    assert len(consumed) == 1 and (consumed[0]["old_start_cm"],
                                  consumed[0]["old_end_cm"]) == (10, 20)


def test_concurrent_same_number_invalid_payload_one_rejects_rest_conflict(
        server, fresh_box):
    """8 个并发同号、同必退载荷（区间超出整箱）：恰 1 笔 400 退单并登记，
    其余全部 409 冲突；台账恰一条 rejected（单号/项数/原因齐全）。"""
    box = fresh_box
    order_no = f"{box}-DUP-BAD"
    n = 8
    barrier = threading.Barrier(n)

    def submit(_):
        barrier.wait()
        return httpx.post(server + "/orders/confirm", json={
            "order_no": order_no,
            "items": [{"old_box_no": box, "start_cm": 90, "end_cm": 110}]},
            timeout=20)

    with ThreadPoolExecutor(max_workers=n) as pool:
        responses = list(pool.map(submit, range(n)))

    codes = sorted(r.status_code for r in responses)
    assert codes.count(400) == 1, [(r.status_code, r.text) for r in responses]
    assert codes.count(409) == n - 1, [(r.status_code, r.text) for r in responses]
    rejected = [r for r in responses if r.status_code == 400][0]
    body = rejected.json()
    assert body["status"] == "rejected" and body["order_no"] == order_no
    assert body["conflict_item"] == 1 and body["reason"]
    rows = _ledger_http(server, order_no)
    assert len(rows) == 1
    assert rows[0]["status"] == "rejected"
    assert rows[0]["item_count"] == 1 and rows[0]["reason"]
    # 退单未耗用
    rows_q = httpx.get(server + "/query", params={
        "old_box_no": box, "start_cm": 0, "end_cm": 100}, timeout=10).json()["rows"]
    assert all(r["kind"] == "intact" for r in rows_q)


def test_concurrent_batch_vs_single_same_number_has_one_terminal_record(
        server, fresh_box):
    """复现报告场景：批量里该单号被退的同时，单笔拿同号（合法载荷）并发提交。
    无论谁先拿到写锁，台账只有一条终局，另一方报冲突，绝不出现
    “一笔退单 + 另一笔确认成功”的双终局。"""
    box = fresh_box
    order_no = f"{box}-MIX"
    barrier = threading.Barrier(2)

    def batch_reject():
        barrier.wait()
        return httpx.post(server + "/batch", json={"operations": [
            {"type": "confirm_order", "confirm_order": {
                "order_no": order_no,
                "items": [{"old_box_no": box, "start_cm": 90, "end_cm": 110}]}}]},
            timeout=20)

    def single_confirm():
        barrier.wait()
        return httpx.post(server + "/orders/confirm", json={
            "order_no": order_no,
            "items": [{"old_box_no": box, "start_cm": 0, "end_cm": 10}]},
            timeout=20)

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_batch = pool.submit(batch_reject)
        f_single = pool.submit(single_confirm)
        rb, rs = f_batch.result(), f_single.result()

    assert rb.status_code == 200 and rs.status_code < 500
    brows = rb.json()["results"]
    assert len(brows) == 1
    bop = brows[0]
    rows = _ledger_http(server, order_no)
    assert len(rows) == 1, [o for o in httpx.get(server + "/orders").json()]
    ledger = rows[0]

    if ledger["status"] == "rejected":
        # 批量先办理退单并登记 -> 单笔必须 409
        assert bop["ok"] is False and bop["order_no"] == order_no
        assert bop["item_count"] == 1 and bop["reason"]
        assert rs.status_code == 409 and "冲突" in rs.json()["detail"]
    else:
        # 单笔先确认 -> 批量同号撞冲突，该笔 ok=false 且 error 为单号冲突
        assert ledger["status"] == "confirmed"
        assert rs.status_code == 200
        assert bop["ok"] is False and "冲突" in bop["error"]
        assert bop["order_no"] == order_no
    # 两种结局下实物状态都自洽：要么未耗用（退单），要么恰好耗用 [0,10)
    q = httpx.get(server + "/query", params={
        "old_box_no": box, "start_cm": 0, "end_cm": 100}, timeout=10).json()["rows"]
    consumed = [r for r in q if r["kind"] == "consumed"]
    if ledger["status"] == "rejected":
        assert consumed == []
    else:
        assert len(consumed) == 1 and (consumed[0]["old_start_cm"],
                                      consumed[0]["old_end_cm"]) == (0, 10)
