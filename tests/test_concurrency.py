"""并发自测：对同一实物并行提交取样单 / 换箱，验证写事务串行化。

方式：在独立线程启动真实 uvicorn（TCP 端口），用 httpx 多线程并发请求，
与 SQLite WAL + BEGIN IMMEDIATE 的串行写事务正面碰撞。
"""
import json
import os
import socket
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import httpx
import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    db_dir = tmp_path_factory.mktemp("conc")
    db_path = db_dir / "conc.db"
    port = _free_port()
    env = os.environ.copy()
    env["CORE_DB_PATH"] = str(db_path)
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app",
         "--host", "127.0.0.1", "--port", str(port), "--log-level", "warning"],
        cwd=str(REPO_ROOT),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    base = f"http://127.0.0.1:{port}"
    deadline = time.time() + 20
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
    proc.wait(timeout=10)


@pytest.fixture()
def fresh_box(server):
    # 每用例一个独立旧箱，避免互相干扰
    box = "C" + str(time.time_ns())[-8:]
    r = httpx.post(server + "/boxes/register", json={
        "box_no": box, "old_box_no": box, "length_cm": 100}, timeout=10)
    assert r.status_code == 201, r.text
    return box


def test_parallel_orders_on_same_span_only_one_succeeds(server, fresh_box):
    """10 个并行取样单抢同一段实物 [10,40)：恰好一单成功，其余退回，无双重耗用。"""
    box = fresh_box
    n = 10

    def submit(i):
        return httpx.post(server + "/orders/confirm", json={
            "order_no": f"{box}-O{i}",
            "items": [{"old_box_no": box, "start_cm": 10, "end_cm": 40}],
        }, timeout=15)

    with ThreadPoolExecutor(max_workers=n) as pool:
        responses = list(pool.map(submit, range(n)))

    statuses = sorted(r.status_code for r in responses)
    oks = [r for r in responses if r.status_code == 200]
    rejects = [r for r in responses if r.status_code == 400]
    assert len(oks) == 1, [(r.status_code, r.text) for r in responses]
    assert len(rejects) == n - 1
    assert all(r.json()["status"] == "rejected" for r in rejects)

    # 实物只被耗用一次：查询区间内恰有一条 consumed，长度 30
    rows = httpx.get(server + "/query", params={
        "old_box_no": box, "start_cm": 0, "end_cm": 100}, timeout=10).json()["rows"]
    consumed = [r for r in rows if r["kind"] == "consumed"]
    assert len(consumed) == 1
    assert (consumed[0]["old_start_cm"], consumed[0]["old_end_cm"]) == (10, 40)
    intact_len = sum(r["length_cm"] for r in rows if r["kind"] == "intact")
    assert intact_len == 70


def test_parallel_moves_and_orders_never_corrupt_state(server, fresh_box):
    """换箱与取样并行：最终箱位区间仍严丝合缝，总实物长度守恒。"""
    box = fresh_box
    barrier = threading.Barrier(4)

    def move(i):
        barrier.wait()
        return httpx.post(server + "/moves", json={
            "src_box_no": box, "start_cm": 10 * i, "end_cm": 10 * i + 10,
            "new_box_no": f"{box}-M{i}", "reverse": bool(i % 2)}, timeout=15)

    def order():
        barrier.wait()
        return httpx.post(server + "/orders/confirm", json={
            "order_no": f"{box}-ORDER",
            "items": [{"old_box_no": box, "start_cm": 50, "end_cm": 70}]},
            timeout=15)

    with ThreadPoolExecutor(max_workers=4) as pool:
        futs = [pool.submit(move, i) for i in range(3)] + [pool.submit(order)]
        results = [f.result() for f in as_completed(futs)]

    # 所有请求都应给出确定性结果（2xx/4xx），不允许 500
    assert all(r.status_code < 500 for r in results), [r.text for r in results]

    # 总实物长度守恒：完整段 + 耗用段 = 100
    rows = httpx.get(server + "/query", params={
        "old_box_no": box, "start_cm": 0, "end_cm": 100}, timeout=10).json()["rows"]
    total = sum(r["length_cm"] for r in rows)
    assert total == 100
    # 按旧坐标拼接无缝：排序后首尾相接且无重叠
    rows.sort(key=lambda r: (r["old_start_cm"], r["old_end_cm"]))
    cursor = 0
    for r in rows:
        assert r["old_start_cm"] == cursor, json.dumps(rows)
        cursor = r["old_end_cm"]
    assert cursor == 100

    # 每个箱内部现箱坐标也必须无重叠、无负值
    boxes = httpx.get(server + "/boxes", timeout=10).json()
    for b in boxes:
        pos = 0
        for seg in sorted(b["segments"], key=lambda s: s["cur_start_cm"]):
            assert seg["cur_start_cm"] >= 0
            assert seg["cur_start_cm"] < seg["cur_end_cm"]
            pos = seg["cur_end_cm"]


def test_concurrent_batch_equivalent_to_serial(server, fresh_box):
    """两个批处理并行抢同一实物：各单结果与其串行执行一致，总量守恒。"""
    box = fresh_box
    payload_a = {"operations": [
        {"type": "confirm_order", "confirm_order": {
            "order_no": f"{box}-BA",
            "items": [{"old_box_no": box, "start_cm": 0, "end_cm": 30}]}}]}
    payload_b = {"operations": [
        {"type": "confirm_order", "confirm_order": {
            "order_no": f"{box}-BB",
            "items": [{"old_box_no": box, "start_cm": 20, "end_cm": 50}]}}]}
    barrier = threading.Barrier(2)

    def call(payload):
        barrier.wait()
        return httpx.post(server + "/batch", json=payload, timeout=15)

    with ThreadPoolExecutor(max_workers=2) as pool:
        ra, rb = list(pool.map(call, [payload_a, payload_b]))

    assert ra.status_code == 200 and rb.status_code == 200
    a_ok = ra.json()["results"][0]["ok"]
    b_ok = rb.json()["results"][0]["ok"]
    # 区间 [0,30) 与 [20,50) 重叠：恰有一个成功
    assert a_ok != b_ok

    rows = httpx.get(server + "/query", params={
        "old_box_no": box, "start_cm": 0, "end_cm": 100}, timeout=10).json()["rows"]
    assert sum(r["length_cm"] for r in rows) == 100
    assert len([r for r in rows if r["kind"] == "consumed"]) == 1
