from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Optional

from membridge.storage.tokenizer import tokenize_ko_en

try:
    import sqlite_vec  # type: ignore
except ImportError:  # pragma: no cover
    sqlite_vec = None


def build_index_ddl(embedding_dim: int = 1024, enable_vec: bool = True) -> str:
    vec_ddl = (
        f"""
CREATE VIRTUAL TABLE IF NOT EXISTS active_vec USING vec0(
    doc_rowid INTEGER PRIMARY KEY,
    scope TEXT PARTITION KEY,
    embedding FLOAT[{embedding_dim}]
);
"""
        if enable_vec
        else ""
    )

    return f"""
CREATE TABLE IF NOT EXISTS index_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS active_memories (
    doc_rowid INTEGER PRIMARY KEY,
    id TEXT NOT NULL UNIQUE,
    logical_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    type TEXT,
    scope TEXT NOT NULL,
    is_stale INTEGER NOT NULL DEFAULT 0,
    summary TEXT NOT NULL,
    body_text TEXT NOT NULL,
    summary_tokens TEXT NOT NULL,
    body_tokens TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    updated_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_active_scope_kind ON active_memories(scope, kind, is_stale);

CREATE VIRTUAL TABLE IF NOT EXISTS active_fts USING fts5(
    summary_tokens,
    body_tokens,
    content='active_memories',
    content_rowid='doc_rowid',
    tokenize='unicode61'
);

CREATE TRIGGER IF NOT EXISTS trg_active_memories_ai AFTER INSERT ON active_memories BEGIN
    INSERT INTO active_fts(rowid, summary_tokens, body_tokens)
    VALUES (new.doc_rowid, new.summary_tokens, new.body_tokens);
END;

CREATE TRIGGER IF NOT EXISTS trg_active_memories_ad AFTER DELETE ON active_memories BEGIN
    INSERT INTO active_fts(active_fts, rowid, summary_tokens, body_tokens)
    VALUES ('delete', old.doc_rowid, old.summary_tokens, old.body_tokens);
END;

CREATE TRIGGER IF NOT EXISTS trg_active_memories_au AFTER UPDATE ON active_memories BEGIN
    INSERT INTO active_fts(active_fts, rowid, summary_tokens, body_tokens)
    VALUES ('delete', old.doc_rowid, old.summary_tokens, old.body_tokens);
    INSERT INTO active_fts(rowid, summary_tokens, body_tokens)
    VALUES (new.doc_rowid, new.summary_tokens, new.body_tokens);
END;
{vec_ddl}
CREATE TABLE IF NOT EXISTS archive_docs (
    doc_rowid INTEGER PRIMARY KEY,
    id TEXT NOT NULL UNIQUE,
    scope TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('superseded', 'expired', 'archived')),
    summary TEXT NOT NULL,
    summary_tokens TEXT NOT NULL,
    body_tokens TEXT NOT NULL,
    event_time INTEGER NOT NULL
);

CREATE VIRTUAL TABLE IF NOT EXISTS archive_fts USING fts5(
    summary_tokens,
    body_tokens,
    content='archive_docs',
    content_rowid='doc_rowid',
    tokenize='unicode61'
);

CREATE TRIGGER IF NOT EXISTS trg_archive_docs_ai AFTER INSERT ON archive_docs BEGIN
    INSERT INTO archive_fts(rowid, summary_tokens, body_tokens)
    VALUES (new.doc_rowid, new.summary_tokens, new.body_tokens);
END;

CREATE TRIGGER IF NOT EXISTS trg_archive_docs_ad AFTER DELETE ON archive_docs BEGIN
    INSERT INTO archive_fts(archive_fts, rowid, summary_tokens, body_tokens)
    VALUES ('delete', old.doc_rowid, old.summary_tokens, old.body_tokens);
END;

CREATE TRIGGER IF NOT EXISTS trg_archive_docs_au AFTER UPDATE ON archive_docs BEGIN
    INSERT INTO archive_fts(archive_fts, rowid, summary_tokens, body_tokens)
    VALUES ('delete', old.doc_rowid, old.summary_tokens, old.body_tokens);
    INSERT INTO archive_fts(rowid, summary_tokens, body_tokens)
    VALUES (new.doc_rowid, new.summary_tokens, new.body_tokens);
END;
"""


def _migrate_archive_schema_if_needed(conn: sqlite3.Connection) -> None:
    """구버전(v0.2/v0.3) archive_docs에 summary_tokens 또는 AU 트리거가 없으면 무손실 마이그레이션."""
    cols = {
        str(r["name"])
        for r in conn.execute("PRAGMA table_info(archive_docs)").fetchall()
    }
    if not cols or "summary_tokens" in cols:
        return

    existing_rows = conn.execute(
        "SELECT id, scope, status, summary, body_tokens, event_time FROM archive_docs"
    ).fetchall()
    conn.executescript(
        """
        DROP TRIGGER IF EXISTS trg_archive_docs_ai;
        DROP TRIGGER IF EXISTS trg_archive_docs_ad;
        DROP TRIGGER IF EXISTS trg_archive_docs_au;
        DROP TABLE IF EXISTS archive_fts;
        DROP TABLE IF EXISTS archive_docs;
        """
    )
    conn.executescript(
        """
        CREATE TABLE archive_docs (
            doc_rowid INTEGER PRIMARY KEY,
            id TEXT NOT NULL UNIQUE,
            scope TEXT NOT NULL,
            status TEXT NOT NULL CHECK(status IN ('superseded', 'expired', 'archived')),
            summary TEXT NOT NULL,
            summary_tokens TEXT NOT NULL,
            body_tokens TEXT NOT NULL,
            event_time INTEGER NOT NULL
        );
        CREATE VIRTUAL TABLE archive_fts USING fts5(
            summary_tokens,
            body_tokens,
            content='archive_docs',
            content_rowid='doc_rowid',
            tokenize='unicode61'
        );
        CREATE TRIGGER trg_archive_docs_ai AFTER INSERT ON archive_docs BEGIN
            INSERT INTO archive_fts(rowid, summary_tokens, body_tokens)
            VALUES (new.doc_rowid, new.summary_tokens, new.body_tokens);
        END;
        CREATE TRIGGER trg_archive_docs_ad AFTER DELETE ON archive_docs BEGIN
            INSERT INTO archive_fts(archive_fts, rowid, summary_tokens, body_tokens)
            VALUES ('delete', old.doc_rowid, old.summary_tokens, old.body_tokens);
        END;
        CREATE TRIGGER trg_archive_docs_au AFTER UPDATE ON archive_docs BEGIN
            INSERT INTO archive_fts(archive_fts, rowid, summary_tokens, body_tokens)
            VALUES ('delete', old.doc_rowid, old.summary_tokens, old.body_tokens);
            INSERT INTO archive_fts(rowid, summary_tokens, body_tokens)
            VALUES (new.doc_rowid, new.summary_tokens, new.body_tokens);
        END;
        """
    )
    for r in existing_rows:
        conn.execute(
            """
            INSERT INTO archive_docs(id, scope, status, summary, summary_tokens, body_tokens, event_time)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                str(r["id"]),
                str(r["scope"]),
                str(r["status"]),
                str(r["summary"]),
                tokenize_ko_en(str(r["summary"])),
                str(r["body_tokens"]),
                int(r["event_time"]),
            ),
        )
    conn.commit()


def connect_index_db(
    db_path: Path,
    embedding_dim: int = 1024,
    model_id: str = "default",
    require_vec: bool = False,
    embedding_provider: str = "",
) -> tuple[sqlite3.Connection, bool]:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), check_same_thread=False)
    conn.row_factory = sqlite3.Row

    vec_loaded = False
    if sqlite_vec is not None:
        conn.enable_load_extension(True)
        sqlite_vec.load(conn)
        conn.enable_load_extension(False)
        vec_loaded = True
    elif require_vec:
        raise RuntimeError("sqlite-vec is required but not installed.")

    conn.execute("PRAGMA busy_timeout = 5000;")
    conn.execute("PRAGMA journal_mode = WAL;")
    _migrate_archive_schema_if_needed(conn)
    conn.executescript(build_index_ddl(embedding_dim=embedding_dim, enable_vec=vec_loaded))
    # v0.11: 임베딩 지문(model/dim/provider)은 기존 인덱스에 이미 있으면 덮어쓰지 않는다.
    # 설정이 바뀐 채 열면 stored 지문과 달라져 reindex_required가 감지된다(새 인덱스 파일은 현재 설정으로 스탬프).
    existing_meta = {
        str(r["key"]): str(r["value"])
        for r in conn.execute("SELECT key, value FROM index_meta").fetchall()
    }
    for key, value in (
        ("embedding_model_id", model_id),
        ("embedding_dim", str(embedding_dim)),
        ("embedding_provider", embedding_provider),
    ):
        if key not in existing_meta:
            conn.execute("INSERT OR IGNORE INTO index_meta(key, value) VALUES (?, ?)", (key, value))
    conn.executemany(
        "INSERT OR REPLACE INTO index_meta(key, value) VALUES (?, ?)",
        [
            ("tokenizer_version", "ko_en_2gram_v1"),
            ("schema_version", "0.4.4"),
        ],
    )
    conn.commit()
    return conn, vec_loaded


def upsert_active_memory(
    conn: sqlite3.Connection,
    *,
    memory_id: str,
    logical_id: str,
    kind: str,
    atom_type: Optional[str],
    scope: str,
    is_stale: int,
    summary: str,
    body_text: str,
    content_hash: str,
    updated_at: int,
    vec_loaded: bool = False,
    embedding: Optional[bytes] = None,
) -> int:
    summary_tokens = tokenize_ko_en(summary)
    body_tokens = tokenize_ko_en(body_text)
    cur = conn.execute(
        """
        INSERT INTO active_memories(
            id, logical_id, kind, type, scope, is_stale,
            summary, body_text, summary_tokens, body_tokens, content_hash, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(id) DO UPDATE SET
            logical_id=excluded.logical_id,
            kind=excluded.kind,
            type=excluded.type,
            scope=excluded.scope,
            is_stale=excluded.is_stale,
            summary=excluded.summary,
            body_text=excluded.body_text,
            summary_tokens=excluded.summary_tokens,
            body_tokens=excluded.body_tokens,
            content_hash=excluded.content_hash,
            updated_at=excluded.updated_at
        RETURNING doc_rowid
        """,
        (
            memory_id,
            logical_id,
            kind,
            atom_type,
            scope,
            is_stale,
            summary,
            body_text,
            summary_tokens,
            body_tokens,
            content_hash,
            updated_at,
        ),
    )
    doc_rowid = int(cur.fetchone()["doc_rowid"])
    if vec_loaded and embedding is not None:
        conn.execute("DELETE FROM active_vec WHERE doc_rowid = ?", (doc_rowid,))
        conn.execute(
            "INSERT INTO active_vec(doc_rowid, scope, embedding) VALUES (?, ?, ?)",
            (doc_rowid, scope, embedding),
        )
    conn.commit()
    return doc_rowid


def move_to_archive_index(
    conn: sqlite3.Connection,
    *,
    memory_id: str,
    scope: str,
    status: str,
    summary: str,
    body_text: str,
    event_time: int,
    vec_loaded: bool = False,
) -> None:
    row = conn.execute("SELECT doc_rowid FROM active_memories WHERE id = ?", (memory_id,)).fetchone()
    if row is not None:
        doc_rowid = int(row["doc_rowid"])
        if vec_loaded:
            conn.execute("DELETE FROM active_vec WHERE doc_rowid = ?", (doc_rowid,))
        conn.execute("DELETE FROM active_memories WHERE doc_rowid = ?", (doc_rowid,))

    summary_tokens = tokenize_ko_en(summary)
    body_tokens = tokenize_ko_en(body_text)
    conn.execute(
        """
        INSERT INTO archive_docs(id, scope, status, summary, summary_tokens, body_tokens, event_time)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(id) DO UPDATE SET
            scope=excluded.scope,
            status=excluded.status,
            summary=excluded.summary,
            summary_tokens=excluded.summary_tokens,
            body_tokens=excluded.body_tokens,
            event_time=excluded.event_time
        """,
        (memory_id, scope, status, summary, summary_tokens, body_tokens, event_time),
    )
    conn.commit()
