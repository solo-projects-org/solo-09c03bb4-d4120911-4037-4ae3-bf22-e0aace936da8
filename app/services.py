"""业务逻辑层。

关键规则：
1. 同方向同交接号全库只允许一张有效单（暂存之间、暂存与有效入仓之间均检查）。
2. 最小批次组：从起始批的每张单出发，沿“同交接号、对侧方向、件数相同”的配对
   关系做 BFS 闭包，对侧单所属批次自动并入，直到不再引入新批次。
3. 对侧缺单或件数不符 -> 记录交接号级差异，单据继续留在暂存，不允许确认入仓。
4. 核对单固化批次版本快照；确认时任一关联批次已换报（版本变化）-> 要求重核；
   所属入仓组被撤回后，旧核对单一律失效（CHECK_INVALIDATED），与是否沿用原批号无关。
5. 确认入仓在一个事务内整组写入；任何写入失败整组回滚，仍留在暂存。
6. 幂等键重传：直接返回首次的入仓结果，不重复写库；若该入仓已撤回，返回原入仓号、
   原单据归档并标记 withdrawn=true。
7. 撤回按入仓号进行：请求必须为入仓时的每个来源批指定目标批号与班次；映射缺漏/多余/
   目标批号重复/目标批被占用均整组拒绝。撤回与恢复在同一事务内完成，失败全量回滚；
   撤回后原单退出现行交接号查询与已入仓同号检查，原单归档可查、可随原确认请求重传返回。
8. 撤回请求按“入仓号 + 规范化映射”幂等：同映射重传返回原退回结果（replayed=true），
   换映射返回 409 WITHDRAW_MAPPING_CONFLICT。
"""
import json
import sqlite3
import uuid
from typing import Dict, List, Optional, Set, Tuple

from .database import utc_now_iso
from .errors import AppError
from .schemas import BatchSubmitRequest, CheckRequest, ConfirmRequest, WithdrawRequest

OPPOSITE = {"SEND": "RECV", "RECV": "SEND"}


def _new_business_no(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12].upper()}"


def _entry_no_exists(conn: sqlite3.Connection, entry_no: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM entries WHERE entry_no = ?", (entry_no,)
    ).fetchone() is not None


def _generate_entry_no(conn: sqlite3.Connection) -> str:
    for _ in range(5):
        candidate = _new_business_no("ENT")
        if not _entry_no_exists(conn, candidate):
            return candidate
    # 极端情况下退化为 uuid 全量，仍唯一
    return f"ENT-{uuid.uuid4().hex.upper()}"


def resolve_entry(conn: sqlite3.Connection, entry_ref: str) -> sqlite3.Row:
    """按入仓号（ENT-...）或数字 entry_id 解析入仓记录。"""
    ref = str(entry_ref).strip()
    row = None
    if ref.isdigit():
        # 路径传数字时按主键 entry_id 解析
        row = conn.execute("SELECT * FROM entries WHERE id = ?", (int(ref),)).fetchone()
    if row is None:
        # 业务入仓号 ENT-XXXXXXXXXXXX（历史回填形如 ENT-000000000001）
        row = conn.execute("SELECT * FROM entries WHERE entry_no = ?", (ref,)).fetchone()
    if row is None:
        raise AppError(404, "ENTRY_NOT_FOUND", f"入仓号不存在: {entry_ref}")
    return row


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
                "WHERE ed.direction = ? AND ed.handover_no = ? AND e.withdrawn_at IS NULL",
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
    invalidated_at = row["invalidated_at"] if "invalidated_at" in row.keys() else None
    return {
        "check_no": row["check_no"],
        "root_batch_no": row["root_batch_no"],
        "batch_versions": json.loads(row["batch_versions"]),
        "handover_nos": json.loads(row["handover_nos"]),
        "discrepancies": json.loads(row["discrepancies"]),
        "ok": bool(row["ok"]),
        "created_at": row["created_at"],
        "invalidated": bool(invalidated_at),
        "invalidated_at": invalidated_at,
        "invalid_reason": row["invalid_reason"] if "invalid_reason" in row.keys() else None,
    }


# ------------------------------------------------------------- 整组入仓

def _entry_payload(conn: sqlite3.Connection, entry: sqlite3.Row, replayed: bool) -> dict:
    withdrawn_at = entry["withdrawn_at"] if "withdrawn_at" in entry.keys() else None
    payload = {
        "result": "WAREHOUSED",
        "entry_id": entry["id"],
        "entry_no": entry["entry_no"] if "entry_no" in entry.keys() else None,
        "idempotency_key": entry["idempotency_key"],
        "check_no": entry["check_no"],
        "root_batch_no": entry["root_batch_no"],
        "replayed": replayed,
        "withdrawn": bool(withdrawn_at),
        "withdrawn_at": withdrawn_at,
        "created_at": entry["created_at"],
    }

    if withdrawn_at:
        # 撤回时原始 entry_docs 已归档到 withdrawals.result_json，
        # 原确认请求重传据此返回“原入仓号 + 原单据”并标明已撤回。
        wd = conn.execute(
            "SELECT withdraw_no, result_json FROM withdrawals WHERE entry_id = ?",
            (entry["id"],),
        ).fetchone()
        archived = json.loads(wd["result_json"]) if wd is not None else {}
        payload["withdraw_no"] = wd["withdraw_no"] if wd is not None else None
        payload["documents"] = archived.get("documents", [])
        payload["mapping"] = archived.get("mapping", [])
        payload["restored_batches"] = archived.get("restored_batches", [])
    else:
        docs = conn.execute(
            "SELECT handover_no, direction, piece_count, source_batch "
            "FROM entry_docs WHERE entry_id = ? ORDER BY handover_no, direction",
            (entry["id"],),
        ).fetchall()
        payload["withdraw_no"] = None
        payload["documents"] = [dict(r) for r in docs]
    return payload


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
    invalidated_at = check["invalidated_at"] if "invalidated_at" in check.keys() else None
    if invalidated_at:
        raise AppError(
            409, "CHECK_INVALIDATED",
            "该核对单所属入仓组已被撤回，核对快照已失效；请对恢复后的批次重新核对",
            details=[{
                "check_no": req.check_no,
                "invalidated_at": invalidated_at,
                "reason": check["invalid_reason"] if "invalid_reason" in check.keys() else None,
            }],
        )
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

        entry_no = _generate_entry_no(conn)
        cur = conn.execute(
            "INSERT INTO entries (entry_no, idempotency_key, check_no, root_batch_no, replayed, created_at) "
            "VALUES (?, ?, ?, ?, 0, ?)",
            (entry_no, req.idempotency_key, req.check_no, check["root_batch_no"], now),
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
        "SELECT id, entry_no, idempotency_key, check_no, root_batch_no, replayed, "
        "created_at, withdrawn_at, withdraw_id FROM entries ORDER BY id"
    ).fetchall()
    return [{
        "entry_id": r["id"],
        "entry_no": r["entry_no"],
        "idempotency_key": r["idempotency_key"],
        "check_no": r["check_no"],
        "root_batch_no": r["root_batch_no"],
        "replayed": bool(r["replayed"]),
        "withdrawn": bool(r["withdrawn_at"]),
        "withdrawn_at": r["withdrawn_at"],
        "created_at": r["created_at"],
    } for r in rows]


def get_entry(conn: sqlite3.Connection, entry_ref: str) -> dict:
    """入仓单详情：有效入仓返回 entry_docs；已撤回返回归档原单与退回映射。"""
    entry = resolve_entry(conn, entry_ref)
    return _entry_payload(conn, entry, replayed=False)


# ------------------------------------------------------------- 下游查询

def query_handover(conn: sqlite3.Connection, handover_no: str) -> dict:
    rows = conn.execute(
        "SELECT ed.direction, ed.piece_count, ed.source_batch, "
        "e.id AS entry_id, e.entry_no, e.idempotency_key, e.created_at AS warehoused_at "
        "FROM entry_docs ed JOIN entries e ON e.id = ed.entry_id "
        "WHERE ed.handover_no = ? AND e.withdrawn_at IS NULL ORDER BY ed.direction",
        (handover_no,),
    ).fetchall()
    if not rows:
        raise AppError(404, "HANDOVER_NOT_WAREHOUSED",
                        f"交接号 {handover_no} 尚无有效已入仓收发单（可能已整组撤回）")
    return {
        "handover_no": handover_no,
        "documents": [dict(r) for r in rows],
    }


# ------------------------------------------------------------- 整组撤回

def _canonical_mapping(req: WithdrawRequest) -> List[Dict[str, str]]:
    """规范化映射：去除空白并按来源批号排序，保证同映射重传签名一致。"""
    items = [
        {
            "source_batch_no": m.source_batch_no.strip(),
            "target_batch_no": m.target_batch_no.strip(),
            "shift_no": m.shift_no.strip(),
        }
        for m in req.mappings
    ]
    return sorted(items, key=lambda x: x["source_batch_no"])


def _mapping_signature(mapping: List[Dict[str, str]]) -> str:
    return json.dumps(mapping, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _invalidate_checks(conn: sqlite3.Connection, source_batches: List[str], now: str) -> List[str]:
    """撤回前快照覆盖任一来源批的核对单全部失效（含未被使用的旧核对单）。

    只处理当前仍有效（invalidated_at IS NULL）的核对单；撤回之后新建的核对单不受影响，
    其他入仓组的无关核对单因批次键不相交而保持有效。
    """
    source_set = set(source_batches)
    rows = conn.execute(
        "SELECT id, check_no, batch_versions FROM checks WHERE invalidated_at IS NULL"
    ).fetchall()
    hit_ids: List[int] = []
    hit_nos: List[str] = []
    for r in rows:
        try:
            versions = json.loads(r["batch_versions"])
        except (ValueError, TypeError):
            continue
        if set(versions.keys()) & source_set:
            hit_ids.append(r["id"])
            hit_nos.append(r["check_no"])
    if hit_ids:
        conn.executemany(
            "UPDATE checks SET invalidated_at = ?, invalid_reason = 'WITHDRAWN_ENTRY' WHERE id = ?",
            [(now, cid) for cid in hit_ids],
        )
    return hit_nos


def withdraw_entry(conn: sqlite3.Connection, entry_ref: str, req: WithdrawRequest,
                   simulate_write_failure: bool = False) -> dict:
    """按入仓号把整组原单退回暂存，并按来源批映射恢复为目标批。

    撤回与恢复在同一个 BEGIN IMMEDIATE 事务内提交：任一校验/写入失败全部回滚，
    原入仓数据照常可查、暂存不增。
    """
    mapping = _canonical_mapping(req)
    if not mapping:
        raise AppError(
            422, "WITHDRAW_MAPPING_REQUIRED",
            "撤回映射不能为空：必须为入仓时的每个来源批指定目标批号和班次",
        )
    # 先解析入仓号：不存在直接 404（无需开写事务）
    entry = resolve_entry(conn, entry_ref)
    now = utc_now_iso()

    conn.execute("BEGIN IMMEDIATE")
    try:
        entry = conn.execute("SELECT * FROM entries WHERE id = ?", (entry["id"],)).fetchone()

        # 1) 已撤回：按映射幂等。同映射返回首次退回结果；换映射拒绝。
        if entry["withdrawn_at"]:
            wd = conn.execute(
                "SELECT * FROM withdrawals WHERE entry_id = ?", (entry["id"],)
            ).fetchone()
            if wd is None:
                raise sqlite3.Error("撤回记录缺失，entries/withdrawals 数据不一致")
            stored_mapping = json.loads(wd["mapping_json"])
            if _mapping_signature(stored_mapping) != _mapping_signature(mapping):
                raise AppError(
                    409, "WITHDRAW_MAPPING_CONFLICT",
                    "该入仓单已按原映射撤回；重传须使用相同映射，更换映射不予接受",
                    details=[{
                        "entry_id": entry["id"],
                        "entry_no": entry["entry_no"],
                        "withdraw_no": wd["withdraw_no"],
                        "original_mapping": stored_mapping,
                        "incoming_mapping": mapping,
                    }],
                )
            conn.execute(
                "UPDATE withdrawals SET replay_count = replay_count + 1 WHERE id = ?",
                (wd["id"],),
            )
            conn.execute("COMMIT")
            result = json.loads(wd["result_json"])
            result["replayed"] = True
            result["replay_count"] = int(wd["replay_count"]) + 1
            return result

        # 2) 映射必须与入仓时的来源批集合严格一一对应（缺漏/多余/来源重复整组拒绝）
        source_rows = conn.execute(
            "SELECT source_batch, COUNT(*) AS doc_count FROM entry_docs "
            "WHERE entry_id = ? GROUP BY source_batch ORDER BY source_batch",
            (entry["id"],),
        ).fetchall()
        sources = [r["source_batch"] for r in source_rows]
        source_set = set(sources)
        incoming_sources = [m["source_batch_no"] for m in mapping]
        incoming_set = set(incoming_sources)

        mismatch: List[dict] = []
        for src in sources:
            if src not in incoming_set:
                mismatch.append({
                    "issue": "MISSING_SOURCE_MAPPING",
                    "source_batch_no": src,
                    "message": f"入仓来源批 {src} 缺少目标批号/班次映射",
                })
        for src in incoming_sources:
            if src not in source_set:
                mismatch.append({
                    "issue": "EXTRA_SOURCE_MAPPING",
                    "source_batch_no": src,
                    "message": f"映射来源批 {src} 不属于该入仓单的入仓来源",
                })
        seen_sources: Set[str] = set()
        for src in incoming_sources:
            if src in seen_sources:
                mismatch.append({
                    "issue": "DUPLICATE_SOURCE_MAPPING",
                    "source_batch_no": src,
                    "message": f"来源批 {src} 的映射重复",
                })
            seen_sources.add(src)
        if mismatch:
            raise AppError(
                422, "WITHDRAW_MAPPING_MISMATCH",
                "撤回映射与入仓来源批不一致（缺漏/多余/重复），整组拒绝",
                details=mismatch,
            )

        # 3) 目标批号在请求内不得重复
        target_owner: Dict[str, str] = {}
        dup_targets: List[dict] = []
        for m in mapping:
            target = m["target_batch_no"]
            if target in target_owner:
                dup_targets.append({
                    "issue": "DUPLICATE_TARGET_BATCH",
                    "target_batch_no": target,
                    "source_batch_no": target_owner[target],
                    "also_mapped_from": m["source_batch_no"],
                    "message": f"目标批号 {target} 被多个来源批映射",
                })
            else:
                target_owner[target] = m["source_batch_no"]
        if dup_targets:
            raise AppError(
                422, "DUPLICATE_TARGET_BATCH_IN_PAYLOAD",
                "多个来源批映射到同一目标批号，整组拒绝",
                details=dup_targets,
            )

        # 4) 目标批号不得已被暂存批占用（原批号在入仓时已随组删除，故可空闲沿用）
        occupied: List[dict] = []
        for target in sorted(target_owner):
            row = conn.execute(
                "SELECT batch_no, shift_no, version FROM staging_batches WHERE batch_no = ?",
                (target,),
            ).fetchone()
            if row is not None:
                occupied.append({
                    "issue": "TARGET_BATCH_OCCUPIED",
                    "target_batch_no": target,
                    "held_shift_no": row["shift_no"],
                    "version": row["version"],
                    "message": f"目标批号 {target} 已被暂存批占用",
                })
        if occupied:
            raise AppError(
                409, "TARGET_BATCH_OCCUPIED",
                "目标批号已存在于暂存，撤回整组拒绝；请改用空闲批号",
                details=occupied,
            )

        # 5) 防御性冲突检查：恢复单据键不得与现存暂存单冲突（正常流程由入仓同号检查保证）
        restored_keys = conn.execute(
            "SELECT DISTINCT direction, handover_no FROM entry_docs WHERE entry_id = ?",
            (entry["id"],),
        ).fetchall()
        key_conflicts: List[dict] = []
        for k in restored_keys:
            held = conn.execute(
                "SELECT sb.batch_no AS held_by FROM staging_docs sd "
                "JOIN staging_batches sb ON sb.id = sd.batch_id "
                "WHERE sd.direction = ? AND sd.handover_no = ?",
                (k["direction"], k["handover_no"]),
            ).fetchone()
            if held is not None:
                key_conflicts.append({
                    "direction": k["direction"],
                    "handover_no": k["handover_no"],
                    "held_by": held["held_by"],
                    "location": "STAGING",
                })
        if key_conflicts:
            raise AppError(
                409, "DOC_CONFLICT",
                "恢复单据与现存暂存单同方向同交接号冲突，整组拒绝",
                details=key_conflicts,
            )

        if simulate_write_failure:
            # 模拟失败：下方任何写入均未发生；此处主动抛错走统一回滚
            raise sqlite3.OperationalError(
                "模拟撤回写入失败（X-Simulate-Write-Failure: 1），事务已回滚"
            )

        # 6) 让撤回前覆盖这些来源批的核对单全部失效
        invalidated_checks = _invalidate_checks(conn, sources, now)

        # 7) 归档原始单据（按入仓时的来源分批），随后从活跃入仓表移除
        original_docs = conn.execute(
            "SELECT handover_no, direction, piece_count, source_batch "
            "FROM entry_docs WHERE entry_id = ? "
            "ORDER BY source_batch, handover_no, direction",
            (entry["id"],),
        ).fetchall()
        original_docs_list = [dict(r) for r in original_docs]

        withdraw_no = _new_business_no("WD")
        cur_wd = conn.execute(
            "INSERT INTO withdrawals (withdraw_no, entry_id, mapping_json, result_json, "
            "replay_count, created_at) VALUES (?, ?, ?, '{}', 0, ?)",
            (withdraw_no, entry["id"], json.dumps(mapping, ensure_ascii=False), now),
        )
        withdraw_id = cur_wd.lastrowid
        conn.execute(
            "UPDATE entries SET withdrawn_at = ?, withdraw_id = ? WHERE id = ?",
            (now, withdraw_id, entry["id"]),
        )

        # 8) 按映射逐批恢复暂存批及其全部原单（与撤回标记同一事务提交）
        restored_batches: List[dict] = []
        for m in mapping:
            cur_b = conn.execute(
                "INSERT INTO staging_batches (batch_no, shift_no, version, created_at, updated_at) "
                "VALUES (?, ?, 1, ?, ?)",
                (m["target_batch_no"], m["shift_no"], now, now),
            )
            batch_id = cur_b.lastrowid
            docs = conn.execute(
                "SELECT handover_no, direction, piece_count FROM entry_docs "
                "WHERE entry_id = ? AND source_batch = ? "
                "ORDER BY handover_no, direction",
                (entry["id"], m["source_batch_no"]),
            ).fetchall()
            conn.executemany(
                "INSERT INTO staging_docs (batch_id, handover_no, direction, piece_count, updated_at) "
                "VALUES (?, ?, ?, ?, ?)",
                [(batch_id, d["handover_no"], d["direction"], d["piece_count"], now)
                 for d in docs],
            )
            restored_batches.append({
                "source_batch_no": m["source_batch_no"],
                "batch_no": m["target_batch_no"],
                "target_batch_no": m["target_batch_no"],
                "shift_no": m["shift_no"],
                "version": 1,
                "document_count": len(docs),
            })

        # 撤回的单据退出现行入仓查询/同号检查：活跃入仓明细移除（原件已归档）
        conn.execute("DELETE FROM entry_docs WHERE entry_id = ?", (entry["id"],))

        result = {
            "result": "WITHDRAWN",
            "withdraw_no": withdraw_no,
            "entry_id": entry["id"],
            "entry_no": entry["entry_no"],
            "idempotency_key": entry["idempotency_key"],
            "check_no": entry["check_no"],
            "root_batch_no": entry["root_batch_no"],
            "replayed": False,
            "replay_count": 0,
            "withdrawn_at": now,
            "mapping": mapping,
            "restored_batches": restored_batches,
            "invalidated_checks": invalidated_checks,
            "documents": original_docs_list,
        }
        conn.execute(
            "UPDATE withdrawals SET result_json = ? WHERE id = ?",
            (json.dumps(result, ensure_ascii=False), withdraw_id),
        )
        conn.execute("COMMIT")
        return result
    except AppError:
        conn.execute("ROLLBACK")
        raise
    except Exception:
        conn.execute("ROLLBACK")
        raise
