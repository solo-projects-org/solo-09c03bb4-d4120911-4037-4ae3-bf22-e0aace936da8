"""SQLite 连接管理与表结构。

表说明：
- staging_batches : 暂存批（班次下整份报送/换报，每次换报 version 自增）
- staging_docs    : 暂存批内交接单（同方向同交接号全库只允许一张有效单）
- checks          : 数据员核对结果快照（按批次版本固化）
- entries         : 确认后的入仓结果（按幂等键可重传）
- entry_docs      : 入仓结果包含的收发单，供下游按交接号查询
"""
import sqlite3
from datetime import datetime, timezone
from typing import Iterator

from .config import get_db_path

SCHEMA = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS staging_batches (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_no     TEXT NOT NULL UNIQUE,
    shift_no     TEXT NOT NULL,
    version      INTEGER NOT NULL DEFAULT 1,
    created_at   TEXT NOT NULL,
    updated_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS staging_docs (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id     INTEGER NOT NULL REFERENCES staging_batches(id) ON DELETE CASCADE,
    handover_no  TEXT NOT NULL,
    direction    TEXT NOT NULL CHECK (direction IN ('SEND', 'RECV')),
    piece_count  INTEGER NOT NULL CHECK (piece_count > 0),
    updated_at   TEXT NOT NULL,
    UNIQUE (direction, handover_no)
);

CREATE TABLE IF NOT EXISTS checks (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    check_no          TEXT NOT NULL UNIQUE,
    root_batch_no     TEXT NOT NULL,
    batch_versions    TEXT NOT NULL,          -- JSON: {batch_no: version}
    handover_nos      TEXT NOT NULL,          -- JSON: [handover_no, ...]
    discrepancies     TEXT NOT NULL,          -- JSON: 缺单/件数不符明细
    ok                INTEGER NOT NULL,
    created_at        TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS entries (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    idempotency_key  TEXT NOT NULL UNIQUE,
    check_no         TEXT NOT NULL,
    root_batch_no    TEXT NOT NULL,
    replayed         INTEGER NOT NULL DEFAULT 0,
    created_at       TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS entry_docs (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    entry_id     INTEGER NOT NULL REFERENCES entries(id),
    handover_no  TEXT NOT NULL,
    direction    TEXT NOT NULL,
    piece_count  INTEGER NOT NULL,
    source_batch TEXT NOT NULL,
    UNIQUE (direction, handover_no)
);

CREATE INDEX IF NOT EXISTS idx_staging_docs_batch ON staging_docs(batch_id);
CREATE INDEX IF NOT EXISTS idx_entry_docs_handover ON entry_docs(handover_no);
"""


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def get_connection() -> sqlite3.Connection:
    conn = sqlite3.connect(get_db_path(), timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 30000")
    return conn


def get_db() -> Iterator[sqlite3.Connection]:
    """FastAPI 依赖：请求结束关闭连接。"""
    conn = get_connection()
    try:
        yield conn
    finally:
        conn.close()


def init_db() -> None:
    conn = get_connection()
    try:
        conn.executescript(SCHEMA)
    finally:
        conn.close()
