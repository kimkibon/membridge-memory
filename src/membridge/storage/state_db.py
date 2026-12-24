from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import time
from pathlib import Path
from typing import Any

STATE_SCHEMA_VERSION = 6
PROFILE_CHANGES_MAX_ROWS = 1000

MEMORY_STATE_COLUMNS = """(
    id TEXT PRIMARY KEY,
    logical_id TEXT NOT NULL,
    revision INTEGER NOT NULL DEFAULT 1,
    kind TEXT NOT NULL CHECK(kind IN ('atom', 'decision', 'moc', 'synthesis', 'procedural')),
    type TEXT,
    scope TEXT NOT NULL,
    summary TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN (
        'active', 'superseded', 'expired', 'archived', 'draft', 'needs_review'
    )),
    is_stale INTEGER NOT NULL DEFAULT 0 CHECK(is_stale IN (0, 1)),
    trust_level TEXT NOT NULL CHECK(trust_level IN (
        'user_direct', 'user_requested_revision', 'agent_generated', 'external_untrusted'
    )),
    taint_flags_json TEXT NOT NULL DEFAULT '[]',
    pinned INTEGER NOT NULL DEFAULT 0 CHECK(pinned IN (0, 1)),
    importance REAL NOT NULL DEFAULT 0.5 CHECK(importance BETWEEN 0.0 AND 1.0),
    access_count INTEGER NOT NULL DEFAULT 0,
    confirm_count INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL,
    event_time INTEGER NOT NULL,
    valid_from INTEGER,
    valid_until INTEGER,
    last_accessed_at INTEGER,
    last_confirmed_at INTEGER,
    source_path TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    verified_hash TEXT NOT NULL,
    integrity_status TEXT NOT NULL DEFAULT 'ok' CHECK(integrity_status IN (
        'ok', 'hash_mismatch', 'missing_file', 'parse_error'
    )),
    supersedes_json TEXT NOT NULL DEFAULT '[]',
    decision_json TEXT NOT NULL DEFAULT '{}',
    updated_at INTEGER NOT NULL
)"""

MEMORY_STATE_COLUMN_ORDER = [
    "id",
    "logical_id",
    "revision",
    "kind",
    "type",
    "scope",
    "summary",
    "status",
    "is_stale",
    "trust_level",
    "taint_flags_json",
    "pinned",
    "importance",
    "access_count",
    "confirm_count",
    "created_at",
    "event_time",
    "valid_from",
    "valid_until",
    "last_accessed_at",
    "last_confirmed_at",
    "source_path",
    "content_hash",
    "verified_hash",
    "integrity_status",
    "supersedes_json",
    "decision_json",
    "updated_at",
]


def memory_state_ddl(table_name: str = "memory_state") -> str:
    return f"CREATE TABLE IF NOT EXISTS {table_name} {MEMORY_STATE_COLUMNS};"


STATE_DDL = (
    """
CREATE TABLE IF NOT EXISTS daemon_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

INSERT OR IGNORE INTO daemon_meta(key, value) VALUES ('profile_version', '0');

CREATE TABLE IF NOT EXISTS profile_changes (
    version INTEGER PRIMARY KEY AUTOINCREMENT,
    memory_id TEXT NOT NULL,
    changed_at INTEGER NOT NULL
);

"""
    + memory_state_ddl()
    + """

CREATE INDEX IF NOT EXISTS idx_state_scope_status ON memory_state(scope, status, kind, is_stale);
CREATE INDEX IF NOT EXISTS idx_state_logical_rev ON memory_state(logical_id, revision DESC);
CREATE INDEX IF NOT EXISTS idx_state_pinned_status ON memory_state(pinned, status);
CREATE INDEX IF NOT EXISTS idx_state_valid_until ON memory_state(valid_until) WHERE valid_until IS NOT NULL;

CREATE TABLE IF NOT EXISTS memory_moc (
    moc_logical_id TEXT NOT NULL,
    memory_id TEXT NOT NULL,
    PRIMARY KEY (moc_logical_id, memory_id),
    FOREIGN KEY (memory_id) REFERENCES memory_state(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_memory_moc_mem ON memory_moc(memory_id);

CREATE TABLE IF NOT EXISTS memory_edges (
    source_id TEXT NOT NULL,
    target_id TEXT NOT NULL,
    relation TEXT NOT NULL CHECK(relation IN ('supersedes', 'derived_from', 'contradicts', 'depends_on')),
    reason TEXT,
    PRIMARY KEY (source_id, target_id, relation),
    FOREIGN KEY (source_id) REFERENCES memory_state(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_state_edges_target ON memory_edges(target_id, relation);

CREATE TABLE IF NOT EXISTS tombstones (
    id TEXT PRIMARY KEY,
    scope TEXT NOT NULL,
    content_hash TEXT,
    reason TEXT NOT NULL CHECK(reason IN ('retired', 'superseded', 'purged', 'external_delete')),
    purged_artifacts_json TEXT NOT NULL DEFAULT '[]',
    deleted_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS purge_jobs (
    job_id TEXT PRIMARY KEY,
    target_id TEXT NOT NULL,
    stage TEXT NOT NULL CHECK(stage IN ('queued', 'state_cleaned', 'index_rebuilt', 'done')),
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS synthesis_sources (
    synthesis_id TEXT NOT NULL,
    source_id TEXT NOT NULL,
    source_hash_at_build TEXT NOT NULL,
    is_stale INTEGER NOT NULL DEFAULT 0 CHECK(is_stale IN (0, 1)),
    PRIMARY KEY (synthesis_id, source_id),
    FOREIGN KEY (synthesis_id) REFERENCES memory_state(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_syn_source_id ON synthesis_sources(source_id);

CREATE TABLE IF NOT EXISTS wal_offsets (
    stream_name TEXT PRIMARY KEY,
    last_event_id TEXT NOT NULL,
    last_byte_offset INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS wal_commits (
    idempotency_key TEXT PRIMARY KEY,
    source_channel TEXT NOT NULL CHECK(source_channel IN ('wal', 'mcp', 'cli')),
    session_id TEXT,
    event_id TEXT,
    action TEXT NOT NULL CHECK(action IN (
        'ADD', 'SUPERSEDE', 'RETIRE', 'NOOP', 'DEFER', 'PIN', 'UNPIN', 'PURGE'
    )),
    result_memory_id TEXT,
    committed_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_wal_commits_mem ON wal_commits(result_memory_id);

CREATE TABLE IF NOT EXISTS staged_mutations (
    request_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    action TEXT NOT NULL CHECK(action IN ('SUPERSEDE', 'RETIRE')),
    target_id TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_staged_session ON staged_mutations(session_id);

CREATE TABLE IF NOT EXISTS pending_revisions (
    revision_id TEXT PRIMARY KEY,
    tier TEXT NOT NULL CHECK(tier IN ('batch_digest', 'hard_hitl')),
    action TEXT NOT NULL CHECK(action IN (
        'ADD', 'SUPERSEDE', 'RETIRE', 'MERGE', 'ARCHIVE', 'PIN', 'SKILL_ACTIVATE', 'PURGE', 'EDGE_ADD'
    )),
    target_id TEXT,
    target_hash TEXT,
    candidate_payload_json TEXT NOT NULL,
    reason TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending', 'approved', 'rejected', 'expired')),
    created_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    resolved_at INTEGER
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_pending_active_target
    ON pending_revisions(target_id)
    WHERE status = 'pending' AND target_id IS NOT NULL;

-- v0.11 host-judge 모드: WAL 원문 레코드를 Judge 대기열에 적재하고 에이전트가 판정 결과를 제출한다
CREATE TABLE IF NOT EXISTS judge_queue (
    event_id TEXT PRIMARY KEY,
    record_json TEXT NOT NULL,
    enqueued_at INTEGER NOT NULL
);

-- v0.12(cycle 2): LLM Judge 실패/예산 초과/DEFER로 보류된 원문 레코드(재판정 대기, WAL 회전과 무관하게 보존)
CREATE TABLE IF NOT EXISTS deferred_judge (
    event_id TEXT PRIMARY KEY,
    record_json TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    deferred_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_deferred_updated ON deferred_judge(updated_at);

-- v0.13: ingest 커넥터/CLI 중복 방지 매핑 (source + source_ref -> memory_id)
CREATE TABLE IF NOT EXISTS ingest_sources (
    source TEXT NOT NULL,
    source_ref TEXT NOT NULL,
    memory_id TEXT NOT NULL,
    author TEXT NOT NULL,
    ingested_at INTEGER NOT NULL,
    PRIMARY KEY (source, source_ref)
);
CREATE INDEX IF NOT EXISTS idx_ingest_sources_memory ON ingest_sources(memory_id);
"""
)


def connect_state_db(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 5000;")
    conn.execute("PRAGMA journal_mode = WAL;")
    conn.execute("PRAGMA synchronous = FULL;")
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("PRAGMA secure_delete = ON;")
    conn.executescript(STATE_DDL)
    _migrate_state_schema(conn)
    # 마이그레이션 테이블 재구성으로 사라진 인덱스를 복구한다(전부 IF NOT EXISTS).
    conn.executescript(STATE_DDL)
    conn.execute(f"PRAGMA user_version = {STATE_SCHEMA_VERSION};")
    return conn


def _migrate_state_schema(conn: sqlite3.Connection) -> None:
    """v0.7(state v3): pending_revisions.action CHECK에 EDGE_ADD를 추가한다(기존 DB는 테이블 재구성)."""
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'pending_revisions'"
    ).fetchone()
    if row is not None and "EDGE_ADD" not in str(row[0] or ""):
        conn.execute("ALTER TABLE pending_revisions RENAME TO pending_revisions_legacy")
        conn.execute("DROP INDEX IF EXISTS idx_pending_active_target")
        conn.executescript(STATE_DDL)
        conn.execute(
            """
            INSERT INTO pending_revisions(
                revision_id, tier, action, target_id, target_hash,
                candidate_payload_json, reason, status, created_at, expires_at, resolved_at
            )
            SELECT revision_id, tier, action, target_id, target_hash,
                   candidate_payload_json, reason, status, created_at, expires_at, resolved_at
            FROM pending_revisions_legacy
            """
        )
        conn.execute("DROP TABLE pending_revisions_legacy")

    # v0.12(state v5): kind='decision' + decision_json 컬럼. CHECK 제약 변경은 SQLite에서
    # ALTER가 불가하므로 memory_state를 새 테이블로 복사·교체한다(FK 자식 테이블은 이름으로 참조).
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'memory_state'"
    ).fetchone()
    if row is None:
        return
    table_sql = str(row[0] or "")
    cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(memory_state)").fetchall()}
    if "'decision'" in table_sql and "decision_json" in cols:
        return

    select_exprs: list[str] = []
    for col in MEMORY_STATE_COLUMN_ORDER:
        if col in cols:
            select_exprs.append(col)
        elif col == "decision_json":
            select_exprs.append("'{}'")
        else:
            select_exprs.append("NULL")
    conn.execute("PRAGMA foreign_keys = OFF")
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute("DROP TABLE IF EXISTS memory_state_v5")
        conn.execute(memory_state_ddl("memory_state_v5"))
        conn.execute(
            f"INSERT INTO memory_state_v5({','.join(MEMORY_STATE_COLUMN_ORDER)}) "
            f"SELECT {','.join(select_exprs)} FROM memory_state"
        )
        conn.execute("DROP TABLE memory_state")
        conn.execute("ALTER TABLE memory_state_v5 RENAME TO memory_state")
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        conn.execute("PRAGMA foreign_keys = ON")
        raise
    conn.execute("PRAGMA foreign_keys = ON")


def canonical_json(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def event_checksum(record: dict[str, Any]) -> str:
    """이벤트 레코드(checksum 제외)의 sha256 체크섬."""
    body = {k: v for k, v in record.items() if k != "checksum"}
    return hashlib.sha256(canonical_json(body).encode("utf-8")).hexdigest()


def append_state_event(log_path: Path, event_type: str, memory_id: str, fields: dict[str, Any]) -> None:
    """state.db 손실 복구용 경량 이벤트 로그(본문·시크릿 제외) 기록. 각 줄에 sha256 체크섬 포함."""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    record: dict[str, Any] = {"ts": int(time.time()), "event_type": event_type, "id": memory_id, "fields": fields}
    record["checksum"] = event_checksum(record)
    with open(log_path, "a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")
        f.flush()
        os.fsync(f.fileno())
