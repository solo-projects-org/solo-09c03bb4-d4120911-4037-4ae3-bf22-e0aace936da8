"""Pydantic 请求/响应模型。"""
from typing import List, Literal, Optional

from pydantic import BaseModel, Field

Direction = Literal["SEND", "RECV"]


class DocIn(BaseModel):
    handover_no: str = Field(..., min_length=1, description="交接号")
    direction: Direction = Field(..., description="收发方向：SEND=发 / RECV=收")
    piece_count: int = Field(..., gt=0, description="件数（正整数）")


class BatchSubmitRequest(BaseModel):
    batch_no: str = Field(..., min_length=1, description="暂存批号")
    shift_no: str = Field(..., min_length=1, description="班次号")
    documents: List[DocIn] = Field(..., min_length=1, description="整批交接单（每批整批入仓）")


class CheckRequest(BaseModel):
    root_batch_no: str = Field(..., min_length=1, description="起始暂存批号，按对侧关系向外求最小批次组")


class ConfirmRequest(BaseModel):
    check_no: str = Field(..., min_length=1, description="核对单号（已核对的批次版本）")
    idempotency_key: str = Field(..., min_length=1, description="幂等键：重传同一请求返回原入仓结果")
