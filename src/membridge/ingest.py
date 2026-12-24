"""공용 수집(ingest) 입구: 외부 커넥터/CLI가 안전하게 기억을 적재한다.

- author 분류: self/user -> user_direct(taint 없음, 자동 적재), external -> external_untrusted
  (+ taint_flags=["external_untrusted"], 기본 검색에서 비노출).
- source_ref 기반 중복 방지: state.db ingest_sources 테이블 + WAL idempotency_key 이중 기록.
- 모든 저장은 TransactionManager.commit_add를 거쳐 Pre-WAL 시크릿 마스킹/무결성/스냅샷 경로를 탄다.
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass
from typing import Any, Optional

from membridge.models import MemoryDraft

_ALLOWED_DOMAINS = {"work", "finance", "health", "relationships", "learning", "daily"}
_SCOPE_RE = re.compile(r"^(global/user|agent/[A-Za-z0-9._-]+|project/[A-Za-z0-9._-]+|domain/(?:work|finance|health|relationships|learning|daily))$")


@dataclass
class IngestItem:
    source: str
    author: str
    source_ref: str
    content: str
    scope: str = "global/user"
    summary: Optional[str] = None

    @classmethod
    def from_params(cls, params: dict[str, Any]) -> "IngestItem":
        return cls(
            source=str(params.get("source") or "note").strip(),
            author=str(params.get("author") or "self").strip().lower(),
            source_ref=str(params.get("source_ref") or "").strip(),
            content=str(params.get("content") or ""),
            scope=str(params.get("scope") or "global/user").strip(),
            summary=(str(params["summary"]) if params.get("summary") is not None else None),
        )


def classify_author(author: str) -> dict[str, Any]:
    """author 문자열을 보안 등급으로 변환한다(자동 수정 차단/HITL 정책은 기존 gate가 적용)."""
    a = str(author or "").strip().lower()
    if a in ("self", "user", "user_direct"):
        return {"role": "user", "trust_level": "user_direct", "taint_flags": []}
    if a in ("external", "external_untrusted"):
        return {
            "role": "external",
            "trust_level": "external_untrusted",
            "taint_flags": ["external_untrusted"],
        }
    raise ValueError("INVALID_AUTHOR: author must be 'self' or 'external'")


def validate_scope(scope: str) -> str:
    sc = str(scope or "").strip()
    if not _SCOPE_RE.match(sc):
        raise ValueError(f"INVALID_SCOPE: {sc}")
    if sc.startswith("domain/"):
        dom = sc.split("/", 1)[1]
        if dom not in _ALLOWED_DOMAINS:
            raise ValueError(f"INVALID_SCOPE: {sc}")
    return sc


def _derive_summary(item: IngestItem) -> str:
    if item.summary and item.summary.strip():
        return item.summary.strip()[:300]
    text = item.content.strip()
    for line in text.splitlines():
        cleaned = line.strip().lstrip("#").strip()
        if cleaned:
            return cleaned[:160]
    return text[:160]


def ingest_item(daemon: Any, item: IngestItem, *, source_channel: str = "cli") -> dict[str, Any]:
    """IngestItem을 중복 방지 + 보안 등급 분류로 적재하고 결과를 반환한다."""
    source = str(item.source or "").strip()
    source_ref = str(item.source_ref or "").strip()
    content = str(item.content or "")
    if not source or len(source) > 64:
        raise ValueError("INVALID_SOURCE")
    if not source_ref or len(source_ref) > 512:
        raise ValueError("INVALID_SOURCE_REF")
    if not content.strip():
        raise ValueError("EMPTY_CONTENT")
    scope = validate_scope(item.scope)
    author_cls = classify_author(item.author)
    author = str(item.author or "").strip().lower()

    existing = daemon.state_conn.execute(
        "SELECT memory_id, ingested_at FROM ingest_sources WHERE source = ? AND source_ref = ?",
        (source, source_ref),
    ).fetchone()
    if existing is not None:
        return {
            "status": "skipped_duplicate",
            "memory_id": str(existing["memory_id"]),
            "source": source,
            "source_ref": source_ref,
            "scope": scope,
            "trust_level": author_cls["trust_level"],
        }

    idem_key = f"ingest:{source}:{source_ref}"
    replay = daemon.tx._check_replay(idem_key)
    if replay is not None:
        mem_id = str(replay["result_memory_id"])
        now_ts = int(time.time())
        daemon.state_conn.execute(
            "INSERT OR REPLACE INTO ingest_sources(source, source_ref, memory_id, author, ingested_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (source, source_ref, mem_id, author, now_ts),
        )
        return {
            "status": "skipped_duplicate",
            "memory_id": mem_id,
            "source": source,
            "source_ref": source_ref,
            "scope": scope,
            "trust_level": author_cls["trust_level"],
        }

    summary = _derive_summary(item)
    draft = MemoryDraft(
        scope=scope,
        summary=summary,
        body=content,
        kind="atom",
        atom_type="semantic",
        trust_level=author_cls["trust_level"],
        taint_flags=list(author_cls["taint_flags"]),
        importance=0.5,
    )
    res = daemon.tx.commit_add(
        draft,
        idempotency_key=idem_key,
        source_channel=source_channel,
    )
    now_ts = int(time.time())
    daemon.state_conn.execute(
        "INSERT OR REPLACE INTO ingest_sources(source, source_ref, memory_id, author, ingested_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (source, source_ref, res.memory_id, author, now_ts),
    )
    return {
        "status": "ingested",
        "memory_id": res.memory_id,
        "source": source,
        "source_ref": source_ref,
        "scope": scope,
        "trust_level": author_cls["trust_level"],
        "taint_flags": author_cls["taint_flags"],
        "idempotent_replay": bool(res.idempotent_replay),
    }
