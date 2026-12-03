"""岩芯取样 API。

端点一览
========
- POST /boxes/register          登记整箱岩芯
- POST /moves                   完整段换箱（可调头），原箱余段位置照旧
- GET  /query                   按旧箱号 + 区间查现箱位、朝向与耗用标记
- POST /orders/confirm          整单确认（任一不过则整单退回，退单同事务留台账）
- GET  /orders                  取样单台账（每单号一条 confirmed/rejected，含原因项数）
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
    """整单确认：一项不能同箱连续切取、或两项实物重叠，即整单退回。

    退单与确认走同一个 ``submit_order`` 入口：业务退单时本单箱位/耗用
    写入回滚，退单台账（单号、项数、原因）在同一写事务内登记并提交，
    随后按既有格式回报 400 结构化退单；同号已办理则由异常处理器返回 409。
    """
    with _tx(conn):
        outcome = services.submit_order(conn, payload)

    if outcome["ok"]:
        return outcome["response"]

    # 沿用既有退单回包格式：400 + order_no/status/reason/conflict_item
    return JSONResponse(
        status_code=400,
        content={
            "order_no": outcome["order_no"],
            "status": "rejected",
            "reason": outcome["reason"],
            "conflict_item": outcome["conflict_item"],
        },
    )


@app.get("/orders", response_model=List[schemas.OrderLedgerOut], tags=["取样单"])
def list_orders(conn: sqlite3.Connection = Depends(get_conn)):
    """取样单台账：每个单号恰一条记录（confirmed / rejected），含退单原因与项数。"""
    return services.list_orders(conn)


@app.post("/batch", response_model=schemas.BatchOut, tags=["批处理"])
def batch(payload: schemas.BatchIn,
          conn: sqlite3.Connection = Depends(get_conn)):
    """多笔操作同时提交，结果与逐笔调用单端点完全一致。

    一个外层写事务内为每笔操作开 SAVEPOINT：成功笔依次 RELEASE 生效；
    某笔失败时回滚该笔、停止后续执行，已成功笔保留——
    与按顺序逐笔单独办理的库内状态完全一致。

    其中的取样单与单笔端点共用 ``services.submit_order``：
    - 业务退单：回滚该单自身的箱位/耗用，在同一外层事务登记
      rejected 台账（单号、项数、原因），本笔标记 ok=false 并停止后续；
      前序已办成的箱位变更与耗用随外层 COMMIT 保留；
    - 单号冲突（同号已确认/已退单，含批内重号或并发办理）：
      该笔按 DomainError 处理，回滚本笔保存点并停止，台账仍只有一条终局记录。
    """
    results: List[schemas.BatchResultOut] = []
    failed_at = None

    # 外层 BEGIN IMMEDIATE：整批排队取写锁，避免批内交错
    conn.execute("BEGIN IMMEDIATE")
    try:
        for index, op in enumerate(payload.operations):
            sp = f"sp_{index}"
            conn.execute(f"SAVEPOINT {sp}")
            try:
                if op.type == "register":
                    result = services.register_box(conn, op.register)
                    row = schemas.BatchResultOut(
                        index=index, type=op.type, ok=True, result=result)
                elif op.type == "move":
                    result = services.move_segment(conn, op.move)
                    row = schemas.BatchResultOut(
                        index=index, type=op.type, ok=True, result=result)
                else:
                    # 取样单：按“前序操作办完后”的箱位与耗用判断本单
                    outcome = services.submit_order(conn, op.confirm_order)
                    if not outcome["ok"]:
                        # 业务退单：submit_order 已回滚本单改动并在同一外层
                        # 事务写入退单台账；释放本笔保存点后回报并停止后续，
                        # 前序已办成的笔随外层 COMMIT 保留。
                        conn.execute(f"RELEASE SAVEPOINT {sp}")
                        failed_at = index
                        results.append(schemas.BatchResultOut(
                            index=index, type=op.type, ok=False,
                            error=outcome["reason"],
                            order_no=outcome["order_no"],
                            item_count=outcome["item_count"],
                            reason=outcome["reason"],
                            conflict_item=outcome["conflict_item"],
                        ))
                        break
                    row = schemas.BatchResultOut(
                        index=index, type=op.type, ok=True,
                        result=outcome["response"])

                conn.execute(f"RELEASE SAVEPOINT {sp}")
                results.append(row)
            except services.DomainError as exc:
                conn.execute(f"ROLLBACK TO SAVEPOINT {sp}")
                conn.execute(f"RELEASE SAVEPOINT {sp}")
                failed_at = index
                extra: dict = {}
                if op.type == "confirm_order":
                    extra = {
                        "order_no": op.confirm_order.order_no,
                        "item_count": len(op.confirm_order.items),
                    }
                results.append(schemas.BatchResultOut(
                    index=index, type=op.type, ok=False,
                    error=str(exc), **extra))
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
