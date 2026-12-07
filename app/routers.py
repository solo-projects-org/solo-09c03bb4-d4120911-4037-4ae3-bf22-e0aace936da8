"""HTTP 路由层。"""
import sqlite3

from fastapi import APIRouter, Depends, Header

from .database import get_db, init_db
from .errors import AppError
from .schemas import BatchSubmitRequest, CheckRequest, ConfirmRequest, WithdrawRequest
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


@router.get("/entries/{entry_ref}", tags=["核对与入仓"])
def get_entry(entry_ref: str, conn: sqlite3.Connection = Depends(get_db)):
    """按入仓号（ENT-...）或数字 entry_id 查询入仓单；已撤回则返回归档原单与退回映射。"""
    return services.get_entry(conn, entry_ref)


# ----------------------------------------------------------- 撤回

def _simulate_header(x_simulate_write_failure: str) -> bool:
    return x_simulate_write_failure in ("1", "true", "TRUE")


@router.post("/entries/{entry_ref}/withdraw", tags=["撤回"], status_code=200)
def withdraw_entry_by_ref(
    entry_ref: str,
    payload: WithdrawRequest,
    x_simulate_write_failure: str = Header(default="", alias="X-Simulate-Write-Failure"),
    conn: sqlite3.Connection = Depends(get_db),
):
    """按入仓号撤回整组：为每个入仓来源批指定目标批号与班次，原子退回暂存。

    路径 entry_ref 接受业务入仓号（ENT-XXXXXXXXXXXX）或数字 entry_id。
    同一入仓号按原映射重传返回原退回结果（replayed=true）；更换映射返回 409。
    """
    return services.withdraw_entry(
        conn, entry_ref, payload,
        simulate_write_failure=_simulate_header(x_simulate_write_failure),
    )


@router.post("/entries/withdraw", tags=["撤回"], status_code=200)
def withdraw_entry_by_body(
    payload: WithdrawRequest,
    x_simulate_write_failure: str = Header(default="", alias="X-Simulate-Write-Failure"),
    conn: sqlite3.Connection = Depends(get_db),
):
    """body 形式的撤回入口：请求体中携带 entry_no/entry_id 与 mappings。"""
    if not payload.entry_ref:
        raise AppError(
            422, "ENTRY_REF_REQUIRED",
            "请求体必须包含 entry_no（或 entry_id）以指定撤回的入仓单",
        )
    return services.withdraw_entry(
        conn, payload.entry_ref, payload,
        simulate_write_failure=_simulate_header(x_simulate_write_failure),
    )


@router.post("/withdrawals", tags=["撤回"], status_code=200)
def create_withdrawal(
    payload: WithdrawRequest,
    x_simulate_write_failure: str = Header(default="", alias="X-Simulate-Write-Failure"),
    conn: sqlite3.Connection = Depends(get_db),
):
    """撤回资源入口别名：body 中携带 entry_no/entry_id 与 mappings，等价于 /entries/withdraw。"""
    if not payload.entry_ref:
        raise AppError(
            422, "ENTRY_REF_REQUIRED",
            "请求体必须包含 entry_no（或 entry_id）以指定撤回的入仓单",
        )
    return services.withdraw_entry(
        conn, payload.entry_ref, payload,
        simulate_write_failure=_simulate_header(x_simulate_write_failure),
    )


@router.get("/handovers/{handover_no}", tags=["下游查询"])
def query_handover(handover_no: str, conn: sqlite3.Connection = Depends(get_db)):
    """下游按交接号查当前有效已入仓的收发单及来源批次；已撤回单据不返回。"""
    return services.query_handover(conn, handover_no)
