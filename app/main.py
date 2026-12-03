"""岩芯取样 API。

端点一览
========
- POST /boxes/register          登记整箱岩芯
- POST /moves                   完整段换箱（可调头），原箱余段位置照旧
- GET  /query                   按旧箱号 + 区间查现箱位、朝向与耗用标记
- POST /orders/confirm          整单确认（任一不过则整单退回，原记录照旧）
- POST /batch                   取样确认与换箱等同时提交，逐笔办理
- GET  /boxes                   箱位台账浏览
- GET  /healthz                 健康检查

交互演示见 /docs（Swagger UI）。
"""
from __future__ import annotations

import sqlite3
from contextlib import asynccontextmanager, contextmanager
from typing import List

from fastapi import Depends, FastAPI, Request
from fastapi.responses import JSONResponse

from .core import schemas, services
from .core.db import get_conn, init_db


@asynccontextmanager
async def lifespan(_: FastAPI):
    init_db()
    yield


app = FastAPI(
    title="岩芯取样与箱位管理 API",
    description=(
        "按旧箱标签开岩芯取样单，SQLite 记录箱位与耗用。"
        "箱内位置为整数厘米半开区间 [start, end)；"
        "orientation=forward 同向、reverse 调头。"
    ),
    version="1.0.0",
    lifespan=lifespan,
)


@app.exception_handler(services.DomainError)
async def _domain_error(_: Request, exc: services.DomainError):
    return JSONResponse(status_code=400, content={"detail": str(exc)})


@app.exception_handler(services.NotFound)
async def _not_found(_: Request, exc: services.NotFound):
    return JSONResponse(status_code=404, content={"detail": str(exc)})


@app.exception_handler(services.Conflict)
async def _conflict(_: Request, exc: services.Conflict):
    return JSONResponse(status_code=409, content={"detail": str(exc)})


@app.exception_handler(services.OrderRejected)
async def _order_rejected(_: Request, exc: services.OrderRejected):
    # 业务退回而非请求格式错误：400 + 结构化原因，台账留 rejected 记录
    return JSONResponse(
        status_code=400,
        content={
            "order_no": getattr(exc, "_order_no", None),
            "status": "rejected",
            "reason": exc.reason,
            "conflict_item": exc.conflict_item,
        },
    )


@app.get("/healthz", tags=["系统"])
def healthz():
    return {"status": "ok"}


@app.post("/boxes/register", response_model=schemas.RegisterOut,
          status_code=201, tags=["箱位管理"])
def register_box(payload: schemas.BoxRegisterIn,
                 conn: sqlite3.Connection = Depends(get_conn)):
    """登记整箱岩芯：一整根按旧标签原样入库，现箱坐标 [0, length)。"""
    with _tx(conn):
        return services.register_box(conn, payload)


@app.post("/moves", response_model=schemas.MoveOut,
          status_code=201, tags=["箱位管理"])
def move_segment(payload: schemas.MoveIn,
                 conn: sqlite3.Connection = Depends(get_conn)):
    """把现箱中仍完整在位的一段搬到新编号箱首，可以调头；原箱余段位置照旧。"""
    with _tx(conn):
        return services.move_segment(conn, payload)


@app.get("/query", response_model=schemas.QueryOut, tags=["查询"])
def query(old_box_no: str, start_cm: int, end_cm: int,
          conn: sqlite3.Connection = Depends(get_conn)):
    """按旧箱号和区间查找，依原顺序列出现箱号、坐标、相对朝向，标出已耗用区段。"""
    return services.query_old_box(conn, old_box_no, start_cm, end_cm)


@app.post("/orders/confirm",
          response_model=schemas.OrderConfirmOut,
          responses={400: {"model": schemas.OrderRejectOut}},
          tags=["取样单"])
def confirm_order(payload: schemas.OrderConfirmIn,
                  conn: sqlite3.Connection = Depends(get_conn)):
    """整单确认：一项不能同箱连续切取、或两项实物重叠，即整单退回、原记录照旧。"""
    try:
        with _tx(conn):
            return services.confirm_order(conn, payload)
    except services.OrderRejected as exc:
        # 退回也要在台账留痕（独立事务；前面的写事务已回滚）
        try:
            with _tx(conn):
                conn.execute(
                    "INSERT INTO orders(order_no, status, item_count, reason) "
                    "VALUES(?, 'rejected', ?, ?)",
                    (payload.order_no, len(payload.items), exc.reason),
                )
        except sqlite3.Error:
            pass  # 留痕失败不掩盖退回结论
        exc._order_no = payload.order_no  # type: ignore[attr-defined]
        raise


@app.post("/batch", response_model=schemas.BatchOut, tags=["批处理"])
def batch(payload: schemas.BatchIn,
          conn: sqlite3.Connection = Depends(get_conn)):
    """多笔操作同时提交，结果与逐笔调用单端点完全一致。

    一个外层写事务内为每笔操作开 SAVEPOINT：成功笔依次提交生效；
    某笔失败时回滚该笔、停止后续执行，已成功笔保留——
    与按顺序逐笔单独办理的库内状态完全一致。
    """
    results: List[schemas.BatchResultOut] = []
    failed_at = None

    # 外层 BEGIN IMMEDIATE：整批排队取写锁，避免批内交错
    conn.execute("BEGIN IMMEDIATE")
    try:
        for index, op in enumerate(payload.operations):
            sp = f"sp_{index}"
            try:
                conn.execute(f"SAVEPOINT {sp}")
                if op.type == "register":
                    result = services.register_box(conn, op.register)
                elif op.type == "move":
                    result = services.move_segment(conn, op.move)
                else:
                    result = services.confirm_order(conn, op.confirm_order)
                conn.execute(f"RELEASE SAVEPOINT {sp}")
                results.append(schemas.BatchResultOut(
                    index=index, type=op.type, ok=True, result=result))
            except services.DomainError as exc:
                conn.execute(f"ROLLBACK TO SAVEPOINT {sp}")
                conn.execute(f"RELEASE SAVEPOINT {sp}")
                failed_at = index
                results.append(schemas.BatchResultOut(
                    index=index, type=op.type, ok=False, error=str(exc)))
                break
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise

    return schemas.BatchOut(
        executed=len(results), failed_at=failed_at, results=results)


@app.get("/boxes", response_model=List[schemas.BoxOut], tags=["箱位管理"])
def boxes(conn: sqlite3.Connection = Depends(get_conn)):
    """箱位台账：所有现箱及其完整在位段（按现箱坐标排序）。"""
    return services.list_boxes(conn)


@contextmanager
def _tx(conn: sqlite3.Connection):
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
