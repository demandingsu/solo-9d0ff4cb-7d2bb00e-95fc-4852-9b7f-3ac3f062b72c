"""功能自测：登记、换箱调头、查询、整单确认/退回、批处理。

用临时 SQLite 库 + FastAPI TestClient，不依赖外部服务。
"""
import os
import tempfile

import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def client(tmp_path, monkeypatch):
    db_path = tmp_path / "test.db"
    monkeypatch.setenv("CORE_DB_PATH", str(db_path))
    # 延迟导入，确保环境变量生效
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


# ---------- 基础登记与查询 ----------

def test_register_and_query_full_box(client):
    _register(client)
    r = client.get("/query", params={
        "old_box_no": "B1", "start_cm": 0, "end_cm": 100})
    assert r.status_code == 200
    rows = r.json()["rows"]
    assert len(rows) == 1
    assert rows[0]["kind"] == "intact"
    assert rows[0]["box_no"] == "B1"
    assert (rows[0]["cur_start_cm"], rows[0]["cur_end_cm"]) == (0, 100)
    assert rows[0]["orientation"] == "forward"


def test_duplicate_box_rejected(client):
    _register(client)
    r = client.post("/boxes/register", json={
        "box_no": "B1", "old_box_no": "X", "length_cm": 10})
    assert r.status_code == 409


def test_half_open_intervals_are_integer_cm(client):
    # 非整数 / 负坐标 / 反向区间均应 422
    r = client.post("/boxes/register", json={
        "box_no": "B9", "old_box_no": "B9", "length_cm": -3})
    assert r.status_code == 422
    r = client.post("/moves", json={
        "src_box_no": "B9", "start_cm": 10, "end_cm": 10,
        "new_box_no": "N1"})
    assert r.status_code == 422


# ---------- 换箱：同向 / 调头 / 余段位置照旧 ----------

def test_move_forward_keeps_remainders_in_place(client):
    _register(client)  # B1: [0,100)
    r = client.post("/moves", json={
        "src_box_no": "B1", "start_cm": 30, "end_cm": 60,
        "new_box_no": "B2", "reverse": False})
    assert r.status_code == 201, r.text
    body = r.json()
    # 搬走段位于新箱箱首
    assert body["moved"]["box_no"] == "B2"
    assert (body["moved"]["cur_start_cm"], body["moved"]["cur_end_cm"]) == (0, 30)
    assert (body["moved"]["old_start_cm"], body["moved"]["old_end_cm"]) == (30, 60)
    assert body["moved"]["orientation"] == "forward"
    # 原箱余段坐标照旧
    rem = {(x["cur_start_cm"], x["cur_end_cm"]): x for x in body["remainders"]}
    assert set(rem) == {(0, 30), (60, 100)}
    assert rem[(0, 30)]["old_start_cm"] == 0
    assert rem[(60, 100)]["old_start_cm"] == 60


def test_move_reverse_mirror_mapping(client):
    _register(client)  # B1 [0,100)，旧坐标==现坐标
    r = client.post("/moves", json={
        "src_box_no": "B1", "start_cm": 20, "end_cm": 50,
        "new_box_no": "R1", "reverse": True})
    assert r.status_code == 201, r.text
    moved = r.json()["moved"]
    assert moved["orientation"] == "reverse"
    assert moved["cur_start_cm"] == 0 and moved["cur_end_cm"] == 30
    # 旧坐标区间不变
    assert (moved["old_start_cm"], moved["old_end_cm"]) == (20, 50)

    # 调头后查询旧区间 [20,30)（实物首端）应落在现箱末端 [20,30)
    r = client.get("/query", params={
        "old_box_no": "B1", "start_cm": 20, "end_cm": 30})
    row = r.json()["rows"][0]
    assert row["box_no"] == "R1"
    assert (row["cur_start_cm"], row["cur_end_cm"]) == (20, 30)
    assert row["orientation"] == "reverse"

    # 旧区间 [40,50)（实物尾端）落在现箱首端 [0,10)
    r = client.get("/query", params={
        "old_box_no": "B1", "start_cm": 40, "end_cm": 50})
    row = r.json()["rows"][0]
    assert (row["cur_start_cm"], row["cur_end_cm"]) == (0, 10)


def test_move_requires_single_intact_segment(client):
    _register(client)
    # 先耗用中间一段，制造缺口
    client.post("/orders/confirm", json={
        "order_no": "O0", "items": [
            {"old_box_no": "B1", "start_cm": 40, "end_cm": 60}]})
    # 跨过缺口搬动 -> 拒绝
    r = client.post("/moves", json={
        "src_box_no": "B1", "start_cm": 30, "end_cm": 70,
        "new_box_no": "N2"})
    assert r.status_code == 400
    # 不存在的源箱 -> 404
    r = client.post("/moves", json={
        "src_box_no": "ZZ", "start_cm": 0, "end_cm": 1,
        "new_box_no": "N3"})
    assert r.status_code == 404


# ---------- 取样确认 ----------

def test_confirm_order_success_and_consumption_records(client):
    _register(client)
    r = client.post("/orders/confirm", json={
        "order_no": "O1",
        "items": [
            {"old_box_no": "B1", "start_cm": 10, "end_cm": 20},
            {"old_box_no": "B1", "start_cm": 70, "end_cm": 90},
        ]})
    assert r.status_code == 200, r.text
    items = r.json()["items"]
    assert items[0]["box_no"] == "B1"
    assert (items[0]["cur_start_cm"], items[0]["cur_end_cm"]) == (10, 20)
    assert (items[1]["cur_start_cm"], items[1]["cur_end_cm"]) == (70, 90)

    # 原段被拆成余段，缺口在查询中标 consumed
    r = client.get("/query", params={
        "old_box_no": "B1", "start_cm": 0, "end_cm": 100})
    rows = r.json()["rows"]
    kinds = [(x["kind"], x["old_start_cm"], x["old_end_cm"]) for x in rows]
    assert ("intact", 0, 10) in kinds
    assert ("consumed", 10, 20) in kinds
    assert ("intact", 20, 70) in kinds
    assert ("consumed", 70, 90) in kinds
    assert ("intact", 90, 100) in kinds
    consumed = [x for x in rows if x["kind"] == "consumed"]
    assert {x["order_no"] for x in consumed} == {"O1"}


def test_confirm_on_reversed_box_returns_mirrored_position(client):
    _register(client)
    client.post("/moves", json={
        "src_box_no": "B1", "start_cm": 0, "end_cm": 100,
        "new_box_no": "R1", "reverse": True})
    r = client.post("/orders/confirm", json={
        "order_no": "O2", "items": [
            {"old_box_no": "B1", "start_cm": 10, "end_cm": 25}]})
    assert r.status_code == 200, r.text
    item = r.json()["items"][0]
    # 调头：旧 [10,25) -> 现 [100-25, 100-10) = [75,90)
    assert item["box_no"] == "R1"
    assert (item["cur_start_cm"], item["cur_end_cm"]) == (75, 90)
    assert item["orientation"] == "reverse"


def test_reject_cross_box_item_rolls_back_whole_order(client):
    _register(client)
    # 把 [40,60) 搬到新箱 -> 旧箱 [0,40) 与 [60,100) 留在 B1，[40,60) 在 B2
    client.post("/moves", json={
        "src_box_no": "B1", "start_cm": 40, "end_cm": 60,
        "new_box_no": "B2", "reverse": False})

    r = client.post("/orders/confirm", json={
        "order_no": "O3",
        "items": [
            {"old_box_no": "B1", "start_cm": 0, "end_cm": 10},   # B1 可切
            {"old_box_no": "B1", "start_cm": 30, "end_cm": 70},  # 跨 B1/B2，必退
        ]})
    assert r.status_code == 400
    body = r.json()
    assert body["status"] == "rejected"
    assert body["conflict_item"] == 2

    # 原记录照旧：第一项也不得被耗用
    r = client.get("/query", params={
        "old_box_no": "B1", "start_cm": 0, "end_cm": 100})
    assert all(x["kind"] == "intact" for x in r.json()["rows"])

    # 台账留 rejected
    boxes = client.get("/boxes").json()
    b1 = next(b for b in boxes if b["box_no"] == "B1")
    assert len(b1["segments"]) == 2  # 仍是换箱后的两段，未再拆分


def test_reject_overlapping_items(client):
    _register(client, length=50)
    r = client.post("/orders/confirm", json={
        "order_no": "O4",
        "items": [
            {"old_box_no": "B1", "start_cm": 0, "end_cm": 20},
            {"old_box_no": "B1", "start_cm": 15, "end_cm": 30},  # [15,20) 重叠
        ]})
    assert r.status_code == 400
    assert r.json()["status"] == "rejected"
    # 半开区间首尾相接不算重叠 -> 应成功
    r = client.post("/orders/confirm", json={
        "order_no": "O5",
        "items": [
            {"old_box_no": "B1", "start_cm": 0, "end_cm": 20},
            {"old_box_no": "B1", "start_cm": 20, "end_cm": 30},
        ]})
    assert r.status_code == 200, r.text


def test_double_reverse_restores_forward(client):
    """连续两次调头：朝向恢复 forward，坐标映射还原。"""
    _register(client)  # B1 [0,100)
    client.post("/moves", json={
        "src_box_no": "B1", "start_cm": 0, "end_cm": 100,
        "new_box_no": "R1", "reverse": True})
    client.post("/moves", json={
        "src_box_no": "R1", "start_cm": 0, "end_cm": 100,
        "new_box_no": "R2", "reverse": True})
    r = client.get("/query", params={
        "old_box_no": "B1", "start_cm": 10, "end_cm": 20})
    row = r.json()["rows"][0]
    assert row["box_no"] == "R2"
    assert row["orientation"] == "forward"
    assert (row["cur_start_cm"], row["cur_end_cm"]) == (10, 20)


def test_consume_middle_of_reversed_segment(client):
    """从调头段中间耗用：余段朝向不变，镜像坐标正确且总长度守恒。"""
    _register(client)
    client.post("/moves", json={
        "src_box_no": "B1", "start_cm": 0, "end_cm": 100,
        "new_box_no": "R1", "reverse": True})
    r = client.post("/orders/confirm", json={
        "order_no": "OR", "items": [
            {"old_box_no": "B1", "start_cm": 45, "end_cm": 55}]})
    assert r.status_code == 200, r.text
    item = r.json()["items"][0]
    # 旧 [45,55)（长10）调头后位于现箱 [45,55)（镜像后数值相同）
    assert (item["cur_start_cm"], item["cur_end_cm"]) == (45, 55)

    boxes = {b["box_no"]: b for b in client.get("/boxes").json()}
    segs = boxes["R1"]["segments"]
    # 两个余段：现箱 [0,45) 与 [55,100)，均保持 reverse
    assert all(s["orientation"] == "reverse" for s in segs)
    cur = sorted((s["cur_start_cm"], s["cur_end_cm"]) for s in segs)
    assert cur == [(0, 45), (55, 100)]
    olds = sorted((s["old_start_cm"], s["old_end_cm"]) for s in segs)
    assert olds == [(0, 45), (55, 100)]
    # 全区间总长度守恒
    rows = client.get("/query", params={
        "old_box_no": "B1", "start_cm": 0, "end_cm": 100}).json()["rows"]
    assert sum(x["length_cm"] for x in rows) == 100


def test_consumed_span_cannot_be_sampled_again(client):
    _register(client)
    payload = {"order_no": "O6", "items": [
        {"old_box_no": "B1", "start_cm": 10, "end_cm": 20}]}
    assert client.post("/orders/confirm", json=payload).status_code == 200
    # 重复单号
    r = client.post("/orders/confirm", json=payload)
    assert r.status_code == 409
    # 再次切同一实物（部分压住已耗用区）
    r = client.post("/orders/confirm", json={
        "order_no": "O7", "items": [
            {"old_box_no": "B1", "start_cm": 15, "end_cm": 25}]})
    assert r.status_code == 400
    assert r.json()["status"] == "rejected"


# ---------- 批处理：与逐笔办理一致 ----------

def test_batch_mixed_operations_equivalent_to_sequential(client):
    r = client.post("/batch", json={"operations": [
        {"type": "register", "register": {
            "box_no": "B1", "old_box_no": "B1", "length_cm": 100}},
        {"type": "move", "move": {
            "src_box_no": "B1", "start_cm": 40, "end_cm": 60,
            "new_box_no": "B2", "reverse": True}},
        {"type": "confirm_order", "confirm_order": {
            "order_no": "OB1", "items": [
                {"old_box_no": "B1", "start_cm": 0, "end_cm": 10}]}},
    ]})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["failed_at"] is None
    assert all(x["ok"] for x in body["results"])

    # 逐笔核对库内状态
    boxes = {b["box_no"]: b for b in client.get("/boxes").json()}
    assert "B2" in boxes
    b2_seg = boxes["B2"]["segments"][0]
    assert b2_seg["orientation"] == "reverse"
    assert (b2_seg["old_start_cm"], b2_seg["old_end_cm"]) == (40, 60)
    # 取样已耗用
    rows = client.get("/query", params={
        "old_box_no": "B1", "start_cm": 0, "end_cm": 100}).json()["rows"]
    assert any(x["kind"] == "consumed" and x["order_no"] == "OB1" for x in rows)


def test_batch_failure_keeps_prior_ops_and_stops(client):
    r = client.post("/batch", json={"operations": [
        {"type": "register", "register": {
            "box_no": "B1", "old_box_no": "B1", "length_cm": 100}},
        {"type": "move", "move": {
            "src_box_no": "B1", "start_cm": 30, "end_cm": 70,
            "new_box_no": "B2", "reverse": False}},
        {"type": "confirm_order", "confirm_order": {
            "order_no": "OB2", "items": [
                # 跨 B1/B2 的连续旧区间，必退
                {"old_box_no": "B1", "start_cm": 20, "end_cm": 80}]}},
        {"type": "register", "register": {
            "box_no": "B3", "old_box_no": "B3", "length_cm": 5}},  # 不应执行
    ]})
    body = r.json()
    assert body["failed_at"] == 2
    assert body["results"][0]["ok"] and body["results"][1]["ok"]
    assert not body["results"][2]["ok"]
    assert len(body["results"]) == 3  # 失败笔之后停止

    boxes = {b["box_no"]: b for b in client.get("/boxes").json()}
    assert set(boxes) == {"B1", "B2"}  # B3 未创建；前两笔生效
    # 退回的取样单未耗用任何实物
    rows = client.get("/query", params={
        "old_box_no": "B1", "start_cm": 0, "end_cm": 100}).json()["rows"]
    assert all(x["kind"] == "intact" for x in rows)
