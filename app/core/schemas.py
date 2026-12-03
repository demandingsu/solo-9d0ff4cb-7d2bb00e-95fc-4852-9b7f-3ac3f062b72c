"""API 请求与响应模型。

坐标一律为整数厘米、半开区间 ``[start, end)``；
orientation 仅取 ``forward``（同向）/ ``reverse``（调头）。
"""
from __future__ import annotations

from typing import Annotated, List, Literal, Optional, Union

from pydantic import BaseModel, Field, model_validator

# 严格整数：1.5 或 "10" 之类的输入直接 422
IntCm = Annotated[int, Field(strict=True, ge=0)]


class BoxRegisterIn(BaseModel):
    """登记整箱岩芯：一整根按旧标签原样入库。"""
    box_no: str = Field(..., min_length=1, description="现箱号；首登通常与旧箱号相同")
    old_box_no: str = Field(..., min_length=1, description="旧箱标签号")
    length_cm: IntCm = Field(..., gt=0, description="整箱岩芯长度（厘米）")


class MoveIn(BaseModel):
    """把现箱中仍完整在位的一段搬到新编号箱首，可调头；原箱余段位置照旧。"""
    src_box_no: str = Field(..., min_length=1, description="源现箱号")
    start_cm: IntCm = Field(..., description="源箱内区间起点（厘米，含）")
    end_cm: IntCm = Field(..., description="源箱内区间终点（厘米，不含）")
    new_box_no: str = Field(..., min_length=1, description="新箱编号（须不存在）")
    reverse: bool = Field(False, description="是否调头后入新箱首")

    @model_validator(mode="after")
    def _check_interval(self):
        if self.end_cm <= self.start_cm:
            raise ValueError("区间必须满足 end_cm > start_cm（半开区间）")
        return self


class OrderItemIn(BaseModel):
    """取样单项：按旧箱号 + 旧箱坐标区间开单。"""
    old_box_no: str = Field(..., min_length=1)
    start_cm: IntCm = Field(..., description="旧箱区间起点（厘米，含）")
    end_cm: IntCm = Field(..., description="旧箱区间终点（厘米，不含）")

    @model_validator(mode="after")
    def _check_interval(self):
        if self.end_cm <= self.start_cm:
            raise ValueError("区间必须满足 end_cm > start_cm（半开区间）")
        return self


class OrderConfirmIn(BaseModel):
    order_no: str = Field(..., min_length=1, description="取样单号（唯一）")
    items: List[OrderItemIn] = Field(..., min_length=1)


class BatchOpIn(BaseModel):
    """批处理单笔操作，type 决定具体类型；字段名与 type 同名对应。"""
    type: Literal["register", "move", "confirm_order"]
    # 注：register 与 BaseModel 的内部方法同名，Pydantic 仅发 UserWarning，
    # 经实测序列化/校验/OpenAPI 均正常，为保持 API 直观予以保留。
    register: Optional[BoxRegisterIn] = None
    move: Optional[MoveIn] = None
    confirm_order: Optional[OrderConfirmIn] = None

    @model_validator(mode="after")
    def _check_payload(self):
        payload = getattr(self, self.type)
        if payload is None:
            raise ValueError(f"type={self.type} 时必须提供对应字段")
        return self


class BatchIn(BaseModel):
    operations: List[BatchOpIn] = Field(..., min_length=1)


# ---------- 响应模型 ----------

class SegmentOut(BaseModel):
    box_no: str
    cur_start_cm: int
    cur_end_cm: int
    old_box_no: str
    old_start_cm: int
    old_end_cm: int
    orientation: Literal["forward", "reverse"]
    length_cm: int


class BoxOut(BaseModel):
    box_no: str
    old_box_no: str
    created_at: str
    segments: List[SegmentOut]


class RegisterOut(BaseModel):
    box_no: str
    old_box_no: str
    length_cm: int
    segment: SegmentOut


class MoveOut(BaseModel):
    new_box_no: str
    src_box_no: str
    moved: SegmentOut
    remainders: List[SegmentOut]
    reversed: bool


class ConfirmedItemOut(BaseModel):
    item_seq: int
    old_box_no: str
    old_start_cm: int
    old_end_cm: int
    box_no: str
    cur_start_cm: int
    cur_end_cm: int
    orientation: Literal["forward", "reverse"]
    length_cm: int


class OrderConfirmOut(BaseModel):
    order_no: str
    status: Literal["confirmed"]
    items: List[ConfirmedItemOut]


class OrderRejectOut(BaseModel):
    order_no: str
    status: Literal["rejected"]
    reason: str
    conflict_item: Optional[int] = None


class ConsumedSpanOut(BaseModel):
    """查询结果中已耗用区段的标记（旧箱坐标）。"""
    old_box_no: str
    old_start_cm: int
    old_end_cm: int
    box_no: Optional[str] = None
    cur_start_cm: Optional[int] = None
    cur_end_cm: Optional[int] = None
    orientation: Optional[Literal["forward", "reverse"]] = None
    order_no: str


class QueryRowOut(BaseModel):
    """查询结果的一行：完整在位段或耗用段，按旧箱坐标顺序排列。"""
    kind: Literal["intact", "consumed"]
    old_box_no: str
    old_start_cm: int
    old_end_cm: int
    box_no: Optional[str] = None
    cur_start_cm: Optional[int] = None
    cur_end_cm: Optional[int] = None
    orientation: Optional[Literal["forward", "reverse"]] = None
    order_no: Optional[str] = None
    length_cm: int


class QueryOut(BaseModel):
    old_box_no: str
    query_start_cm: int
    query_end_cm: int
    rows: List[QueryRowOut]


class BatchResultOut(BaseModel):
    index: int
    type: str
    ok: bool
    result: Optional[dict] = None
    error: Optional[str] = None
    # 取样单笔的退单 / 冲突结构化信息（仅 confirm_order 失败时填写；
    # 其余操作或旧客户端不使用时为 None，原有字段与回包格式不变）。
    order_no: Optional[str] = None
    item_count: Optional[int] = None
    reason: Optional[str] = None
    conflict_item: Optional[int] = None


class BatchOut(BaseModel):
    """逐笔办理：失败笔之前的成功笔照常生效，失败笔及其后不再执行。"""
    executed: int
    failed_at: Optional[int] = None
    results: List[BatchResultOut]


class OrderLedgerOut(BaseModel):
    """取样单台账一行：同一单号只可能有一条终局记录。"""
    order_no: str
    status: Literal["confirmed", "rejected"]
    item_count: int
    reason: Optional[str] = None
    created_at: str


class ErrorOut(BaseModel):
    detail: str
