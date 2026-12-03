"""SQLite 连接、建表与事务管理。

并发策略：
- WAL 模式允许一个写事务与多个读事务并发；
- 所有写操作都在 ``BEGIN IMMEDIATE`` 事务内执行，写事务串行化，
  配合 busy_timeout 让后到的写请求等待而不是立刻报锁；
- 每个请求使用独立连接（FastAPI 依赖注入），请求结束即关闭；
- 连接以 autocommit 模式（isolation_level=None）打开，事务边界完全显式。
"""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from typing import Iterator

from .config import get_db_path

SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;
PRAGMA busy_timeout=10000;

CREATE TABLE IF NOT EXISTS boxes (
    box_no      TEXT PRIMARY KEY,             -- 现箱号（箱首编号，全局唯一）
    old_box_no  TEXT NOT NULL,                -- 该箱首所属旧箱标签
    created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

-- 完整在位的岩芯段。耗用后由原段拆为 0..2 个剩余段，原段删除；
-- 耗用事实另在 consumptions 留账。
CREATE TABLE IF NOT EXISTS segments (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    box_no          TEXT NOT NULL REFERENCES boxes(box_no),
    cur_start_cm    INTEGER NOT NULL,         -- 现箱坐标，半开区间 [start, end)
    cur_end_cm      INTEGER NOT NULL,
    old_box_no      TEXT NOT NULL,            -- 实物来源的旧箱标签
    old_start_cm    INTEGER NOT NULL,         -- 旧箱坐标（半开区间）
    old_end_cm      INTEGER NOT NULL,
    orientation     TEXT NOT NULL CHECK (orientation IN ('forward','reverse')),
    created_at      TEXT NOT NULL DEFAULT (datetime('now')),
    CHECK (cur_end_cm > cur_start_cm),
    CHECK (old_end_cm > old_start_cm)
);

CREATE INDEX IF NOT EXISTS idx_segments_old
    ON segments(old_box_no, old_start_cm, old_end_cm);
CREATE INDEX IF NOT EXISTS idx_segments_box
    ON segments(box_no, cur_start_cm, cur_end_cm);

-- 耗用流水（一箱整段区间为一条）
CREATE TABLE IF NOT EXISTS consumptions (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    order_no        TEXT NOT NULL,
    item_seq        INTEGER NOT NULL,         -- 取样单内序号（从 1 起）
    old_box_no      TEXT NOT NULL,
    old_start_cm    INTEGER NOT NULL,
    old_end_cm      INTEGER NOT NULL,
    box_no          TEXT NOT NULL,
    cur_start_cm    INTEGER NOT NULL,
    cur_end_cm      INTEGER NOT NULL,
    orientation     TEXT NOT NULL,
    length_cm       INTEGER NOT NULL,
    consumed_at     TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_cons_order ON consumptions(order_no);
CREATE INDEX IF NOT EXISTS idx_cons_old
    ON consumptions(old_box_no, old_start_cm);

-- 取样单台账：确认成功 / 整单退回均留痕
CREATE TABLE IF NOT EXISTS orders (
    order_no    TEXT PRIMARY KEY,
    status      TEXT NOT NULL CHECK (status IN ('confirmed','rejected')),
    item_count  INTEGER NOT NULL,
    reason      TEXT,                          -- 退回原因
    created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);
"""


def connect(db_path=None) -> sqlite3.Connection:
    if db_path is None:
        db_path = get_db_path()
    conn = sqlite3.connect(
        str(db_path),
        isolation_level=None,           # autocommit：事务由我们显式管理
        timeout=10.0,                   # 与 busy_timeout 呼应
        check_same_thread=False,
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=10000")
    return conn


def init_db(db_path=None) -> None:
    conn = connect(db_path)
    try:
        conn.executescript(SCHEMA)
    finally:
        conn.close()


def get_conn() -> Iterator[sqlite3.Connection]:
    """FastAPI 依赖：每请求一个连接。"""
    conn = connect()
    try:
        yield conn
    finally:
        conn.close()


@contextmanager
def write_tx(conn: sqlite3.Connection):
    """显式写事务：BEGIN IMMEDIATE 立即获取写锁，写事务整体串行。"""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
