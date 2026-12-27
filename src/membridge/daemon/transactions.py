from __future__ import annotations

import datetime as dt
import json
import os
import sqlite3
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from membridge.config import MemBridgePaths
from membridge.decision import compose_index_body, merge_decision_update, normalize_decision, parse_decision_json
from membridge.models import EdgeInput, MemoryDraft
from membridge.retrieval.embeddings import EmbeddingProvider, NoOpEmbeddingProvider
from membridge.storage.index_db import (
    connect_index_db,
    move_to_archive_index,
    upsert_active_memory,
)
from membridge.security.pre_wal import sanitize_for_wal
from membridge.storage.snapshot import compact_events
from membridge.storage.state_db import PROFILE_CHANGES_MAX_ROWS, append_state_event
from membridge.storage.vault import (
    append_edge_ledger,
    atomic_write_md,
    build_relative_path,
    delete_tombstone_sidecar,
    parse_vault_markdown,
    prune_edge_ledger,
    render_markdown,
    write_tombstone_sidecar,
)
from membridge.storage.wal import scrub_wal_events

try:
    from ulid import ULID  # type: ignore

    def new_ulid() -> str:
        return str(ULID())
except ImportError:  # pragma: no cover

    def new_ulid() -> str:
        return uuid.uuid4().hex.upper()[:26]


KIND_PREFIX = {
    "atom": "mem",
    "decision": "dec",
    "moc": "moc",
    "synthesis": "syn",
    "procedural": "skl",
}


class ConflictError(RuntimeError):
    """Raised when a target memory is no longer active or already modified."""


class ScopeForbiddenError(PermissionError):
    """Raised when a session attempts to mutate a memory outside its bound scopes."""


class EmbeddingReindexError(RuntimeError):
    """Raised when reindex embedding fails and the existing index must be kept."""


@dataclass
class CommitResult:
    memory_id: str
    status: str
    idempotent_replay: bool = False
    superseded_ids: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()


class TransactionManager:
    """Ch.2 v0.3 단일 작성자 트랜잭션 엔진 (ADD / SUPERSEDE / RETIRE / PURGE)."""

    def __init__(
        self,
        paths: MemBridgePaths,
        state_conn: sqlite3.Connection,
        index_conn: sqlite3.Connection,
        *,
        vec_loaded: bool = False,
        embedding_dim: int = 1024,
        embedding_model_id: str = "default",
        embedding_provider: Optional[EmbeddingProvider] = None,
    ) -> None:
        self.paths = paths
        self.state_conn = state_conn
        self.index_conn = index_conn
        self.vec_loaded = vec_loaded
        self.embedding_dim = embedding_dim
        self.embedding_model_id = embedding_model_id
        self.embedding_provider: EmbeddingProvider = embedding_provider or NoOpEmbeddingProvider(
            model_id=embedding_model_id, dim=embedding_dim
        )

    def _compute_embedding(self, summary: str, body: str, provided: Optional[bytes]) -> Optional[bytes]:
        if provided is not None:
            return provided
        if not self.vec_loaded:
            return None
        return self.embedding_provider.embed(f"{summary}\n{body}".strip())

    def _validate_runtime_edges(
        self, edges: list[EdgeInput], *, base_scope: str
    ) -> list[EdgeInput]:
        """v0.7 커밋 시점 엣지 재검증: 존재하지 않거나 스코프 밖 타깃 엣지는 드롭하고 reason을 마스킹한다."""
        allowed_scopes = {base_scope, "global/user"}
        kept: list[EdgeInput] = []
        for e in edges or []:
            if e.relation not in ("contradicts", "derived_from", "depends_on"):
                continue
            row = self.state_conn.execute(
                "SELECT scope FROM memory_state WHERE id = ?", (e.target_id,)
            ).fetchone()
            if row is None or str(row["scope"]) not in allowed_scopes:
                continue
            clean_reason = sanitize_for_wal(e.reason)[0] if e.reason else None
            kept.append(EdgeInput(target_id=e.target_id, relation=e.relation, reason=clean_reason))
        return kept

    def _check_replay(self, idempotency_key: str) -> Optional[sqlite3.Row]:
        return self.state_conn.execute(
            "SELECT action, result_memory_id FROM wal_commits WHERE idempotency_key = ?",
            (idempotency_key,),
        ).fetchone()

    def _bump_profile_version(self, memory_id: str, now_ts: int) -> int:
        cur = self.state_conn.execute(
            "INSERT INTO profile_changes(memory_id, changed_at) VALUES (?, ?)",
            (memory_id, now_ts),
        )
        new_ver = int(cur.lastrowid)
        self.state_conn.execute(
            "INSERT INTO daemon_meta(key, value) VALUES ('profile_version', ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (str(new_ver),),
        )
        # v0.9(R5): profile_changes 이력 상한 유지(오래된 버전 행 정리)
        cutoff = new_ver - PROFILE_CHANGES_MAX_ROWS
        if cutoff > 0:
            self.state_conn.execute("DELETE FROM profile_changes WHERE version <= ?", (cutoff,))
        return new_ver

    def _validate_synthesis_sources(
        self, sources: Any, *, base_scope: str
    ) -> list[dict[str, str]]:
        """합성 소스 검증: 비어 있지 않고, 각 소스가 활성 상태이며 해시가 현재와 일치해야 한다."""
        if not isinstance(sources, list) or not sources:
            raise ValueError("synthesis_sources required for kind='synthesis'")
        out: list[dict[str, str]] = []
        seen: set[str] = set()
        for item in sources:
            if not isinstance(item, dict):
                raise ValueError("synthesis source must be an object")
            source_id = str(item.get("source_id") or "").strip()
            source_hash = str(item.get("source_hash") or "").strip()
            if not source_id or not source_hash:
                raise ValueError("synthesis source requires source_id and source_hash")
            if source_id in seen:
                continue
            seen.add(source_id)
            row = self.state_conn.execute(
                "SELECT status, content_hash, kind FROM memory_state WHERE id = ?", (source_id,)
            ).fetchone()
            if row is None or row["status"] != "active":
                raise ValueError(f"SYNTHESIS_SOURCE_MISSING: {source_id}")
            if str(row["kind"]) == "synthesis":
                raise ValueError(f"SYNTHESIS_SOURCE_INVALID: {source_id}")
            if str(row["content_hash"]) != source_hash:
                raise ValueError(f"SYNTHESIS_SOURCE_STALE: {source_id}")
            out.append({"source_id": source_id, "source_hash": source_hash})
        return out

    def _mark_synthesis_stale_for_source(self, source_id: str, now_ts: int) -> None:
        rows = self.state_conn.execute(
            "SELECT synthesis_id FROM synthesis_sources WHERE source_id = ?",
            (source_id,),
        ).fetchall()
        if not rows:
            return
        self.state_conn.execute(
            "UPDATE synthesis_sources SET is_stale = 1 WHERE source_id = ?",
            (source_id,),
        )
        for r in rows:
            self.state_conn.execute(
                "UPDATE memory_state SET is_stale = 1, updated_at = ? WHERE id = ?",
                (now_ts, r["synthesis_id"]),
            )

    def supersede_old_syntheses(
        self,
        *,
        new_id: str,
        scope: str,
        reason: str = "superseded by newer synthesis",
    ) -> list[str]:
        """D3(P-09): 같은 scope의 기존 active synthesis를 새 합성으로 supersede + 계보 기록."""
        rows = self.state_conn.execute(
            "SELECT id, scope, summary, event_time, source_path, supersedes_json "
            "FROM memory_state "
            "WHERE scope = ? AND kind = 'synthesis' AND status = 'active' AND id != ? "
            "ORDER BY created_at ASC",
            (scope, new_id),
        ).fetchall()
        if not rows:
            return []
        now_ts = int(time.time())
        superseded: list[str] = []
        self.state_conn.execute("BEGIN IMMEDIATE")
        try:
            for r in rows:
                rid = str(r["id"])
                cur = self.state_conn.execute(
                    "UPDATE memory_state SET status = 'superseded', updated_at = ? "
                    "WHERE id = ? AND status = 'active'",
                    (now_ts, rid),
                )
                if cur.rowcount != 1:
                    continue
                self.state_conn.execute(
                    "INSERT OR IGNORE INTO memory_edges(source_id, target_id, relation, reason) "
                    "VALUES (?, ?, 'supersedes', ?)",
                    (new_id, rid, reason),
                )
                superseded.append(rid)
            if superseded:
                new_row = self.state_conn.execute(
                    "SELECT supersedes_json FROM memory_state WHERE id = ?", (new_id,)
                ).fetchone()
                try:
                    existing = json.loads(str(new_row["supersedes_json"] or "[]")) if new_row else []
                except Exception:
                    existing = []
                merged = list(dict.fromkeys([*existing, *superseded]))
                self.state_conn.execute(
                    "UPDATE memory_state SET supersedes_json = ?, updated_at = ? WHERE id = ?",
                    (json.dumps(merged, ensure_ascii=False), now_ts, new_id),
                )
                self._bump_profile_version(new_id, now_ts)
            self.state_conn.execute("COMMIT")
        except Exception:
            self.state_conn.execute("ROLLBACK")
            raise
        for r in rows:
            rid = str(r["id"])
            if rid not in superseded:
                continue
            old_body = str(r["summary"])
            try:
                p = self.paths.vault_dir / str(r["source_path"])
                if p.exists():
                    _, old_body = parse_vault_markdown(p)
            except Exception:
                pass
            try:
                move_to_archive_index(
                    self.index_conn,
                    memory_id=rid,
                    scope=scope,
                    status="superseded",
                    summary=str(r["summary"]),
                    body_text=old_body,
                    event_time=int(r["event_time"]),
                    vec_loaded=self.vec_loaded,
                )
            except Exception:
                pass
            append_state_event(
                self.paths.state_events_path, "SUPERSEDE", new_id,
                {"old_id": rid, "scope": scope, "supersedes": [rid]},
            )
        if superseded:
            append_state_event(
                self.paths.state_events_path, "EDGE_ADD", new_id,
                {"edges": [{"target_id": rid, "relation": "supersedes", "reason": reason}
                           for rid in superseded]},
            )
        return superseded

    def _write_vault_memory(
        self,
        memory_id: str,
        draft: MemoryDraft,
        now_ts: int,
        event_time: int,
    ) -> tuple[str, str]:
        logical_id = draft.logical_id or memory_id
        rel_path = build_relative_path(
            memory_id=memory_id,
            logical_id=logical_id,
            revision=draft.revision,
            kind=draft.kind,
            scope=draft.scope,
            created_at_epoch=now_ts,
        )
        iso_created = dt.datetime.fromtimestamp(now_ts, tz=dt.timezone.utc).isoformat()
        iso_event = dt.datetime.fromtimestamp(event_time, tz=dt.timezone.utc).isoformat()
        frontmatter = {
            "schema_version": "0.4.3",
            "managed_by": "membridged (read-only audit view; do not edit directly)",
            "id": memory_id,
            "logical_id": logical_id,
            "revision": draft.revision,
            "kind": draft.kind,
            "type": draft.atom_type,
            "scope": draft.scope,
            # P1-2: 거버넌스 메타를 Vault에 중복 기록한다(작성 시점 스냅샷).
            # state.db/스냅샷/이벤트가 모두 사라져도 rebuild-state가 trust/importance/taint를 복원할 수 있게 한다.
            # (pinned/status는 커밋 이후 바뀌므로 state_events·스냅샷·tombstone 사이드카가 계속 원천이다.)
            "status": "active",
            "trust_level": draft.trust_level,
            "importance": float(draft.importance),
            "pinned": 0,
            "taint_flags": list(draft.taint_flags),
            "created_at": iso_created,
            "event_time": iso_event,
            "valid_from": (
                dt.datetime.fromtimestamp(draft.valid_from, tz=dt.timezone.utc).isoformat()
                if draft.valid_from is not None
                else iso_created
            ),
            "valid_until": (
                dt.datetime.fromtimestamp(draft.valid_until, tz=dt.timezone.utc).isoformat()
                if draft.valid_until is not None
                else None
            ),
            "supersedes": list(draft.supersedes),
            "moc_refs": list(draft.moc_refs),
            "derived_from": [e.target_id for e in draft.edges if e.relation == "derived_from"],
            "edges": [
                {"target_id": e.target_id, "relation": e.relation, "reason": e.reason}
                for e in draft.edges
            ],
            "summary": draft.summary,
        }
        if draft.kind == "decision" and draft.decision:
            frontmatter["decision"] = draft.decision
        if draft.kind == "synthesis" and draft.synthesis_sources:
            frontmatter["synthesis_sources"] = [
                {"source_id": s["source_id"], "source_hash": s["source_hash"]}
                for s in draft.synthesis_sources
            ]
        md = render_markdown(frontmatter, draft.body)
        _, content_hash = atomic_write_md(self.paths.vault_dir, rel_path, md)
        return rel_path, content_hash

    def commit_add(
        self,
        draft: MemoryDraft,
        *,
        idempotency_key: str,
        source_channel: str = "wal",
        session_id: Optional[str] = None,
        event_id: Optional[str] = None,
        embedding: Optional[bytes] = None,
    ) -> CommitResult:
        """멱등 ADD 커밋: Vault 원자 쓰기 -> state.db IMMEDIATE 트랜잭션 -> state_events -> index.db."""
        replay = self._check_replay(idempotency_key)
        if replay is not None:
            return CommitResult(
                memory_id=replay["result_memory_id"],
                status="committed",
                idempotent_replay=True,
            )

        now_ts = int(time.time())
        event_time = draft.event_time if draft.event_time is not None else now_ts
        # 저장 경계 방어: 어떤 호출자든 시크릿/컨텍스트 블록이 Vault에 원문 저장되지 않도록 정제
        draft.summary, _ = sanitize_for_wal(draft.summary)
        draft.body, _ = sanitize_for_wal(draft.body)
        if draft.kind == "decision":
            if not draft.decision:
                raise ValueError("decision payload required for kind='decision'")
            draft.decision = normalize_decision(draft.decision)
            draft.atom_type = None
        elif draft.decision:
            raise ValueError("decision payload is only allowed for kind='decision'")
        if draft.kind == "synthesis":
            draft.atom_type = None
            draft.synthesis_sources = self._validate_synthesis_sources(
                draft.synthesis_sources, base_scope=draft.scope
            )
            # 합성 → 소스 추적성: derived_from 엣지를 draft.edges에 반영해 DB·Vault frontmatter에 모두 기록
            existing_edges = {(e.target_id, e.relation) for e in draft.edges}
            for src in draft.synthesis_sources:
                q = (src["source_id"], "derived_from")
                if q not in existing_edges:
                    draft.edges.append(
                        EdgeInput(
                            target_id=src["source_id"],
                            relation="derived_from",
                            reason="synthesis source",
                        )
                    )
                    existing_edges.add(q)
        elif draft.synthesis_sources:
            raise ValueError("synthesis_sources is only allowed for kind='synthesis'")
        draft.edges = self._validate_runtime_edges(draft.edges, base_scope=draft.scope)
        prefix = KIND_PREFIX[draft.kind]
        memory_id = f"{prefix}_{new_ulid()}"
        logical_id = draft.logical_id or memory_id

        rel_path, content_hash = self._write_vault_memory(memory_id, draft, now_ts, event_time)

        self.state_conn.execute("BEGIN IMMEDIATE")
        try:
            self.state_conn.execute(
                """
                INSERT INTO memory_state(
                    id, logical_id, revision, kind, type, scope, summary, status, is_stale,
                    trust_level, taint_flags_json, pinned, importance, created_at, event_time,
                    valid_from, valid_until, last_confirmed_at, source_path, content_hash,
                    verified_hash, integrity_status, supersedes_json, decision_json, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'active', 0, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'ok', ?, ?, ?)
                """,
                (
                    memory_id,
                    logical_id,
                    draft.revision,
                    draft.kind,
                    draft.atom_type,
                    draft.scope,
                    draft.summary,
                    draft.trust_level,
                    json.dumps(draft.taint_flags, ensure_ascii=False),
                    draft.importance,
                    now_ts,
                    event_time,
                    draft.valid_from if draft.valid_from is not None else now_ts,
                    draft.valid_until,
                    now_ts,
                    rel_path,
                    content_hash,
                    content_hash,
                    json.dumps(draft.supersedes, ensure_ascii=False),
                    json.dumps(draft.decision or {}, ensure_ascii=False),
                    now_ts,
                ),
            )
            for moc_id in draft.moc_refs:
                self.state_conn.execute(
                    "INSERT OR IGNORE INTO memory_moc(moc_logical_id, memory_id) VALUES (?, ?)",
                    (moc_id, memory_id),
                )
            for edge in draft.edges:
                self.state_conn.execute(
                    "INSERT OR IGNORE INTO memory_edges(source_id, target_id, relation, reason) "
                    "VALUES (?, ?, ?, ?)",
                    (memory_id, edge.target_id, edge.relation, edge.reason),
                )
            if draft.kind == "synthesis":
                # 합성 → 소스 결정 추적성: synthesis_sources + derived_from 엣지
                for src in draft.synthesis_sources:
                    self.state_conn.execute(
                        "INSERT OR REPLACE INTO synthesis_sources("
                        "synthesis_id, source_id, source_hash_at_build, is_stale) "
                        "VALUES (?, ?, ?, 0)",
                        (memory_id, src["source_id"], src["source_hash"]),
                    )
                    self.state_conn.execute(
                        "INSERT OR IGNORE INTO memory_edges(source_id, target_id, relation, reason) "
                        "VALUES (?, ?, 'derived_from', 'synthesis source')",
                        (memory_id, src["source_id"]),
                    )
            self.state_conn.execute(
                """
                INSERT INTO wal_commits(
                    idempotency_key, source_channel, session_id, event_id,
                    action, result_memory_id, committed_at
                ) VALUES (?, ?, ?, ?, 'ADD', ?, ?)
                """,
                (idempotency_key, source_channel, session_id, event_id, memory_id, now_ts),
            )
            self.state_conn.execute("COMMIT")
        except Exception:
            self.state_conn.execute("ROLLBACK")
            raise

        append_state_event(
            self.paths.state_events_path,
            "CREATE",
            memory_id,
            {
                "kind": draft.kind,
                "scope": draft.scope,
                "status": "active",
                "trust_level": draft.trust_level,
                "importance": draft.importance,
                "taint_flags": list(draft.taint_flags),
            },
        )
        emb_bytes = self._compute_embedding(draft.summary, draft.body, embedding)
        upsert_active_memory(
            self.index_conn,
            memory_id=memory_id,
            logical_id=logical_id,
            kind=draft.kind,
            atom_type=draft.atom_type,
            scope=draft.scope,
            is_stale=0,
            summary=draft.summary,
            body_text=compose_index_body(draft.body, draft.decision),
            content_hash=content_hash,
            updated_at=now_ts,
            vec_loaded=self.vec_loaded,
            embedding=emb_bytes,
        )
        return CommitResult(memory_id=memory_id, status="committed")

    def add_edges(self, *, source_id: str, edges: list[EdgeInput]) -> int:
        """기존 메모리에 엣지를 부착한다(NOOP 경로 등). 원장 이벤트 EDGE_ADD 기록으로 rebuild에서도 보존."""
        if not edges:
            return 0
        src_row = self.state_conn.execute(
            "SELECT scope FROM memory_state WHERE id = ?", (source_id,)
        ).fetchone()
        if src_row is None:
            return 0
        base_scope = str(src_row["scope"])
        now_ts = int(time.time())
        added_events: list[dict[str, object]] = []
        self.state_conn.execute("BEGIN IMMEDIATE")
        try:
            for e in edges:
                if e.relation == "supersedes":
                    continue
                target_row = self.state_conn.execute(
                    "SELECT scope FROM memory_state WHERE id = ?", (e.target_id,)
                ).fetchone()
                if target_row is None or e.target_id == source_id:
                    continue
                if str(target_row["scope"]) not in {base_scope, "global/user"}:
                    continue
                clean_reason = sanitize_for_wal(e.reason)[0] if e.reason else None
                cur = self.state_conn.execute(
                    "INSERT OR IGNORE INTO memory_edges(source_id, target_id, relation, reason) "
                    "VALUES (?, ?, ?, ?)",
                    (source_id, e.target_id, e.relation, clean_reason),
                )
                if cur.rowcount == 1:
                    added_events.append(
                        {"target_id": e.target_id, "relation": e.relation, "reason": clean_reason}
                    )
            self.state_conn.execute("COMMIT")
        except Exception:
            self.state_conn.execute("ROLLBACK")
            raise
        if added_events:
            append_state_event(
                self.paths.state_events_path, "EDGE_ADD", source_id, {"edges": added_events}
            )
            # v0.7: Vault 감사 원장에도 기록 (이벤트 유실 시 복구·감사)
            try:
                append_edge_ledger(
                    self.paths.vault_dir,
                    [
                        {
                            "source_id": source_id,
                            "target_id": ev["target_id"],
                            "relation": ev["relation"],
                            "reason": ev["reason"],
                            "added_at": now_ts,
                        }
                        for ev in added_events
                    ],
                )
            except OSError as exc:
                import sys as _sys
                _sys.stderr.write(f"[membridge] edge ledger append failed for {source_id}: {exc}\n")
        return len(added_events)

    def revise_memory(
        self,
        *,
        request_id: str,
        target_id: str,
        new_summary: str,
        new_body: str,
        reason: str,
        allowed_scopes: set[str],
        trust_level: str = "user_requested_revision",
        valid_until: Optional[int] = None,
        session_id: Optional[str] = None,
        event_id: Optional[str] = None,
        decision: Optional[dict[str, Any]] = None,
        taint_flags: Optional[list[str]] = None,
        source_channel: str = "mcp",
        embedding: Optional[bytes] = None,
        edges: Optional[list[EdgeInput]] = None,
    ) -> CommitResult:
        """재시도 보호(request_id) + WHERE status='active' 단일 행 검증 + 메타/엣지 승계 기반 SUPERSEDE.

        decision: kind='decision' 기억의 구조화 결정 필드 부분 갱신(기존 decision과 병합 후 normalize).
        taint_flags: None이면 기존 taint 승계, 지정 시 새 값으로 치환(승인 시 []로 세탁 방지).
        """
        replay = self._check_replay(request_id)
        if replay is not None:
            return CommitResult(
                memory_id=replay["result_memory_id"],
                status="committed",
                idempotent_replay=True,
                superseded_ids=(target_id,),
            )

        old = self.state_conn.execute(
            "SELECT * FROM memory_state WHERE id = ?",
            (target_id,),
        ).fetchone()
        if old is None:
            raise ConflictError(f"Target memory not found: {target_id}")
        if old["scope"] not in allowed_scopes:
            raise ScopeForbiddenError(f"Scope '{old['scope']}' not permitted for this session")
        if old["status"] != "active":
            raise ConflictError(f"CONFLICT_ALREADY_MODIFIED: {target_id} is {old['status']}")

        now_ts = int(time.time())
        new_summary, _ = sanitize_for_wal(new_summary)
        new_body, _ = sanitize_for_wal(new_body)
        reason, _ = sanitize_for_wal(reason)
        old_mocs = [
            str(r["moc_logical_id"])
            for r in self.state_conn.execute(
                "SELECT moc_logical_id FROM memory_moc WHERE memory_id = ?",
                (target_id,),
            ).fetchall()
        ]
        outgoing_edges = self.state_conn.execute(
            "SELECT target_id, relation, reason FROM memory_edges "
            "WHERE source_id = ? AND relation != 'supersedes'",
            (target_id,),
        ).fetchall()
        incoming_depends = self.state_conn.execute(
            "SELECT source_id, reason FROM memory_edges "
            "WHERE target_id = ? AND relation = 'depends_on'",
            (target_id,),
        ).fetchall()

        kind = str(old["kind"])
        prefix = KIND_PREFIX.get(kind, "mem")
        new_id = f"{prefix}_{new_ulid()}"
        logical_id = str(old["logical_id"]) if kind in ("moc", "procedural") else new_id
        next_rev = int(old["revision"]) + 1 if kind in ("moc", "procedural") else 1
        old_taint_flags = json.loads(str(old["taint_flags_json"] or "[]"))
        new_taint_flags = (
            list(taint_flags) if taint_flags is not None else list(old_taint_flags)
        )
        old_valid_from = old["valid_from"]
        old_decision = parse_decision_json(old["decision_json"]) if kind == "decision" else None
        if decision is not None:
            if kind != "decision":
                raise ValueError("decision update is only allowed for kind='decision'")
            try:
                old_decision = merge_decision_update(old_decision, decision)
            except ValueError as exc:
                raise ValueError(f"INVALID_DECISION: {exc}") from exc

        from membridge.models import EdgeInput

        carried_edges = [
            EdgeInput(
                target_id=str(e["target_id"]),
                relation=e["relation"],
                reason=e["reason"],
            )
            for e in outgoing_edges
        ]
        # v0.6: revise에 전달된 신규 엣지(contradicts/derived_from/depends_on)를 승계 목록에 병합
        seen_edge_keys = {(e.target_id, e.relation) for e in carried_edges}
        for ne in edges or []:
            if ne.relation == "supersedes" or (ne.target_id, ne.relation) in seen_edge_keys:
                continue
            clean_reason = sanitize_for_wal(ne.reason)[0] if ne.reason else None
            carried_edges.append(
                EdgeInput(target_id=ne.target_id, relation=ne.relation, reason=clean_reason)
            )
            seen_edge_keys.add((ne.target_id, ne.relation))
        # v0.7 커밋 시점 재검증: 큐잉 후 purge/타 스코프 이동된 타깃 엣지 드롭
        carried_edges = self._validate_runtime_edges(carried_edges, base_scope=str(old["scope"]))

        draft = MemoryDraft(
            scope=str(old["scope"]),
            summary=new_summary,
            body=new_body,
            kind=kind,  # type: ignore[arg-type]
            atom_type=old["type"],
            trust_level=trust_level,  # type: ignore[arg-type]
            importance=float(old["importance"]),
            event_time=now_ts,
            valid_from=int(old_valid_from) if old_valid_from is not None else now_ts,
            valid_until=valid_until,
            supersedes=[target_id],
            moc_refs=old_mocs,
            edges=carried_edges,
            taint_flags=new_taint_flags,
            decision=old_decision,
            logical_id=logical_id,
            revision=next_rev,
        )
        rel_path, content_hash = self._write_vault_memory(new_id, draft, now_ts, now_ts)

        profile_ver: Optional[int] = None
        self.state_conn.execute("BEGIN IMMEDIATE")
        try:
            cur = self.state_conn.execute(
                "UPDATE memory_state SET status = 'superseded', updated_at = ? "
                "WHERE id = ? AND status = 'active'",
                (now_ts, target_id),
            )
            if cur.rowcount != 1:
                raise ConflictError(f"CONFLICT_ALREADY_MODIFIED: {target_id}")

            self.state_conn.execute(
                """
                INSERT INTO memory_state(
                    id, logical_id, revision, kind, type, scope, summary, status, is_stale,
                    trust_level, taint_flags_json, pinned, importance, created_at, event_time,
                    valid_from, valid_until, last_confirmed_at, source_path, content_hash,
                    verified_hash, integrity_status, supersedes_json, decision_json, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'active', 0, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'ok', ?, ?, ?)
                """,
                (
                    new_id,
                    logical_id,
                    next_rev,
                    kind,
                    old["type"],
                    old["scope"],
                    new_summary,
                    trust_level,
                    json.dumps(new_taint_flags, ensure_ascii=False),
                    old["pinned"],
                    old["importance"],
                    now_ts,
                    now_ts,
                    int(old_valid_from) if old_valid_from is not None else now_ts,
                    valid_until,
                    now_ts,
                    rel_path,
                    content_hash,
                    content_hash,
                    json.dumps([target_id]),
                    json.dumps(old_decision or {}, ensure_ascii=False),
                    now_ts,
                ),
            )
            for moc_id in old_mocs:
                self.state_conn.execute(
                    "INSERT OR IGNORE INTO memory_moc(moc_logical_id, memory_id) VALUES (?, ?)",
                    (moc_id, new_id),
                )
            self.state_conn.execute(
                "INSERT OR IGNORE INTO memory_edges(source_id, target_id, relation, reason) "
                "VALUES (?, ?, 'supersedes', ?)",
                (new_id, target_id, reason),
            )
            for e in carried_edges:
                self.state_conn.execute(
                    "INSERT OR IGNORE INTO memory_edges(source_id, target_id, relation, reason) "
                    "VALUES (?, ?, ?, ?)",
                    (new_id, e.target_id, e.relation, e.reason),
                )
            for inc in incoming_depends:
                self.state_conn.execute(
                    "INSERT OR IGNORE INTO memory_edges(source_id, target_id, relation, reason) "
                    "VALUES (?, ?, 'depends_on', ?)",
                    (str(inc["source_id"]), new_id, inc["reason"]),
                )
            self._mark_synthesis_stale_for_source(target_id, now_ts)
            if old["pinned"] == 1:
                profile_ver = self._bump_profile_version(new_id, now_ts)
            self.state_conn.execute(
                """
                INSERT INTO wal_commits(
                    idempotency_key, source_channel, session_id, event_id,
                    action, result_memory_id, committed_at
                ) VALUES (?, ?, ?, ?, 'SUPERSEDE', ?, ?)
                """,
                (request_id, source_channel, session_id, event_id, new_id, now_ts),
            )
            self.state_conn.execute("COMMIT")
        except Exception:
            self.state_conn.execute("ROLLBACK")
            raise

        ev_fields: dict[str, object] = {
            "old_id": target_id,
            "scope": old["scope"],
            "trust_level": trust_level,
            "importance": float(old["importance"]),
            "pinned": int(old["pinned"]),
            "taint_flags": new_taint_flags,
        }
        if profile_ver is not None:
            ev_fields["profile_version"] = profile_ver
        append_state_event(self.paths.state_events_path, "SUPERSEDE", new_id, ev_fields)

        old_body = ""
        old_path = self.paths.vault_dir / str(old["source_path"])
        if old_path.exists():
            _, old_body = parse_vault_markdown(old_path)
        move_to_archive_index(
            self.index_conn,
            memory_id=target_id,
            scope=str(old["scope"]),
            status="superseded",
            summary=str(old["summary"]),
            body_text=compose_index_body(old_body, old_decision),
            event_time=int(old["event_time"]),
            vec_loaded=self.vec_loaded,
        )
        emb_bytes = self._compute_embedding(new_summary, new_body, embedding)
        upsert_active_memory(
            self.index_conn,
            memory_id=new_id,
            logical_id=logical_id,
            kind=kind,
            atom_type=old["type"],
            scope=str(old["scope"]),
            is_stale=0,
            summary=new_summary,
            body_text=compose_index_body(new_body, draft.decision),
            content_hash=content_hash,
            updated_at=now_ts,
            vec_loaded=self.vec_loaded,
            embedding=emb_bytes,
        )
        return CommitResult(memory_id=new_id, status="committed", superseded_ids=(target_id,))

    def retire_memory(
        self,
        *,
        request_id: str,
        target_id: str,
        reason: str,
        allowed_scopes: set[str],
        target_status: str = "archived",
        session_id: Optional[str] = None,
        event_id: Optional[str] = None,
        source_channel: str = "mcp",
    ) -> CommitResult:
        """기존 기억 폐기/보관 (expired | archived) 및 synthesis stale 전파."""
        if target_status not in ("archived", "expired"):
            raise ValueError("target_status must be 'archived' or 'expired'")

        replay = self._check_replay(request_id)
        if replay is not None:
            return CommitResult(memory_id=target_id, status=target_status, idempotent_replay=True)

        old = self.state_conn.execute(
            "SELECT * FROM memory_state WHERE id = ?",
            (target_id,),
        ).fetchone()
        if old is None:
            raise ConflictError(f"Target memory not found: {target_id}")
        if old["scope"] not in allowed_scopes:
            raise ScopeForbiddenError(f"Scope '{old['scope']}' not permitted for this session")

        now_ts = int(time.time())
        reason, _ = sanitize_for_wal(reason)
        profile_ver: Optional[int] = None
        self.state_conn.execute("BEGIN IMMEDIATE")
        try:
            cur = self.state_conn.execute(
                "UPDATE memory_state SET status = ?, updated_at = ? "
                "WHERE id = ? AND status = 'active'",
                (target_status, now_ts, target_id),
            )
            if cur.rowcount != 1:
                raise ConflictError(f"CONFLICT_ALREADY_MODIFIED: {target_id}")

            self.state_conn.execute(
                """
                INSERT OR REPLACE INTO tombstones(id, scope, content_hash, reason, deleted_at)
                VALUES (?, ?, ?, 'retired', ?)
                """,
                (target_id, old["scope"], old["content_hash"], now_ts),
            )
            self._mark_synthesis_stale_for_source(target_id, now_ts)
            if old["pinned"] == 1:
                profile_ver = self._bump_profile_version(target_id, now_ts)
            self.state_conn.execute(
                """
                INSERT INTO wal_commits(
                    idempotency_key, source_channel, session_id, event_id,
                    action, result_memory_id, committed_at
                ) VALUES (?, ?, ?, ?, 'RETIRE', ?, ?)
                """,
                (request_id, source_channel, session_id, event_id, target_id, now_ts),
            )
            self.state_conn.execute("COMMIT")
        except Exception:
            self.state_conn.execute("ROLLBACK")
            raise

        ev_fields: dict[str, object] = {"status": target_status, "reason": reason}
        if profile_ver is not None:
            ev_fields["profile_version"] = profile_ver
        append_state_event(self.paths.state_events_path, "STATUS_CHANGE", target_id, ev_fields)

        # v0.6: archived/expired tombstone 사이드카 (이벤트 유실 시에도 상태 복원)
        warnings: list[str] = []
        try:
            write_tombstone_sidecar(
                self.paths.vault_dir,
                memory_id=target_id,
                scope=str(old["scope"]),
                status=target_status,
                reason=reason,
                content_hash=str(old["content_hash"]),
                retired_at=now_ts,
            )
        except OSError as exc:
            warnings.append(f"TOMBSTONE_SIDECAR_WRITE_FAILED: {exc}")

        old_body = ""
        old_path = self.paths.vault_dir / str(old["source_path"])
        if old_path.exists():
            _, old_body = parse_vault_markdown(old_path)
        old_decision = parse_decision_json(old["decision_json"]) if str(old["kind"]) == "decision" else None
        move_to_archive_index(
            self.index_conn,
            memory_id=target_id,
            scope=str(old["scope"]),
            status=target_status,
            summary=str(old["summary"]),
            body_text=compose_index_body(old_body, old_decision),
            event_time=int(old["event_time"]),
            vec_loaded=self.vec_loaded,
        )
        return CommitResult(memory_id=target_id, status=target_status, warnings=tuple(warnings))

    def purge_memory(self, target_id: str, *, job_id: Optional[str] = None) -> dict[str, object]:
        """Ch.2 §4 재개 가능 연쇄 완전 삭제 (시크릿 잔존 차단 + active/archive 전체 블루-그린 재생성)."""
        now_ts = int(time.time())
        row = self.state_conn.execute(
            "SELECT * FROM memory_state WHERE id = ?",
            (target_id,),
        ).fetchone()
        # 존재하지 않는 ID에 대한 수동 purge는 부작용 없이 거부 (재개 중인 job은 job_id가 있어 계속 진행)
        if row is None and job_id is None:
            return {"status": "not_found", "target_id": target_id, "stage": "skipped"}
        job_id = job_id or f"purge_{new_ulid()}"
        scope = str(row["scope"]) if row is not None else "unknown"
        content_hash = row["content_hash"] if row is not None else None
        source_path = row["source_path"] if row is not None else None

        # P1: 이 기억을 만든 WAL 이벤트(자동 커밋·NOOP·승인 커밋·대기 수정)의 원문을 WAL/judge_queue에서
        # 제거하기 위해 result_memory_id를 NULL로 지우기 전에 event_id를 먼저 수집한다.
        wal_event_ids: set[str] = set()
        for r in self.state_conn.execute(
            "SELECT event_id FROM wal_commits WHERE result_memory_id = ?", (target_id,)
        ).fetchall():
            if r["event_id"]:
                wal_event_ids.add(str(r["event_id"]))
        for r in self.state_conn.execute(
            "SELECT candidate_payload_json FROM pending_revisions WHERE target_id = ?", (target_id,)
        ).fetchall():
            try:
                eid = json.loads(str(r["candidate_payload_json"] or "{}")).get("source_event_id")
            except Exception:
                eid = None
            if eid:
                wal_event_ids.add(str(eid))

        self.state_conn.execute("BEGIN IMMEDIATE")
        try:
            self.state_conn.execute(
                "INSERT OR IGNORE INTO purge_jobs(job_id, target_id, stage, created_at, updated_at) "
                "VALUES (?, ?, 'queued', ?, ?)",
                (job_id, target_id, now_ts, now_ts),
            )
            self.state_conn.execute(
                """
                INSERT OR REPLACE INTO tombstones(id, scope, content_hash, reason, deleted_at)
                VALUES (?, ?, ?, 'purged', ?)
                """,
                (target_id, scope, content_hash, now_ts),
            )
            self.state_conn.execute("COMMIT")
        except Exception:
            self.state_conn.execute("ROLLBACK")
            raise

        purged_artifacts: list[str] = []
        purge_warnings: list[str] = []
        if source_path:
            full_path = self.paths.vault_dir / str(source_path)
            if full_path.exists():
                full_path.unlink()
                purged_artifacts.append(str(source_path))
        # v0.6: tombstone 사이드카도 제거 (purged는 state.db 묘비만 남김)
        try:
            if delete_tombstone_sidecar(self.paths.vault_dir, target_id):
                purged_artifacts.append(f"vault/_tombstones/{target_id}.json")
        except OSError as exc:
            purge_warnings.append(f"TOMBSTONE_SIDECAR_DELETE_FAILED: {exc}")
        # v0.7: 엣지 원장에서도 해당 메모리 참조 제거
        try:
            if prune_edge_ledger(self.paths.vault_dir, memory_id=target_id):
                purged_artifacts.append("vault/_edges.jsonl(references pruned)")
        except OSError as exc:
            purge_warnings.append(f"EDGE_LEDGER_PRUNE_FAILED: {exc}")

        profile_ver: Optional[int] = None
        self.state_conn.execute("BEGIN IMMEDIATE")
        try:
            self._mark_synthesis_stale_for_source(target_id, now_ts)
            self.state_conn.execute("DELETE FROM memory_edges WHERE target_id = ?", (target_id,))
            self.state_conn.execute("DELETE FROM synthesis_sources WHERE source_id = ?", (target_id,))
            self.state_conn.execute("DELETE FROM pending_revisions WHERE target_id = ?", (target_id,))
            # 승인/만료된 과거 후보 payload에 남은 요약·본문(시크릿 포함 가능) 잔존 바이트 제거
            self.state_conn.execute(
                "UPDATE pending_revisions SET candidate_payload_json = '{}' WHERE status != 'pending'"
            )
            self.state_conn.execute("DELETE FROM staged_mutations WHERE target_id = ?", (target_id,))
            self.state_conn.execute(
                "UPDATE wal_commits SET result_memory_id = NULL WHERE result_memory_id = ?",
                (target_id,),
            )
            self.state_conn.execute("DELETE FROM memory_state WHERE id = ?", (target_id,))
            self.state_conn.execute(
                "UPDATE tombstones SET purged_artifacts_json = ? WHERE id = ?",
                (json.dumps(purged_artifacts), target_id),
            )
            self.state_conn.execute(
                "UPDATE purge_jobs SET stage = 'state_cleaned', updated_at = ? WHERE job_id = ?",
                (now_ts, job_id),
            )
            if row is not None and row["pinned"] == 1:
                profile_ver = self._bump_profile_version(target_id, now_ts)
            self.state_conn.execute("COMMIT")
        except Exception:
            self.state_conn.execute("ROLLBACK")
            raise

        self.state_conn.execute("VACUUM")
        self.state_conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

        self._rebuild_index_blue_green()

        wal_scrub: dict[str, object] = {}
        try:
            wal_scrub = scrub_wal_events(self.paths, wal_event_ids, state_conn=self.state_conn)
            if wal_scrub.get("wal_lines_removed"):
                purged_artifacts.append(f"wal/stm_queue.jsonl({wal_scrub['wal_lines_removed']} lines)")
            if wal_scrub.get("judge_rows_removed"):
                purged_artifacts.append(f"state.db:judge_queue({wal_scrub['judge_rows_removed']} rows)")
            if wal_scrub.get("deferred_rows_removed"):
                purged_artifacts.append(
                    f"state.db:deferred_judge({wal_scrub['deferred_rows_removed']} rows)"
                )
        except OSError as exc:
            purge_warnings.append(f"WAL_SCRUB_FAILED: {exc}")

        self.state_conn.execute(
            "UPDATE purge_jobs SET stage = 'done', updated_at = ? WHERE job_id = ?",
            (int(time.time()), job_id),
        )
        ev_fields: dict[str, object] = {"job_id": job_id, "purged_artifacts": purged_artifacts, "scope": scope}
        if profile_ver is not None:
            ev_fields["profile_version"] = profile_ver
        append_state_event(self.paths.state_events_path, "PURGE", target_id, ev_fields)
        # v0.7: purge 완료 후 스냅샷 갱신 → 스냅샷에 남은 삭제 기억·엣지·묘비 불일치 제거
        snapshot_refreshed = False
        try:
            # v0.9(R6): purge마다 아카이브를 만들지 않고 스냅샷만 갱신한다
            comp = compact_events(self.paths, self.state_conn, force=True, rotate=False)
            snapshot_refreshed = bool(comp.get("snapshot_written"))
        except Exception:
            snapshot_refreshed = False
        return {
            "job_id": job_id,
            "target_id": target_id,
            "scope": scope,
            "stage": "done",
            "purged_artifacts": purged_artifacts,
            "wal_scrub": wal_scrub,
            "snapshot_refreshed": snapshot_refreshed,
            "warnings": purge_warnings,
            "warning": (
                "Git 이력, 원격 저장소, 기존 일일 스냅샷 백업은 자동 삭제되지 않으므로 "
                "유출된 키는 즉시 폐기(Revoke)하세요."
            ),
        }

    def _rebuild_index_blue_green(
        self,
        *,
        stats: Optional[dict[str, int]] = None,
        fail_on_embed_error: bool = False,
    ) -> None:
        new_index_path = self.paths.index_db_path.with_suffix(".new.db")
        if new_index_path.exists():
            new_index_path.unlink()

        new_conn, vec_loaded = connect_index_db(
            new_index_path,
            embedding_dim=self.embedding_dim,
            model_id=self.embedding_model_id,
            require_vec=False,
            embedding_provider=self.embedding_provider.provider_name,
        )
        all_rows = self.state_conn.execute("SELECT * FROM memory_state").fetchall()
        for r in all_rows:
            body = ""
            meta: dict[str, Any] = {}
            p = self.paths.vault_dir / str(r["source_path"])
            if p.exists():
                meta, body = parse_vault_markdown(p)
            body = compose_index_body(body, meta.get("decision") or parse_decision_json(r["decision_json"]))
            if r["status"] == "active" and r["integrity_status"] == "ok":
                if stats is not None:
                    stats["active"] = int(stats.get("active", 0)) + 1
                emb_bytes = None
                if vec_loaded:
                    emb_bytes = self.embedding_provider.embed(f"{r['summary']}\n{body}".strip())
                    if stats is not None:
                        if emb_bytes is None:
                            stats["embed_failed"] = int(stats.get("embed_failed", 0)) + 1
                        else:
                            stats["embedded"] = int(stats.get("embedded", 0)) + 1
                upsert_active_memory(
                    new_conn,
                    memory_id=str(r["id"]),
                    logical_id=str(r["logical_id"]),
                    kind=str(r["kind"]),
                    atom_type=r["type"],
                    scope=str(r["scope"]),
                    is_stale=int(r["is_stale"]),
                    summary=str(r["summary"]),
                    body_text=body,
                    content_hash=str(r["content_hash"]),
                    updated_at=int(r["updated_at"]),
                    vec_loaded=vec_loaded,
                    embedding=emb_bytes,
                )
            elif r["status"] in ("superseded", "expired", "archived"):
                if stats is not None:
                    stats["archived"] = int(stats.get("archived", 0)) + 1
                move_to_archive_index(
                    new_conn,
                    memory_id=str(r["id"]),
                    scope=str(r["scope"]),
                    status=str(r["status"]),
                    summary=str(r["summary"]),
                    body_text=body,
                    event_time=int(r["event_time"]),
                    vec_loaded=vec_loaded,
                )
        new_conn.close()

        if fail_on_embed_error and stats is not None and int(stats.get("embed_failed", 0)) > 0:
            # v0.11 reindex: 임베딩 일부 실패 시 기존 인덱스를 유지한다(부분 재색인 금지).
            try:
                new_index_path.unlink()
            except OSError:
                pass
            raise EmbeddingReindexError(
                f"{int(stats.get('embed_failed', 0))} embedding(s) failed; existing index kept"
            )

        self.index_conn.close()
        # Windows: 다른 프로세스(관리 CLI 등)가 index.db를 열고 있으면 sidecar unlink/os.replace가
        # PermissionError로 실패한다. 잠시 재시도하고, 실패해도 반드시 기존 DB로 재연결해
        # 실행 중인 데몬의 index_conn이 닫힌 채 남지 않도록 한다.
        try:
            last_exc: Optional[Exception] = None
            for attempt in range(5):
                try:
                    for suffix in ("-wal", "-shm"):
                        sidecar = Path(str(self.paths.index_db_path) + suffix)
                        if sidecar.exists():
                            sidecar.unlink()
                    os.replace(new_index_path, self.paths.index_db_path)
                    last_exc = None
                    break
                except OSError as exc:
                    last_exc = exc
                    time.sleep(0.1 * (attempt + 1))
            if last_exc is not None:
                raise last_exc
        finally:
            reopened, vec_loaded = connect_index_db(
                self.paths.index_db_path,
                embedding_dim=self.embedding_dim,
                model_id=self.embedding_model_id,
                require_vec=False,
                embedding_provider=self.embedding_provider.provider_name,
            )
            self.index_conn = reopened
            self.vec_loaded = vec_loaded
