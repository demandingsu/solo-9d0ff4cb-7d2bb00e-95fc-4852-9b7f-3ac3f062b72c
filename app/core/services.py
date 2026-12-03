"""岩芯箱位与取样业务逻辑。

坐标约定
========
箱内位置为整数厘米的半开区间 ``[start, end)``。每一段同时携带两套坐标：

- 旧箱坐标（old_start/old_end）：按旧箱标签的原始顺序，永远不变；
- 现箱坐标（cur_start/cur_end）：在当前箱内的位置。

朝向 orientation 描述实物与旧箱顺序的关系：

- forward（同向）：旧坐标 x 对应现坐标 ``x - old_start + cur_start``；
- reverse（调头）：镜像映射，旧坐标 x 对应现坐标
  ``cur_end - (x - old_start)``；旧区间 [a, b) 映射到现区间
  ``[cur_end-(b-old_start), cur_end-(a-old_start))``。

所有写函数假定调用方已开启写事务（见 main._tx / db.write_tx，
批处理则在外层事务内使用 SAVEPOINT）。
"""
from __future__ import annotations

import sqlite3
from typing import List, Optional, Tuple

from . import schemas


class DomainError(Exception):
    """业务规则错误（HTTP 400/404/409，由路由层按子类映射）。"""


class NotFound(DomainError):
    """引用的箱/段不存在（HTTP 404）。"""


class Conflict(DomainError):
    """编号冲突等（HTTP 409）。"""


class OrderRejected(DomainError):
    """取样单整单退回（HTTP 422 语义，业务上保留 400 + 结构化原因）。"""

    def __init__(self, reason: str, conflict_item: Optional[int] = None):
        super().__init__(reason)
        self.reason = reason
        self.conflict_item = conflict_item


# ---------- 区间与坐标映射 ----------

def overlaps(a0: int, a1: int, b0: int, b1: int) -> bool:
    """半开区间是否有实物重叠（首尾相接不算重叠）。"""
    return a0 < b1 and b0 < a1


def map_old_to_cur(seg: sqlite3.Row, old_a: int, old_b: int) -> Tuple[int, int]:
    """把段内的旧箱子区间 [old_a, old_b) 映射为现箱坐标。"""
    if not (seg["old_start_cm"] <= old_a < old_b <= seg["old_end_cm"]):
        raise DomainError("内部错误：子区间不在段范围内")
    if seg["orientation"] == "forward":
        d = old_a - seg["old_start_cm"]
        length = old_b - old_a
        return seg["cur_start_cm"] + d, seg["cur_start_cm"] + d + length
    # reverse：镜像
    cur_a = seg["cur_end_cm"] - (old_b - seg["old_start_cm"])
    cur_b = seg["cur_end_cm"] - (old_a - seg["old_start_cm"])
    return cur_a, cur_b


def map_cur_to_old(seg: sqlite3.Row, cur_a: int, cur_b: int) -> Tuple[int, int]:
    """把段内的现箱子区间 [cur_a, cur_b) 映射回旧箱坐标。"""
    if not (seg["cur_start_cm"] <= cur_a < cur_b <= seg["cur_end_cm"]):
        raise DomainError("内部错误：子区间不在段范围内")
    if seg["orientation"] == "forward":
        d = cur_a - seg["cur_start_cm"]
        length = cur_b - cur_a
        return seg["old_start_cm"] + d, seg["old_start_cm"] + d + length
    # reverse：镜像
    old_a = seg["old_end_cm"] - (cur_b - seg["cur_start_cm"])
    old_b = seg["old_end_cm"] - (cur_a - seg["cur_start_cm"])
    return old_a, old_b


def _segment_out(r: sqlite3.Row) -> dict:
    return {
        "box_no": r["box_no"],
        "cur_start_cm": r["cur_start_cm"],
        "cur_end_cm": r["cur_end_cm"],
        "old_box_no": r["old_box_no"],
        "old_start_cm": r["old_start_cm"],
        "old_end_cm": r["old_end_cm"],
        "orientation": r["orientation"],
        "length_cm": r["cur_end_cm"] - r["cur_start_cm"],
    }


# ---------- 登记整箱 ----------

def register_box(conn: sqlite3.Connection, payload: schemas.BoxRegisterIn) -> dict:
    if conn.execute(
        "SELECT 1 FROM boxes WHERE box_no=? OR old_box_no=?",
        (payload.box_no, payload.old_box_no),
    ).fetchone() is not None:
        raise Conflict(
            f"箱号 {payload.box_no} 已存在，或旧箱标签 {payload.old_box_no} 已登记过"
        )
    conn.execute(
        "INSERT INTO boxes(box_no, old_box_no) VALUES(?, ?)",
        (payload.box_no, payload.old_box_no),
    )
    cur = conn.execute(
        """INSERT INTO segments(box_no, cur_start_cm, cur_end_cm,
                                old_box_no, old_start_cm, old_end_cm, orientation)
           VALUES(?, 0, ?, ?, 0, ?, 'forward')""",
        (payload.box_no, payload.length_cm, payload.old_box_no, payload.length_cm),
    )
    row = conn.execute("SELECT * FROM segments WHERE id=?", (cur.lastrowid,)).fetchone()
    return {
        "box_no": payload.box_no,
        "old_box_no": payload.old_box_no,
        "length_cm": payload.length_cm,
        "segment": _segment_out(row),
    }


# ---------- 换箱搬段 ----------

def move_segment(conn: sqlite3.Connection, payload: schemas.MoveIn) -> dict:
    src = conn.execute("SELECT * FROM boxes WHERE box_no=?", (payload.src_box_no,)).fetchone()
    if src is None:
        raise NotFound(f"源现箱 {payload.src_box_no} 不存在")
    if conn.execute("SELECT 1 FROM boxes WHERE box_no=?", (payload.new_box_no,)).fetchone():
        raise Conflict(f"新箱号 {payload.new_box_no} 已存在")

    # 搬动区间必须落在同一个完整在位段内（不能跨段、不能含已耗用缺口）
    hit = conn.execute(
        """SELECT * FROM segments
           WHERE box_no=? AND cur_start_cm <= ? AND ? <= cur_end_cm
           ORDER BY cur_start_cm LIMIT 1""",
        (payload.src_box_no, payload.start_cm, payload.end_cm),
    ).fetchone()
    if hit is None or not (hit["cur_start_cm"] <= payload.start_cm
                           and payload.end_cm <= hit["cur_end_cm"]):
        raise DomainError(
            f"区间 [{payload.start_cm}, {payload.end_cm}) 不能在箱 {payload.src_box_no} "
            "内的同一完整段中连续取到（可能跨段或落在已耗用缺口）"
        )

    old_a, old_b = map_cur_to_old(hit, payload.start_cm, payload.end_cm)
    # 每次“调头”都翻转实物与旧箱顺序的相对朝向；不调头则沿用原朝向
    if payload.reverse:
        new_orientation = (
            "reverse" if hit["orientation"] == "forward" else "forward"
        )
    else:
        new_orientation = hit["orientation"]

    # 新箱：箱首 [0, length)
    length = payload.end_cm - payload.start_cm
    conn.execute(
        "INSERT INTO boxes(box_no, old_box_no) VALUES(?, ?)",
        (payload.new_box_no, hit["old_box_no"]),
    )
    cur = conn.execute(
        """INSERT INTO segments(box_no, cur_start_cm, cur_end_cm,
                                old_box_no, old_start_cm, old_end_cm, orientation)
           VALUES(?, 0, ?, ?, ?, ?, ?)""",
        (payload.new_box_no, length, hit["old_box_no"],
         old_a, old_b, new_orientation),
    )
    moved = conn.execute("SELECT * FROM segments WHERE id=?", (cur.lastrowid,)).fetchone()

    # 原箱余段：现箱坐标保持不变（位置照旧），按旧坐标拆分
    conn.execute("DELETE FROM segments WHERE id=?", (hit["id"],))
    remainders: List[dict] = []
    if payload.start_cm > hit["cur_start_cm"]:
        lo_a, lo_b = map_cur_to_old(hit, hit["cur_start_cm"], payload.start_cm)
        row = _insert_remainder(conn, hit, hit["cur_start_cm"], payload.start_cm, lo_a, lo_b)
        remainders.append(_segment_out(row))
    if payload.end_cm < hit["cur_end_cm"]:
        hi_a, hi_b = map_cur_to_old(hit, payload.end_cm, hit["cur_end_cm"])
        row = _insert_remainder(conn, hit, payload.end_cm, hit["cur_end_cm"], hi_a, hi_b)
        remainders.append(_segment_out(row))

    return {
        "new_box_no": payload.new_box_no,
        "src_box_no": payload.src_box_no,
        "moved": _segment_out(moved),
        "remainders": remainders,
        "reversed": payload.reverse,
    }


def _insert_remainder(conn, seg, cur_a, cur_b, old_a, old_b) -> sqlite3.Row:
    cur = conn.execute(
        """INSERT INTO segments(box_no, cur_start_cm, cur_end_cm,
                                old_box_no, old_start_cm, old_end_cm, orientation)
           VALUES(?, ?, ?, ?, ?, ?, ?)""",
        (seg["box_no"], cur_a, cur_b, seg["old_box_no"],
         old_a, old_b, seg["orientation"]),
    )
    return conn.execute("SELECT * FROM segments WHERE id=?", (cur.lastrowid,)).fetchone()


# ---------- 按旧箱号 + 区间查询 ----------

def query_old_box(conn, old_box_no: str, start_cm: int, end_cm: int) -> dict:
    if end_cm <= start_cm:
        raise DomainError("区间必须满足 end_cm > start_cm（半开区间）")

    rows: List[dict] = []
    for seg in conn.execute(
        """SELECT * FROM segments
           WHERE old_box_no=? AND old_start_cm < ? AND ? < old_end_cm
           ORDER BY old_start_cm""",
        (old_box_no, end_cm, start_cm),
    ).fetchall():
        old_a = max(seg["old_start_cm"], start_cm)
        old_b = min(seg["old_end_cm"], end_cm)
        cur_a, cur_b = map_old_to_cur(seg, old_a, old_b)
        rows.append({
            "kind": "intact",
            "old_box_no": old_box_no,
            "old_start_cm": old_a,
            "old_end_cm": old_b,
            "box_no": seg["box_no"],
            "cur_start_cm": cur_a,
            "cur_end_cm": cur_b,
            "orientation": seg["orientation"],
            "order_no": None,
            "length_cm": old_b - old_a,
        })

    for c in conn.execute(
        """SELECT * FROM consumptions
           WHERE old_box_no=? AND old_start_cm < ? AND ? < old_end_cm
           ORDER BY old_start_cm""",
        (old_box_no, end_cm, start_cm),
    ).fetchall():
        old_a = max(c["old_start_cm"], start_cm)
        old_b = min(c["old_end_cm"], end_cm)
        rows.append({
            "kind": "consumed",
            "old_box_no": old_box_no,
            "old_start_cm": old_a,
            "old_end_cm": old_b,
            "box_no": c["box_no"],
            "cur_start_cm": c["cur_start_cm"],
            "cur_end_cm": c["cur_end_cm"],
            "orientation": c["orientation"],
            "order_no": c["order_no"],
            "length_cm": old_b - old_a,
        })

    rows.sort(key=lambda r: (r["old_start_cm"], r["old_end_cm"],
                             0 if r["kind"] == "intact" else 1))
    return {
        "old_box_no": old_box_no,
        "query_start_cm": start_cm,
        "query_end_cm": end_cm,
        "rows": rows,
    }


# ---------- 取样单统一办理（单笔 / 批量共用） ----------

# 每张单在调用方事务内使用的内层保存点名（批量在外层 sp_<index> 之内嵌套）。
_ORDER_SAVEPOINT = "sp_order_apply"


def submit_order(conn: sqlite3.Connection,
                  payload: schemas.OrderConfirmIn) -> dict:
    """办理一张取样单，单笔端点与批量端点共用的唯一入口。

    调用方必须已经开启写事务（单端点走 ``_tx`` 的 ``BEGIN IMMEDIATE``；
    批量端点在外层 ``BEGIN IMMEDIATE`` 内按笔开 ``sp_<index>``）。

    台账语义（修复退单登记与同号并发）：

    - ``orders.order_no`` 是 PRIMARY KEY，配合 ``BEGIN IMMEDIATE`` 的写锁，
      同一单号在任何时刻只有一个办理者能进入决策；
    - 业务退单时，先回滚本单保存点（撤掉本单可能已写的耗用/拆段），
      再在**同一事务**内写入一条 ``rejected`` 台账（单号、项数、原因），
      随外层事务一起提交——不再像旧实现那样在事务外补记，
      因此不存在“退单已回报但台账缺失、原单号还能再确认”的窗口；
    - 同号重提 / 并发办理时，``confirm_order`` 开头的台账检查抛出
      :class:`Conflict`（HTTP 409 单号冲突），台账永远只有一条
      confirmed 或 rejected。

    返回结构化结果（业务退单不抛异常，便于批量逐笔收集并停止后续）::

        {"ok": True,  "response": <OrderConfirmOut 字典>}
        {"ok": False, "order_no": ..., "item_count": n,
         "reason": ..., "conflict_item": ...}
    """
    conn.execute(f"SAVEPOINT {_ORDER_SAVEPOINT}")
    try:
        confirmed = confirm_order(conn, payload)
    except OrderRejected as exc:
        # 撤掉本单自身的全部箱位/耗用写入（前置校验阶段通常尚未写入，
        # 提交阶段的防御性拆分也由此保证随退单整体撤销）。
        conn.execute(f"ROLLBACK TO SAVEPOINT {_ORDER_SAVEPOINT}")
        conn.execute(f"RELEASE SAVEPOINT {_ORDER_SAVEPOINT}")
        # 退单台账与外层事务同生共死：单笔由 _tx 提交；
        # 批量由循环结束后的外层 COMMIT 一并提交（前序已办成的笔保留）。
        conn.execute(
            "INSERT INTO orders(order_no, status, item_count, reason) "
            "VALUES(?, 'rejected', ?, ?)",
            (payload.order_no, len(payload.items), exc.reason),
        )
        return {
            "ok": False,
            "order_no": payload.order_no,
            "item_count": len(payload.items),
            "reason": exc.reason,
            "conflict_item": exc.conflict_item,
        }
    else:
        conn.execute(f"RELEASE SAVEPOINT {_ORDER_SAVEPOINT}")
        return {"ok": True, "response": confirmed}


# ---------- 取样单确认 ----------

def confirm_order(conn, payload: schemas.OrderConfirmIn) -> dict:
    existing = conn.execute(
        "SELECT status FROM orders WHERE order_no=?",
        (payload.order_no,),
    ).fetchone()
    if existing is not None:
        # 台账中已有该单号的终局记录（confirmed 或 rejected）：
        # 同号重提 / 并发的其他提交一律按单号冲突处理。
        raise Conflict(
            f"取样单号 {payload.order_no} 已办理（台账状态："
            f"{'确认成功' if existing['status'] == 'confirmed' else '业务退单'}），"
            "单号冲突，请勿重复提交"
        )

    items = payload.items

    # 规则二：单项之间不得指向有实物重叠的区间（同旧箱才可能重叠）
    for i in range(len(items)):
        for j in range(i + 1, len(items)):
            a, b = items[i], items[j]
            if a.old_box_no == b.old_box_no and overlaps(
                a.start_cm, a.end_cm, b.start_cm, b.end_cm
            ):
                raise OrderRejected(
                    f"第 {i + 1} 项与第 {j + 1} 项在旧箱 {a.old_box_no} "
                    f"上的区间存在实物重叠",
                    conflict_item=j + 1,
                )

    # 规则一：每项必须能从同一现箱的同一完整段连续切取。
    # 此轮只做可行性校验，不缓存段对象——提交阶段每切一项都会改变段表，
    # 届时按旧箱区间重新定位当前段。
    for idx, item in enumerate(items, start=1):
        seg = conn.execute(
            """SELECT * FROM segments
               WHERE old_box_no=? AND old_start_cm <= ? AND ? <= old_end_cm
               ORDER BY old_start_cm LIMIT 1""",
            (item.old_box_no, item.start_cm, item.end_cm),
        ).fetchone()
        if seg is None or not (seg["old_start_cm"] <= item.start_cm
                               and item.end_cm <= seg["old_end_cm"]):
            raise OrderRejected(
                f"第 {idx} 项（旧箱 {item.old_box_no} "
                f"[{item.start_cm}, {item.end_cm})）无法在同一现箱的完整段中连续切取："
                "跨箱、跨段或已耗用",
                conflict_item=idx,
            )

    # 全部通过：逐段拆段并记耗用。
    # 注意同一物理段可能被同单多项先后切取，每次拆分前必须按旧箱区间
    # 重新查询当前段，不能复用前面已被删除/重建的行快照。
    confirmed_items: List[dict] = []
    for idx, item in enumerate(items, start=1):
        seg = conn.execute(
            """SELECT * FROM segments
               WHERE old_box_no=? AND old_start_cm <= ? AND ? <= old_end_cm
               ORDER BY old_start_cm LIMIT 1""",
            (item.old_box_no, item.start_cm, item.end_cm),
        ).fetchone()
        if seg is None or not (seg["old_start_cm"] <= item.start_cm
                               and item.end_cm <= seg["old_end_cm"]):
            raise OrderRejected(
                f"第 {idx} 项（旧箱 {item.old_box_no} "
                f"[{item.start_cm}, {item.end_cm})）所在段已被本单前序项切散",
                conflict_item=idx,
            )
        cur_a, cur_b = map_old_to_cur(seg, item.start_cm, item.end_cm)
        conn.execute(
            """INSERT INTO consumptions(order_no, item_seq, old_box_no,
                   old_start_cm, old_end_cm, box_no, cur_start_cm, cur_end_cm,
                   orientation, length_cm)
               VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (payload.order_no, idx, item.old_box_no,
             item.start_cm, item.end_cm, seg["box_no"], cur_a, cur_b,
             seg["orientation"], item.end_cm - item.start_cm),
        )
        _split_segment_by_consumption(conn, seg, item.start_cm, item.end_cm)
        confirmed_items.append({
            "item_seq": idx,
            "old_box_no": item.old_box_no,
            "old_start_cm": item.start_cm,
            "old_end_cm": item.end_cm,
            "box_no": seg["box_no"],
            "cur_start_cm": cur_a,
            "cur_end_cm": cur_b,
            "orientation": seg["orientation"],
            "length_cm": item.end_cm - item.start_cm,
        })

    conn.execute(
        "INSERT INTO orders(order_no, status, item_count, reason) VALUES(?, 'confirmed', ?, NULL)",
        (payload.order_no, len(items)),
    )
    return {"order_no": payload.order_no, "status": "confirmed", "items": confirmed_items}


def _split_segment_by_consumption(conn, seg: sqlite3.Row, old_a: int, old_b: int) -> None:
    """从完整段中挖掉旧坐标 [old_a, old_b)，余段（0..2 个）位置与朝向不变。"""
    conn.execute("DELETE FROM segments WHERE id=?", (seg["id"],))
    if old_a > seg["old_start_cm"]:
        cur_lo_a, cur_lo_b = map_old_to_cur(seg, seg["old_start_cm"], old_a)
        _insert_remainder(conn, seg, cur_lo_a, cur_lo_b, seg["old_start_cm"], old_a)
    if old_b < seg["old_end_cm"]:
        cur_hi_a, cur_hi_b = map_old_to_cur(seg, old_b, seg["old_end_cm"])
        _insert_remainder(conn, seg, cur_hi_a, cur_hi_b, old_b, seg["old_end_cm"])


# ---------- 箱位台账浏览 ----------

def list_boxes(conn) -> List[dict]:
    out = []
    for box in conn.execute("SELECT * FROM boxes ORDER BY box_no").fetchall():
        segs = [
            _segment_out(r)
            for r in conn.execute(
                "SELECT * FROM segments WHERE box_no=? ORDER BY cur_start_cm",
                (box["box_no"],),
            ).fetchall()
        ]
        out.append({
            "box_no": box["box_no"],
            "old_box_no": box["old_box_no"],
            "created_at": box["created_at"],
            "segments": segs,
        })
    return out


# ---------- 取样单台账浏览 ----------

def list_orders(conn) -> List[dict]:
    """取样单台账：每一个单号恰好一条终局记录（confirmed / rejected）。"""
    return [
        {
            "order_no": r["order_no"],
            "status": r["status"],
            "item_count": r["item_count"],
            "reason": r["reason"],
            "created_at": r["created_at"],
        }
        for r in conn.execute(
            "SELECT order_no, status, item_count, reason, created_at "
            "FROM orders ORDER BY created_at, rowid"
        ).fetchall()
    ]
