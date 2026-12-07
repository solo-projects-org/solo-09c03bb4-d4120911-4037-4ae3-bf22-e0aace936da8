"""HTTP 路由层。"""
import sqlite3

from fastapi import APIRouter, Depends, Header

from .database import get_db, init_db
from .errors import AppError
from .schemas import BatchSubmitRequest, CheckRequest, ConfirmRequest
from . import services

router = APIRouter(prefix="/api/v1")


@router.get("/health", tags=["系统"])
def health():
    return {"status": "ok"}


# ----------------------------------------------------------- 暂存批

@router.put("/staging/batches/{batch_no}", tags=["暂存批"], status_code=200)
def submit_batch(batch_no: str, payload: BatchSubmitRequest,
                 conn: sqlite3.Connection = Depends(get_db)):
    if payload.batch_no != batch_no:
        raise AppError(422, "BATCH_NO_MISMATCH",
                       "路径批号与请求体批号不一致",
                       details=[{"path": batch_no, "body": payload.batch_no}])
    return services.submit_batch(conn, payload)


@router.get("/staging/batches", tags=["暂存批"])
def list_batches(conn: sqlite3.Connection = Depends(get_db)):
    return {"batches": services.list_batches(conn)}


@router.get("/staging/batches/{batch_no}", tags=["暂存批"])
def get_batch(batch_no: str, conn: sqlite3.Connection = Depends(get_db)):
    return services.get_batch(conn, batch_no)


@router.get("/staging/batches/{batch_no}/group", tags=["暂存批"])
def get_group(batch_no: str, conn: sqlite3.Connection = Depends(get_db)):
    """数据员查询：必须一起入仓的最小批次组及差异明细。"""
    return services.compute_group(conn, batch_no)


# ----------------------------------------------------------- 核对 / 入仓

@router.post("/checks", tags=["核对与入仓"], status_code=201)
def create_check(payload: CheckRequest, conn: sqlite3.Connection = Depends(get_db)):
    return services.create_check(conn, payload)


@router.get("/checks/{check_no}", tags=["核对与入仓"])
def get_check(check_no: str, conn: sqlite3.Connection = Depends(get_db)):
    return services.get_check(conn, check_no)


@router.post("/entries/confirm", tags=["核对与入仓"], status_code=201)
def confirm_entry(payload: ConfirmRequest,
                  x_simulate_write_failure: str = Header(default="", alias="X-Simulate-Write-Failure"),
                  conn: sqlite3.Connection = Depends(get_db)):
    """整组入仓。测试头 X-Simulate-Write-Failure: 1 可模拟写入失败，验证回滚。"""
    simulate = x_simulate_write_failure in ("1", "true", "TRUE")
    return services.confirm_entry(conn, payload, simulate_write_failure=simulate)


@router.get("/entries", tags=["核对与入仓"])
def list_entries(conn: sqlite3.Connection = Depends(get_db)):
    return {"entries": services.list_entries(conn)}


@router.get("/handovers/{handover_no}", tags=["下游查询"])
def query_handover(handover_no: str, conn: sqlite3.Connection = Depends(get_db)):
    """下游按交接号查已入仓的收发单及来源批次。"""
    return services.query_handover(conn, handover_no)
