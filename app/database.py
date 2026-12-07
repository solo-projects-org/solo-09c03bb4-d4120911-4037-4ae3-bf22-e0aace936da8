"""SQLite 连接管理与表结构。

表说明：
- staging_batches : 暂存批（班次下整份报送/换报，每次换报 version 自增）
- staging_docs    : 暂存批内交接单（同方向同交接号全库只允许一张有效单）
- checks          : 数据员核对结果快照（按批次版本固化；撤回会令相关核对单失效）
- entries         : 确认后的入仓结果（按幂等键可重传；entry_no 为业务入仓号；
                    withdrawn_at 非空表示整组已按来源批撤回暂存）
- entry_docs      : 入仓结果包含的收发单，供下游按交接号查询；撤回时原始单据
                    归档到 withdrawals.result_json 后从本表移除
- withdrawals     : 撤回记录（入仓号 -> 每个来源批的目标批号/班次映射、原退回结果快照）

升级兼容：旧库缺少新列时由 init_db() 自动 ALTER/回填，沿用已有 SQLite 库，
历史入仓数据无需重报即可被撤回。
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
    created_at        TEXT NOT NULL,
    invalidated_at    TEXT,                   -- 撤回导致快照失效的时间（NULL=仍有效）
    invalid_reason    TEXT                    -- 失效原因，如 WITHDRAWN_ENTRY
);

CREATE TABLE IF NOT EXISTS entries (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    entry_no         TEXT,                    -- 业务入仓号 ENT-XXXXXXXXXXXX（历史行回填）
    idempotency_key  TEXT NOT NULL UNIQUE,
    check_no         TEXT NOT NULL,
    root_batch_no    TEXT NOT NULL,
    replayed         INTEGER NOT NULL DEFAULT 0,
    created_at       TEXT NOT NULL,
    withdrawn_at     TEXT,                    -- 整组撤回时间（NULL=当前有效入仓）
    withdraw_id      INTEGER REFERENCES withdrawals(id)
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

CREATE TABLE IF NOT EXISTS withdrawals (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    withdraw_no    TEXT NOT NULL UNIQUE,      -- 撤回单号 WD-XXXXXXXXXXXX
    entry_id       INTEGER NOT NULL UNIQUE REFERENCES entries(id),
    mapping_json   TEXT NOT NULL,            -- JSON: 规范化后的来源批->目标批映射
    result_json    TEXT NOT NULL,             -- JSON: 首次撤回的完整退回结果（重传原样返回）
    replay_count   INTEGER NOT NULL DEFAULT 0,
    created_at     TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_staging_docs_batch ON staging_docs(batch_id);
CREATE INDEX IF NOT EXISTS idx_entry_docs_handover ON entry_docs(handover_no);
-- 撤回相关新列/索引在 _migrate() 中创建：旧库需先 ALTER 补列再建索引。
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


def _table_columns(conn: sqlite3.Connection, table: str) -> set:
    return {row["name"] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}


def _migrate(conn: sqlite3.Connection) -> None:
    """对旧版数据库做增量迁移（CREATE TABLE IF NOT EXISTS 不会改已有表）。"""
    entry_cols = _table_columns(conn, "entries")
    if entry_cols and "entry_no" not in entry_cols:
        conn.execute("ALTER TABLE entries ADD COLUMN entry_no TEXT")
    if entry_cols and "withdrawn_at" not in entry_cols:
        conn.execute("ALTER TABLE entries ADD COLUMN withdrawn_at TEXT")
    if entry_cols and "withdraw_id" not in entry_cols:
        conn.execute("ALTER TABLE entries ADD COLUMN withdraw_id INTEGER")

    # 历史入仓行回填业务入仓号：用主键生成确定性的 12 位十六进制号，保证唯一
    legacy = conn.execute(
        "SELECT id FROM entries WHERE entry_no IS NULL OR entry_no = '' ORDER BY id"
    ).fetchall()
    for row in legacy:
        conn.execute(
            "UPDATE entries SET entry_no = ? WHERE id = ?",
            (f"ENT-{row['id']:012X}", row["id"]),
        )

    check_cols = _table_columns(conn, "checks")
    if check_cols and "invalidated_at" not in check_cols:
        conn.execute("ALTER TABLE checks ADD COLUMN invalidated_at TEXT")
    if check_cols and "invalid_reason" not in check_cols:
        conn.execute("ALTER TABLE checks ADD COLUMN invalid_reason TEXT")

    # 索引在回填之后创建，避免历史 entry_no 为空时的歧义
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_entries_entry_no ON entries(entry_no)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_entries_withdrawn ON entries(withdrawn_at)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_checks_invalidated ON checks(invalidated_at)")


def init_db() -> None:
    conn = get_connection()
    try:
        conn.executescript(SCHEMA)
        _migrate(conn)
    finally:
        conn.close()
