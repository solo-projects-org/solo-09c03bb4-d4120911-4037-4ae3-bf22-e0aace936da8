"""业务逻辑层。

关键规则：
1. 同方向同交接号全库只允许一张有效单（暂存之间、暂存与已入仓之间均检查）。
2. 最小批次组：从起始批的每张单出发，沿“同交接号、对侧方向、件数相同”的配对
   关系做 BFS 闭包，对侧单所属批次自动并入，直到不再引入新批次。
3. 对侧缺单或件数不符 -> 记录交接号级差异，单据继续留在暂存，不允许确认入仓。
4. 核对单固化批次版本快照；确认时任一关联批次已换报（版本变化）-> 要求重核。
5. 确认入仓在一个事务内整组写入；任何写入失败整组回滚，仍留在暂存。
6. 幂等键重传：直接返回首次的入仓结果，不重复写库。
"""
import json
import sqlite3
import uuid
from typing import Dict, List, Optional, Set, Tuple

from .database import utc_now_iso
from .errors import AppError
from .schemas import BatchSubmitRequest, CheckRequest, ConfirmRequest

OPPOSITE = {"SEND": "RECV", "RECV": "SEND"}


# ---------------------------------------------------------------- 暂存批报送

def submit_batch(conn: sqlite3.Connection, payload: BatchSubmitRequest) -> dict:
    # 1) 批内自身重复：同一方向同一交接号出现两次
    seen: Set[Tuple[str, str]] = set()
    dup: List[dict] = []
    for d in payload.documents:
        key = (d.direction, d.handover_no)
        if key in seen:
            dup.append({"direction": d.direction, "handover_no": d.handover_no})
        seen.add(key)
    if dup:
        raise AppError(
            422, "DUPLICATE_DOC_IN_PAYLOAD",
            "同一批次内同方向同交接号的交接单重复",
            details=dup,
        )

    now = utc_now_iso()
    conn.execute("BEGIN IMMEDIATE")
    try:
        existing = conn.execute(
            "SELECT id, version FROM staging_batches WHERE batch_no = ?",
            (payload.batch_no,),
        ).fetchone()

        # 2) 全库唯一性冲突检查（同方向同交接号只收一张有效单）
        conflicts: List[dict] = []
        for d in payload.documents:
            if existing is not None:
                row = conn.execute(
                    "SELECT sb.batch_no AS held_by "
                    "FROM staging_docs sd JOIN staging_batches sb ON sb.id = sd.batch_id "
                    "WHERE sd.direction = ? AND sd.handover_no = ? AND sb.batch_no <> ?",
                    (d.direction, d.handover_no, payload.batch_no),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT sb.batch_no AS held_by "
                    "FROM staging_docs sd JOIN staging_batches sb ON sb.id = sd.batch_id "
                    "WHERE sd.direction = ? AND sd.handover_no = ?",
                    (d.direction, d.handover_no),
                ).fetchone()
            if row is not None:
                conflicts.append({
                    "direction": d.direction,
                    "handover_no": d.handover_no,
                    "held_by": row["held_by"],
                    "location": "STAGING",
                })
                continue

            entered = conn.execute(
                "SELECT e.id AS entry_id FROM entry_docs ed JOIN entries e ON e.id = ed.entry_id "
                "WHERE ed.direction = ? AND ed.handover_no = ?",
                (d.direction, d.handover_no),
            ).fetchone()
            if entered is not None:
                conflicts.append({
                    "direction": d.direction,
                    "handover_no": d.handover_no,
                    "held_by": entered["entry_id"],
                    "location": "WAREHOUSED",
                })

        if conflicts:
            conn.execute("ROLLBACK")
            raise AppError(
                409, "DOC_CONFLICT",
                "同方向同交接号已存在有效单，本批拒收",
                details=conflicts,
            )

        if existing is not None:
            # 整份换报：版本自增、旧单全量替换
            batch_id = existing["id"]
            new_version = existing["version"] + 1
            conn.execute(
                "UPDATE staging_batches SET shift_no = ?, version = ?, updated_at = ? WHERE id = ?",
                (payload.shift_no, new_version, now, batch_id),
            )
            conn.execute("DELETE FROM staging_docs WHERE batch_id = ?", (batch_id,))
            replaced = True
        else:
            conn.execute(
                "INSERT INTO staging_batches (batch_no, shift_no, version, created_at, updated_at) "
                "VALUES (?, ?, 1, ?, ?)",
                (payload.batch_no, payload.shift_no, now, now),
            )
            batch_id = conn.execute(
                "SELECT id FROM staging_batches WHERE batch_no = ?", (payload.batch_no,)
            ).fetchone()["id"]
            new_version = 1
            replaced = False

        conn.executemany(
            "INSERT INTO staging_docs (batch_id, handover_no, direction, piece_count, updated_at) "
            "VALUES (?, ?, ?, ?, ?)",
            [(batch_id, d.handover_no, d.direction, d.piece_count, now) for d in payload.documents],
        )
        conn.execute("COMMIT")
    except AppError:
        raise
    except Exception:
        conn.execute("ROLLBACK")
        raise

    result = get_batch(conn, payload.batch_no)
    result["replaced"] = replaced
    return result


def list_batches(conn: sqlite3.Connection) -> List[dict]:
    rows = conn.execute(
        "SELECT batch_no, shift_no, version, created_at, updated_at "
        "FROM staging_batches ORDER BY batch_no"
    ).fetchall()
    return [dict(r) for r in rows]


def get_batch(conn: sqlite3.Connection, batch_no: str) -> dict:
    batch = conn.execute(
        "SELECT batch_no, shift_no, version, created_at, updated_at "
        "FROM staging_batches WHERE batch_no = ?",
        (batch_no,),
    ).fetchone()
    if batch is None:
        raise AppError(404, "BATCH_NOT_FOUND", f"暂存批不存在: {batch_no}")
    docs = conn.execute(
        "SELECT sd.handover_no, sd.direction, sd.piece_count, sd.updated_at "
        "FROM staging_docs sd JOIN staging_batches sb ON sb.id = sd.batch_id "
        "WHERE sb.batch_no = ? ORDER BY sd.handover_no, sd.direction",
        (batch_no,),
    ).fetchall()
    out = dict(batch)
    out["documents"] = [dict(r) for r in docs]
    return out


# ------------------------------------------------ 最小批次组 / 对侧核对

def _all_staging_docs(conn: sqlite3.Connection) -> List[sqlite3.Row]:
    return conn.execute(
        "SELECT sd.id, sd.batch_id, sd.handover_no, sd.direction, sd.piece_count, "
        "sb.batch_no, sb.version "
        "FROM staging_docs sd JOIN staging_batches sb ON sb.id = sd.batch_id"
    ).fetchall()


def _doc_ref(row: Optional[sqlite3.Row]) -> Optional[dict]:
    if row is None:
        return None
    return {
        "direction": row["direction"],
        "piece_count": row["piece_count"],
        "batch_no": row["batch_no"],
    }


def compute_group(conn: sqlite3.Connection, root_batch_no: str) -> dict:
    root = conn.execute(
        "SELECT id, batch_no, shift_no, version, updated_at "
        "FROM staging_batches WHERE batch_no = ?",
        (root_batch_no,),
    ).fetchone()
    if root is None:
        raise AppError(404, "BATCH_NOT_FOUND", f"暂存批不存在: {root_batch_no}")

    docs = _all_staging_docs(conn)
    by_id = {d["id"]: d for d in docs}
    index: Dict[Tuple[str, str], sqlite3.Row] = {
        (d["direction"], d["handover_no"]): d for d in docs
    }

    # 批次 -> 该批全部单据。任一单据把某批次带入组内后，
    # 该批所有单据都要参与对侧核对（闭包沿“单对侧 + 同批”两种边扩展）
    docs_by_batch: Dict[int, List[sqlite3.Row]] = {}
    for d in docs:
        docs_by_batch.setdefault(d["batch_id"], []).append(d)

    queue: List[int] = [d["id"] for d in docs if d["batch_id"] == root["id"]]
    seen_doc_ids: Set[int] = set()
    group_batch_ids: Set[int] = set()
    discrepancies: Dict[str, dict] = {}

    while queue:
        doc_id = queue.pop(0)
        if doc_id in seen_doc_ids:
            continue
        seen_doc_ids.add(doc_id)
        doc = by_id[doc_id]

        if doc["batch_id"] not in group_batch_ids:
            group_batch_ids.add(doc["batch_id"])
            # 新并入的批次，其全部单据都进入遍历
            for sibling in docs_by_batch[doc["batch_id"]]:
                if sibling["id"] not in seen_doc_ids:
                    queue.append(sibling["id"])

        opp_dir = OPPOSITE[doc["direction"]]
        mate = index.get((opp_dir, doc["handover_no"]))
        if mate is None:
            discrepancies.setdefault(doc["handover_no"], {
                "handover_no": doc["handover_no"],
                "issue": "MISSING_OPPOSITE",
                "message": f"缺少{ '收' if opp_dir == 'RECV' else '发' }侧交接单",
                "send": _doc_ref(doc if doc["direction"] == "SEND" else None),
                "recv": _doc_ref(doc if doc["direction"] == "RECV" else None),
            })
        elif mate["piece_count"] != doc["piece_count"]:
            send_doc = doc if doc["direction"] == "SEND" else mate
            recv_doc = doc if doc["direction"] == "RECV" else mate
            discrepancies.setdefault(doc["handover_no"], {
                "handover_no": doc["handover_no"],
                "issue": "PIECE_COUNT_MISMATCH",
                "message": "收发两侧件数不符",
                "send": _doc_ref(send_doc),
                "recv": _doc_ref(recv_doc),
            })
        elif mate["id"] not in seen_doc_ids:
            queue.append(mate["id"])

    group_docs = [by_id[i] for i in sorted(seen_doc_ids, key=lambda i: (by_id[i]["handover_no"], by_id[i]["direction"]))]
    batch_ids_placeholders = ",".join("?" for _ in group_batch_ids)
    batch_rows = conn.execute(
        f"SELECT batch_no, shift_no, version, updated_at FROM staging_batches "
        f"WHERE id IN ({batch_ids_placeholders}) ORDER BY batch_no",
        tuple(group_batch_ids),
    ).fetchall()

    return {
        "root_batch_no": root_batch_no,
        "ok": not discrepancies,
        "batches": [dict(r) for r in batch_rows],
        "documents": [{
            "handover_no": d["handover_no"],
            "direction": d["direction"],
            "piece_count": d["piece_count"],
            "batch_no": d["batch_no"],
        } for d in group_docs],
        "discrepancies": [discrepancies[k] for k in sorted(discrepancies)],
    }


# ------------------------------------------------------------- 核对单

def create_check(conn: sqlite3.Connection, req: CheckRequest) -> dict:
    group = compute_group(conn, req.root_batch_no)
    check_no = "CHK-" + uuid.uuid4().hex[:12].upper()
    now = utc_now_iso()
    batch_versions = {b["batch_no"]: b["version"] for b in group["batches"]}
    handover_nos = sorted({d["handover_no"] for d in group["documents"]})

    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(
            "INSERT INTO checks (check_no, root_batch_no, batch_versions, handover_nos, "
            "discrepancies, ok, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                check_no,
                req.root_batch_no,
                json.dumps(batch_versions, ensure_ascii=False),
                json.dumps(handover_nos, ensure_ascii=False),
                json.dumps(group["discrepancies"], ensure_ascii=False),
                1 if group["ok"] else 0,
                now,
            ),
        )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise

    return {
        "check_no": check_no,
        "created_at": now,
        "root_batch_no": group["root_batch_no"],
        "ok": group["ok"],
        "batch_versions": batch_versions,
        "documents": group["documents"],
        "discrepancies": group["discrepancies"],
    }


def get_check(conn: sqlite3.Connection, check_no: str) -> dict:
    row = conn.execute("SELECT * FROM checks WHERE check_no = ?", (check_no,)).fetchone()
    if row is None:
        raise AppError(404, "CHECK_NOT_FOUND", f"核对单不存在: {check_no}")
    return {
        "check_no": row["check_no"],
        "root_batch_no": row["root_batch_no"],
        "batch_versions": json.loads(row["batch_versions"]),
        "handover_nos": json.loads(row["handover_nos"]),
        "discrepancies": json.loads(row["discrepancies"]),
        "ok": bool(row["ok"]),
        "created_at": row["created_at"],
    }


# ------------------------------------------------------------- 整组入仓

def _entry_payload(conn: sqlite3.Connection, entry: sqlite3.Row, replayed: bool) -> dict:
    docs = conn.execute(
        "SELECT handover_no, direction, piece_count, source_batch "
        "FROM entry_docs WHERE entry_id = ? ORDER BY handover_no, direction",
        (entry["id"],),
    ).fetchall()
    return {
        "result": "WAREHOUSED",
        "entry_id": entry["id"],
        "idempotency_key": entry["idempotency_key"],
        "check_no": entry["check_no"],
        "root_batch_no": entry["root_batch_no"],
        "replayed": replayed,
        "created_at": entry["created_at"],
        "documents": [dict(r) for r in docs],
    }


def confirm_entry(conn: sqlite3.Connection, req: ConfirmRequest, simulate_write_failure: bool) -> dict:
    # 1) 幂等：同一请求重传，直接返回原入仓结果
    existing = conn.execute(
        "SELECT * FROM entries WHERE idempotency_key = ?", (req.idempotency_key,)
    ).fetchone()
    if existing is not None:
        if existing["check_no"] != req.check_no:
            raise AppError(
                409, "IDEMPOTENCY_KEY_CONFLICT",
                "幂等键已用于其他核对单，不能复用",
                details=[{"idempotency_key": req.idempotency_key,
                          "original_check_no": existing["check_no"]}],
            )
        if not existing["replayed"]:
            conn.execute("UPDATE entries SET replayed = 1 WHERE id = ?", (existing["id"],))
            existing = conn.execute(
                "SELECT * FROM entries WHERE id = ?", (existing["id"],)
            ).fetchone()
        return _entry_payload(conn, existing, replayed=True)

    # 2) 核对单必须存在且核对通过
    check = conn.execute("SELECT * FROM checks WHERE check_no = ?", (req.check_no,)).fetchone()
    if check is None:
        raise AppError(404, "CHECK_NOT_FOUND", f"核对单不存在: {req.check_no}")
    if not check["ok"]:
        raise AppError(
            409, "CHECK_HAS_DISCREPANCIES",
            "核对单存在缺单或件数不符，不能入仓；请补报后重新核对",
            details=json.loads(check["discrepancies"]),
        )

    # 3) 重核判断：核对后组内任一批次换报（版本变化/缺失）-> 提示重核
    versions: Dict[str, int] = json.loads(check["batch_versions"])
    placeholders = ",".join("?" for _ in versions)
    current_rows = conn.execute(
        f"SELECT batch_no, version FROM staging_batches WHERE batch_no IN ({placeholders})",
        tuple(versions),
    ).fetchall()
    current = {r["batch_no"]: r["version"] for r in current_rows}
    stale = [
        {"batch_no": b, "checked_version": v, "current_version": current.get(b)}
        for b, v in versions.items() if current.get(b) != v
    ]
    if stale:
        raise AppError(
            409, "RECHECK_REQUIRED",
            "组内有批次已换报，请重新核对后再确认入仓",
            details=stale,
        )

    handover_nos: List[str] = json.loads(check["handover_nos"])
    now = utc_now_iso()

    # 4) 整组一个事务：任何失败全部回滚，组内批次仍留在暂存
    conn.execute("BEGIN IMMEDIATE")
    try:
        if simulate_write_failure:
            # 交给统一 except 回滚后再抛出，避免重复 ROLLBACK
            raise sqlite3.OperationalError("模拟写入失败（X-Simulate-Write-Failure: 1），事务已回滚")

        cur = conn.execute(
            "INSERT INTO entries (idempotency_key, check_no, root_batch_no, replayed, created_at) "
            "VALUES (?, ?, ?, 0, ?)",
            (req.idempotency_key, req.check_no, check["root_batch_no"], now),
        )
        entry_id = cur.lastrowid

        group_docs = conn.execute(
            "SELECT sd.handover_no, sd.direction, sd.piece_count, sb.batch_no AS source_batch "
            "FROM staging_docs sd JOIN staging_batches sb ON sb.id = sd.batch_id "
            f"WHERE sb.batch_no IN ({placeholders}) ORDER BY sd.handover_no, sd.direction",
            tuple(versions),
        ).fetchall()

        # 防御性校验：实际单据集合须与核对快照一致
        actual_handovers = {d["handover_no"] for d in group_docs}
        if actual_handovers != set(handover_nos):
            raise sqlite3.Error("组内单据集合与核对快照不一致，拒绝写入")

        conn.executemany(
            "INSERT INTO entry_docs (entry_id, handover_no, direction, piece_count, source_batch) "
            "VALUES (?, ?, ?, ?, ?)",
            [(entry_id, d["handover_no"], d["direction"], d["piece_count"], d["source_batch"])
             for d in group_docs],
        )

        # 入仓成功后清除组内暂存单据；被清空的暂存批整份移除
        conn.execute(
            f"DELETE FROM staging_docs WHERE batch_id IN "
            f"(SELECT id FROM staging_batches WHERE batch_no IN ({placeholders}))",
            tuple(versions),
        )
        conn.execute(
            f"DELETE FROM staging_batches WHERE batch_no IN ({placeholders})",
            tuple(versions),
        )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise

    entry = conn.execute("SELECT * FROM entries WHERE id = ?", (entry_id,)).fetchone()
    return _entry_payload(conn, entry, replayed=False)


def list_entries(conn: sqlite3.Connection) -> List[dict]:
    rows = conn.execute(
        "SELECT id, idempotency_key, check_no, root_batch_no, replayed, created_at "
        "FROM entries ORDER BY id"
    ).fetchall()
    return [dict(r) | {"replayed": bool(r["replayed"])} for r in rows]


# ------------------------------------------------------------- 下游查询

def query_handover(conn: sqlite3.Connection, handover_no: str) -> dict:
    rows = conn.execute(
        "SELECT ed.direction, ed.piece_count, ed.source_batch, "
        "e.id AS entry_id, e.idempotency_key, e.created_at AS warehoused_at "
        "FROM entry_docs ed JOIN entries e ON e.id = ed.entry_id "
        "WHERE ed.handover_no = ? ORDER BY ed.direction",
        (handover_no,),
    ).fetchall()
    if not rows:
        raise AppError(404, "HANDOVER_NOT_WAREHOUSED",
                        f"交接号 {handover_no} 尚无已入仓收发单")
    return {
        "handover_no": handover_no,
        "documents": [dict(r) for r in rows],
    }
