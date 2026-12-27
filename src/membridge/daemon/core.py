from __future__ import annotations

import json
import os
import shutil
import sys
import threading
import time
from pathlib import Path
from typing import Any, Optional

from membridge.config import MemBridgeConfig, MemBridgePaths, load_config
from membridge.decision import compose_index_body, parse_decision_json
from membridge.daemon.consolidator import JudgeFn, WALConsolidator
from membridge.daemon.llm_judge import (
    SynthesisDeferError,
    create_llm_judge,
    create_llm_synthesizer,
)
from membridge.daemon.profile_renderer import render_affected_profiles, render_core_profile
from membridge.daemon.transactions import EmbeddingReindexError, TransactionManager
from membridge.retrieval.embeddings import EmbeddingProvider, create_embedding_provider
from membridge.security.gate import enqueue_pending_revision, expire_stale_pending
from membridge.storage.index_db import connect_index_db, move_to_archive_index, upsert_active_memory
from membridge.storage.snapshot import compact_events, verify_snapshot
from membridge.storage.state_db import append_state_event, connect_state_db
from membridge.storage.vault import init_vault, parse_vault_markdown, sha256_file
from membridge.synthesis import (
    MIN_SYNTHESIS_SOURCES,
    collect_synthesis_sources,
    existing_synthesis_source_sets,
    heuristic_synthesize,
)


class MemBridgeDaemon:
    """Ch.2 v0.3.1 단일 작성자 데몬 코어 (부팅 복구, verify, WAL 소비, GC, 프로필 자동 갱신)."""

    def __init__(
        self,
        paths: MemBridgePaths,
        *,
        config: Optional[MemBridgeConfig] = None,
        embedding_provider: Optional[EmbeddingProvider] = None,
        judge_fn: Optional[JudgeFn] = None,
        embedding_dim: Optional[int] = None,
        embedding_model_id: Optional[str] = None,
    ) -> None:
        self.paths = paths
        self.paths.ensure_dirs()
        self.config = config or load_config(home=paths.home)

        self.embedding_provider = embedding_provider or create_embedding_provider(self.config.embedding)
        self.embedding_dim = embedding_dim if embedding_dim is not None else self.embedding_provider.dim
        self.embedding_model_id = (
            embedding_model_id if embedding_model_id is not None else self.embedding_provider.model_id
        )

        init_vault(self.paths.vault_dir)
        self.state_conn = connect_state_db(self.paths.state_db_path)
        self.index_conn, self.vec_loaded = connect_index_db(
            self.paths.index_db_path,
            embedding_dim=self.embedding_dim,
            model_id=self.embedding_model_id,
            require_vec=False,
            embedding_provider=self.embedding_provider.provider_name,
        )
        self.tx = TransactionManager(
            self.paths,
            self.state_conn,
            self.index_conn,
            vec_loaded=self.vec_loaded,
            embedding_dim=self.embedding_dim,
            embedding_model_id=self.embedding_model_id,
            embedding_provider=self.embedding_provider,
        )

        # v0.11: Judge 모드 결정 — heuristic(기본) | host(에이전트 위임) | openai_compatible
        configured_mode = str(self.config.judge.mode).strip().lower()
        if configured_mode in ("ollama", "openai", "gemini"):
            # provider 별칭 모드: openai_compatible 경로로 처리(provider는 create_llm_judge가 해석)
            configured_mode = "openai_compatible"
        elif configured_mode not in ("heuristic", "host", "openai_compatible"):
            configured_mode = "heuristic"
        wal_kw = {"wal_rotate_bytes": self.config.judge.wal_rotate_bytes}
        if judge_fn is not None:
            self.judge_mode = "custom"
            self.consolidator = WALConsolidator(self.tx, judge_fn=judge_fn, **wal_kw)
        elif configured_mode == "host":
            self.judge_mode = "host"
            self.consolidator = WALConsolidator(self.tx, host_deferred=True, **wal_kw)
        elif configured_mode == "openai_compatible":
            llm = create_llm_judge(
                self.config.judge, self.state_conn, index_conn=self.tx.index_conn
            )
            if llm is None:
                self.judge_mode = "heuristic"
                self.consolidator = WALConsolidator(self.tx, **wal_kw)
            else:
                self.judge_mode = "openai_compatible"
                self.consolidator = WALConsolidator(self.tx, judge_fn=llm, **wal_kw)
        else:
            self.judge_mode = "heuristic"
            self.consolidator = WALConsolidator(self.tx, **wal_kw)

        # cycle 3: 합성 워커용 LLM synthesizer (Judge와 동일 provider/budget 정책, heuristic 모드면 None)
        self.synthesizer = create_llm_synthesizer(self.config.judge, self.state_conn)

        # v0.11: 인덱스 임베딩 지문 vs 현재 설정 비교 → 불일치 시 reindex_required
        self._refresh_embedding_status()

    def close(self) -> None:
        self.tx.index_conn.close()
        self.state_conn.close()

    def _refresh_embedding_status(self) -> None:
        stored: dict[str, str] = {}
        try:
            rows = self.tx.index_conn.execute(
                "SELECT key, value FROM index_meta WHERE key IN "
                "('embedding_model_id', 'embedding_dim', 'embedding_provider')"
            ).fetchall()
            stored = {str(r["key"]): str(r["value"]) for r in rows}
        except Exception:
            stored = {}
        current = {
            "provider": self.embedding_provider.provider_name,
            "model_id": self.embedding_model_id,
            "dim": str(self.embedding_dim),
        }
        stored_view = {
            "provider": stored.get("embedding_provider", ""),
            "model_id": stored.get("embedding_model_id", ""),
            "dim": stored.get("embedding_dim", ""),
        }
        self.index_embedding = stored_view
        self.embedding_fingerprint = current
        mismatch = (
            stored_view["model_id"] != current["model_id"]
            or stored_view["dim"] != current["dim"]
            or (bool(stored_view["provider"]) and stored_view["provider"] != current["provider"])
        )
        self.reindex_required = bool(mismatch and stored_view["model_id"])

    def embedding_status(self) -> dict[str, Any]:
        return {
            "provider": self.embedding_provider.provider_name,
            "model_id": self.embedding_model_id,
            "dim": self.embedding_dim,
            "indexed": dict(self.index_embedding),
            "reindex_required": bool(self.reindex_required),
            "vec_loaded": bool(self.vec_loaded),
        }

    def reindex_embeddings(self, *, dry_run: bool = False) -> dict[str, Any]:
        """v0.11: 현재 설정의 임베딩 provider/model/dim으로 active+archive 인덱스를 블루-그린 재구축한다."""
        active_count = int(
            self.state_conn.execute(
                "SELECT COUNT(*) AS c FROM memory_state WHERE status = 'active' AND integrity_status = 'ok'"
            ).fetchone()["c"]
        )
        base = {
            "provider": self.embedding_provider.provider_name,
            "model_id": self.embedding_model_id,
            "dim": self.embedding_dim,
            "active_memories": active_count,
            "reindex_required_before": bool(self.reindex_required),
        }
        if dry_run:
            return {**base, "status": "dry_run"}
        if self.embedding_provider.provider_name == "none":
            return {**base, "status": "skipped", "reason": "EMBEDDING_PROVIDER_NONE", "reindex_required": bool(self.reindex_required)}
        if not self.vec_loaded:
            return {**base, "status": "error", "error_code": "SQLITE_VEC_UNAVAILABLE", "reindex_required": bool(self.reindex_required)}
        stats: dict[str, int] = {"active": 0, "archived": 0, "embedded": 0, "embed_failed": 0}
        try:
            self.tx._rebuild_index_blue_green(stats=stats, fail_on_embed_error=True)
        except EmbeddingReindexError as exc:
            self.index_conn = self.tx.index_conn
            self.vec_loaded = self.tx.vec_loaded
            return {**base, **stats, "status": "error", "error_code": "EMBEDDING_FAILED", "message": str(exc)}
        self.index_conn = self.tx.index_conn
        self.vec_loaded = self.tx.vec_loaded
        self._refresh_embedding_status()
        return {
            **base,
            **stats,
            "status": "reindexed",
            "indexed": dict(self.index_embedding),
            "reindex_required": bool(self.reindex_required),
        }

    def judge_queue_count(self) -> int:
        return self.consolidator.judge_queue_count()

    def list_judge_queue(self, *, allowed_scopes: Optional[set[str]] = None, limit: int = 10) -> list[dict[str, Any]]:
        rows = self.state_conn.execute(
            "SELECT event_id, record_json FROM judge_queue ORDER BY enqueued_at ASC LIMIT ?",
            (max(limit * 10, 50),),
        ).fetchall()
        out: list[dict[str, Any]] = []
        for row in rows:
            try:
                record = json.loads(str(row["record_json"]))
            except Exception:
                continue
            if allowed_scopes is not None and str(record.get("scope", "global/user")) not in allowed_scopes:
                continue
            out.append({"event_id": str(row["event_id"]), "record": record})
            if len(out) >= limit:
                break
        return out

    def submit_judgment(self, event_id: str, candidates: Any) -> dict[str, Any]:
        res = self.consolidator.submit_judgment(event_id, candidates)
        if res.get("status") == "applied":
            touched = (res.get("report") or {}).get("touched_scopes") or []
            if touched:
                res["rendered_profiles"] = self.refresh_profiles(list(touched))
        return res

    def refresh_profiles(self, scopes: list[str]) -> list[str]:
        if not scopes:
            return []
        paths = render_affected_profiles(
            self.paths,
            self.state_conn,
            scopes=scopes,
            profile_cfg=self.config.profile,
        )
        return [str(p) for p in paths]

    def flush_wal(self) -> dict[str, Any]:
        rep = self.consolidator.flush()
        touched = rep.get("touched_scopes") or []
        if touched:
            rep["rendered_profiles"] = self.refresh_profiles(list(touched))
        return rep

    def retry_deferred(self, *, limit: int = 50) -> dict[str, Any]:
        """deferred_judge 대기열 재판정(LLM Judge 복구/예산 리셋 후 `flush-wal --retry-deferred`)."""
        rep = self.consolidator.retry_deferred(limit=limit)
        touched = rep.get("touched_scopes") or []
        if touched:
            rep["rendered_profiles"] = self.refresh_profiles(list(touched))
        return rep

    def deferred_judge_count(self) -> int:
        return self.consolidator.deferred_count()

    def synthesize(
        self, scope: str, *, dry_run: bool = False, limit: int = 0
    ) -> dict[str, Any]:
        """cycle 3 (3단계): 스코프의 결정들에서 반복 판단 기준을 합성해 승인 대기로 올린다.

        - 소스: 같은 스코프의 활성 결정 중 비오염·비외부(external_untrusted 제외), 최대 limit(기본 12).
        - heuristic 모드: 반복 등장 기준어를 결정론적으로 추출(2건 이상 결정에 나타난 단어).
        - LLM 모드: Judge provider/budget를 재사용. 실패 시 heuristic 폴백 없이 deferred 반환.
        - 결과는 kind='synthesis' pending_revisions(batch_digest)로만 저장되며,
          `membridge approve <revision_id> --scope <scope>`로 승인해야 프로필에 반영된다.
        """
        scope = str(scope or "").strip()
        if not scope:
            raise ValueError("scope is required")
        src_limit = int(limit) if int(limit) > 0 else 12
        sources = collect_synthesis_sources(self.state_conn, scope, limit=src_limit)
        if len(sources) < MIN_SYNTHESIS_SOURCES:
            return {
                "status": "skipped",
                "reason": "NOT_ENOUGH_SOURCES",
                "scope": scope,
                "source_count": len(sources),
                "min_sources": MIN_SYNTHESIS_SOURCES,
            }
        source_refs = [
            {"source_id": s["id"], "source_hash": s["content_hash"]} for s in sources
        ]
        source_ids = {s["id"] for s in sources}
        for syn_id, existing_ids in existing_synthesis_source_sets(
            self.state_conn, scope
        ).items():
            if existing_ids == source_ids:
                return {
                    "status": "skipped",
                    "reason": "UP_TO_DATE",
                    "scope": scope,
                    "synthesis_id": syn_id,
                    "source_count": len(sources),
                }
        synth_kind = "heuristic"
        candidate = None
        if self.synthesizer is not None:
            synth_kind = "llm"
            try:
                candidate = self.synthesizer(scope, sources)
            except SynthesisDeferError as exc:
                # LLM 합성 실패 시 저품질 heuristic으로 대체하지 않는다(Judge 실패 정책과 동일)
                return {
                    "status": "deferred",
                    "reason": exc.reason,
                    "scope": scope,
                    "synthesizer": synth_kind,
                    "source_count": len(sources),
                }
        else:
            candidate = heuristic_synthesize(scope, sources)
        if candidate is None:
            return {
                "status": "skipped",
                "reason": "NO_PATTERN",
                "scope": scope,
                "synthesizer": synth_kind,
                "source_count": len(sources),
            }
        result: dict[str, Any] = {
            "status": "preview" if dry_run else "queued_for_approval",
            "scope": scope,
            "synthesizer": synth_kind,
            "candidate": candidate.to_dict(),
            "sources": [{"id": s["id"], "summary": s["summary"]} for s in sources],
            "source_count": len(sources),
        }
        if dry_run:
            return result
        # D3(P-09): 같은 소스셋의 pending synthesis가 이미 있으면 중복 revision을 만들지 않는다.
        now_ts = int(time.time())
        for prow in self.state_conn.execute(
            "SELECT revision_id, candidate_payload_json FROM pending_revisions "
            "WHERE status = 'pending' AND action = 'ADD' AND expires_at >= ?",
            (now_ts,),
        ).fetchall():
            try:
                ppayload = json.loads(str(prow["candidate_payload_json"] or "{}"))
            except Exception:
                continue
            if str(ppayload.get("scope", "")) != scope or str(ppayload.get("kind", "")) != "synthesis":
                continue
            pending_source_ids = {
                str(item.get("source_id") or "").strip()
                for item in (ppayload.get("synthesis_sources") or [])
                if isinstance(item, dict) and str(item.get("source_id") or "").strip()
            }
            if pending_source_ids == source_ids:
                result.update({
                    "status": "skipped",
                    "reason": "PENDING_DUPLICATE",
                    "pending_revision_id": str(prow["revision_id"]),
                })
                return result
        payload = {
            "scope": scope,
            "kind": "synthesis",
            "summary": candidate.summary,
            "body": candidate.body,
            "importance": candidate.importance,
            "synthesis_sources": source_refs,
            "confidence": candidate.confidence,
        }
        rev_id = enqueue_pending_revision(
            self.state_conn,
            tier="batch_digest",
            action="ADD",
            target_id=None,
            candidate_payload=payload,
            reason="synthesis: recurring judgment criteria",
        )
        result["revision_id"] = rev_id
        result["tier"] = "batch_digest"
        return result

    def compact_events(self, *, force: bool = False, rotate: bool = True) -> dict[str, Any]:
        """v0.6: 이벤트 스냅샷/로테이션. writer lock 또는 단일 스레드 상태에서 호출해야 한다."""
        return compact_events(self.paths, self.state_conn, force=force, rotate=rotate)

    def reconcile_on_startup(self) -> dict[str, Any]:
        """Ch.2 §3 부팅 무삭제 복구: .staging 정리 -> purge 재개 -> 미등록 파일 격리 -> 해시 검증 -> index.db 동기화."""
        report: dict[str, Any] = {
            "staging_cleaned": 0,
            "resumed_purges": [],
            "quarantined_files": [],
            "verify": {},
            "index_upserted": 0,
            "index_removed": 0,
            "archive_index_upserted": 0,
            "archive_index_removed": 0,
            "expired_pending": 0,
        }

        staging_dir = self.paths.vault_dir / ".staging"
        if staging_dir.exists():
            for tmp_file in staging_dir.glob("*.tmp"):
                tmp_file.unlink()
                report["staging_cleaned"] += 1

        unfinished = self.state_conn.execute(
            "SELECT job_id, target_id FROM purge_jobs WHERE stage != 'done'"
        ).fetchall()
        for job in unfinished:
            self.tx.purge_memory(str(job["target_id"]), job_id=str(job["job_id"]))
            report["resumed_purges"].append(str(job["job_id"]))

        known_paths = {
            str(r["source_path"])
            for r in self.state_conn.execute("SELECT source_path FROM memory_state").fetchall()
        }
        tombstone_ids = {
            str(r["id"])
            for r in self.state_conn.execute("SELECT id FROM tombstones").fetchall()
        }
        quarantine_dir = self.paths.vault_dir / "_quarantine"
        quarantine_dir.mkdir(parents=True, exist_ok=True)

        for sub in ("atoms", "decisions", "mocs", "synthesis", "skills"):
            sub_dir = self.paths.vault_dir / sub
            if not sub_dir.exists():
                continue
            for md_file in sub_dir.rglob("*.md"):
                rel = md_file.relative_to(self.paths.vault_dir).as_posix()
                stem = md_file.stem
                if rel not in known_paths and stem not in tombstone_ids:
                    dest = quarantine_dir / md_file.name
                    if dest.exists():
                        dest = quarantine_dir / f"{md_file.stem}_{int(time.time())}.md"
                    shutil.move(str(md_file), str(dest))
                    report["quarantined_files"].append(rel)

        report["verify"] = self.verify_vault()

        active_state = {
            str(r["id"]): r
            for r in self.state_conn.execute(
                "SELECT * FROM memory_state WHERE status = 'active' AND integrity_status = 'ok'"
            ).fetchall()
        }
        indexed_rows = {
            str(r["id"]): (int(r["doc_rowid"]), int(r["updated_at"]))
            for r in self.tx.index_conn.execute(
                "SELECT id, doc_rowid, updated_at FROM active_memories"
            ).fetchall()
        }

        for idx_id, (doc_rowid, _) in indexed_rows.items():
            if idx_id not in active_state:
                if self.tx.vec_loaded:
                    self.tx.index_conn.execute("DELETE FROM active_vec WHERE doc_rowid = ?", (doc_rowid,))
                self.tx.index_conn.execute("DELETE FROM active_memories WHERE doc_rowid = ?", (doc_rowid,))
                report["index_removed"] += 1
        if report["index_removed"] > 0:
            self.tx.index_conn.commit()

        for mid, row in active_state.items():
            need_upsert = mid not in indexed_rows or indexed_rows[mid][1] < int(row["updated_at"])
            if need_upsert:
                p = self.paths.vault_dir / str(row["source_path"])
                body = ""
                if p.exists():
                    meta, body = parse_vault_markdown(p)
                    body = compose_index_body(
                        body, meta.get("decision") or parse_decision_json(row["decision_json"])
                    )
                else:
                    body = compose_index_body("", parse_decision_json(row["decision_json"]))
                emb = (
                    self.embedding_provider.embed(f"{row['summary']}\n{body}".strip())
                    if self.tx.vec_loaded
                    else None
                )
                upsert_active_memory(
                    self.tx.index_conn,
                    memory_id=mid,
                    logical_id=str(row["logical_id"]),
                    kind=str(row["kind"]),
                    atom_type=row["type"],
                    scope=str(row["scope"]),
                    is_stale=int(row["is_stale"]),
                    summary=str(row["summary"]),
                    body_text=body,
                    content_hash=str(row["content_hash"]),
                    updated_at=int(row["updated_at"]),
                    vec_loaded=self.tx.vec_loaded,
                    embedding=emb,
                )
                report["index_upserted"] += 1

        # P2: 아카이브 색인도 부팅 시 대사한다(상태 커밋 후 색인 이동 전 크래시로 누락된 archive_docs 복구).
        archive_state = {
            str(r["id"]): r
            for r in self.state_conn.execute(
                "SELECT id, scope, status, summary, source_path, event_time, decision_json FROM memory_state "
                "WHERE status IN ('superseded', 'expired', 'archived')"
            ).fetchall()
        }
        archived_indexed = {
            str(r["id"])
            for r in self.tx.index_conn.execute("SELECT id FROM archive_docs").fetchall()
        }
        archive_removed = 0
        for aid in sorted(archived_indexed):
            if aid not in archive_state:
                self.tx.index_conn.execute("DELETE FROM archive_docs WHERE id = ?", (aid,))
                archive_removed += 1
        if archive_removed:
            self.tx.index_conn.commit()
        archive_upserted = 0
        for aid in sorted(archive_state):
            if aid in archived_indexed:
                continue
            row = archive_state[aid]
            p = self.paths.vault_dir / str(row["source_path"])
            body = ""
            meta: dict[str, Any] = {}
            if p.exists():
                meta, body = parse_vault_markdown(p)
            body = compose_index_body(
                body, meta.get("decision") or parse_decision_json(row["decision_json"])
            )
            move_to_archive_index(
                self.tx.index_conn,
                memory_id=aid,
                scope=str(row["scope"]),
                status=str(row["status"]),
                summary=str(row["summary"]),
                body_text=body,
                event_time=int(row["event_time"]),
                vec_loaded=self.tx.vec_loaded,
            )
            archive_upserted += 1
        report["archive_index_upserted"] = archive_upserted
        report["archive_index_removed"] = archive_removed

        report["expired_pending"] = expire_stale_pending(self.state_conn)
        # v0.9: 부팅 시 스냅샷은 갱신하되 이벤트 아카이브는 만들지 않는다(로테이션은 1000줄 임계/rebuild에서만)
        report["snapshot_check"] = verify_snapshot(self.paths)
        report["events_compacted"] = self.compact_events(force=True, rotate=False)
        report["reindex_required"] = bool(self.reindex_required)
        report["embedding"] = self.embedding_status()
        report["judge_mode"] = self.judge_mode
        report["judge_pending_count"] = self.judge_queue_count()
        report["deferred_judge_count"] = self.deferred_judge_count()
        return report

    def verify_vault(self) -> dict[str, Any]:
        """Ch.2 §5 무결성 감시: 원본 무수정, 변조/누락 감지 시 즉시 색인 제거 + 경고 반환."""
        now_ts = int(time.time())
        rows = self.state_conn.execute(
            "SELECT id, scope, source_path, verified_hash, integrity_status FROM memory_state"
        ).fetchall()
        issues: list[dict[str, str]] = []
        affected_scopes: set[str] = set()

        for r in rows:
            mid = str(r["id"])
            full_path = self.paths.vault_dir / str(r["source_path"])
            if not full_path.exists():
                new_status = "missing_file"
            else:
                actual_hash = sha256_file(full_path)
                new_status = "ok" if actual_hash == str(r["verified_hash"]) else "hash_mismatch"

            if new_status != str(r["integrity_status"]):
                self.state_conn.execute(
                    "UPDATE memory_state SET integrity_status = ?, updated_at = ? WHERE id = ?",
                    (new_status, now_ts, mid),
                )
                affected_scopes.add(str(r["scope"]))
            if new_status != "ok":
                idx_row = self.tx.index_conn.execute(
                    "SELECT doc_rowid FROM active_memories WHERE id = ?", (mid,)
                ).fetchone()
                if idx_row is not None:
                    if self.tx.vec_loaded:
                        self.tx.index_conn.execute(
                            "DELETE FROM active_vec WHERE doc_rowid = ?", (idx_row["doc_rowid"],)
                        )
                    self.tx.index_conn.execute(
                        "DELETE FROM active_memories WHERE doc_rowid = ?", (idx_row["doc_rowid"],)
                    )
                    self.tx.index_conn.commit()
                issues.append({"id": mid, "source_path": str(r["source_path"]), "integrity_status": new_status})

        if affected_scopes:
            self.refresh_profiles(sorted(affected_scopes))
        snap_info = verify_snapshot(self.paths)
        return {
            "checked": len(rows),
            "issues": issues,
            "ok": len(issues) == 0 and bool(snap_info.get("ok")),
            "snapshot": snap_info,
            "reindex_required": bool(self.reindex_required),
            "embedding": self.embedding_status(),
            "judge_mode": self.judge_mode,
            "judge_pending_count": self.judge_queue_count(),
            "judge_deferred_count": self.deferred_judge_count(),
        }

    def run_gc_for_scope(
        self,
        scope: str,
        *,
        active_limit: Optional[int] = None,
        protect_importance: Optional[float] = None,
        now_ts: Optional[int] = None,
    ) -> dict[str, Any]:
        """Ch.4 §4 핵심 기억 보호형 소프트 상한 GC (config.gc 기본값 연동)."""
        ts = now_ts if now_ts is not None else int(time.time())
        limit = (
            active_limit
            if active_limit is not None
            else (
                self.config.gc.global_active_limit
                if scope == "global/user"
                else self.config.gc.project_active_limit
            )
        )
        prot_imp = (
            protect_importance
            if protect_importance is not None
            else self.config.gc.protect_importance_threshold
        )

        expired_ids: list[str] = []
        archived_ids: list[str] = []
        queued_protected_ids: list[str] = []

        exp_rows = self.state_conn.execute(
            """
            SELECT id FROM memory_state
            WHERE scope = ? AND status = 'active' AND valid_until IS NOT NULL AND valid_until < ?
            """,
            (scope, ts),
        ).fetchall()
        for r in exp_rows:
            mid = str(r["id"])
            self.tx.retire_memory(
                request_id=f"gc_exp_{mid}_{ts}",
                target_id=mid,
                reason="valid_until expired",
                allowed_scopes={scope},
                target_status="expired",
                source_channel="cli",
            )
            expired_ids.append(mid)

        candidates = self.state_conn.execute(
            """
            SELECT id, kind, importance, COALESCE(last_accessed_at, last_confirmed_at, created_at) AS last_touch
            FROM memory_state
            WHERE scope = ? AND status = 'active' AND pinned = 0
            ORDER BY last_touch ASC
            """,
            (scope,),
        ).fetchall()

        protect_kinds = {str(k).strip().lower() for k in (self.config.gc.protect_kinds or [])}
        overflow = len(candidates) - limit
        over_limit_protected = 0
        skipped_pending_protected_ids: list[str] = []
        if overflow > 0:
            dep_targets = {
                str(r["target_id"])
                for r in self.state_conn.execute(
                    """
                    SELECT DISTINCT e.target_id
                    FROM memory_edges e
                    JOIN memory_state s ON s.id = e.source_id
                    WHERE e.relation = 'depends_on' AND s.status = 'active'
                    """
                ).fetchall()
            }

            def _is_protected(row: Any) -> bool:
                return (
                    float(row["importance"]) >= prot_imp
                    or str(row["kind"]).strip().lower() in protect_kinds
                    or str(row["id"]) in dep_targets
                )

            unprotected = [r for r in candidates if not _is_protected(r)]
            protected = [r for r in candidates if _is_protected(r)]

            # v0.7 정책(C6): 일반 항목을 먼저 필요한 수만큼만 archive하고, 남은 초과분만 보호 항목으로 채운다
            remaining = overflow
            for r in unprotected:
                if remaining <= 0:
                    break
                mid = str(r["id"])
                self.tx.retire_memory(
                    request_id=f"gc_arch_{mid}_{ts}",
                    target_id=mid,
                    reason="GC active limit overflow",
                    allowed_scopes={scope},
                    target_status="archived",
                    source_channel="cli",
                )
                archived_ids.append(mid)
                remaining -= 1

            if remaining > 0:
                over_limit_protected = remaining
                existing_pending_archive = {
                    str(r["target_id"])
                    for r in self.state_conn.execute(
                        "SELECT target_id FROM pending_revisions "
                        "WHERE status = 'pending' AND action = 'ARCHIVE' AND target_id IS NOT NULL"
                    ).fetchall()
                }
                need_cover = remaining
                for r in protected:
                    if need_cover <= 0:
                        break
                    mid = str(r["id"])
                    if mid in existing_pending_archive:
                        # 동일 타깃 pending ARCHIVE가 이미 있으면 재큐잉하지 않고 커버로 계산
                        skipped_pending_protected_ids.append(mid)
                        need_cover -= 1
                        continue
                    enqueue_pending_revision(
                        self.state_conn,
                        tier="batch_digest",
                        action="ARCHIVE",
                        target_id=mid,
                        candidate_payload={"target_status": "archived"},
                        reason="GC overflow candidate (protected by importance, kind, or depends_on)",
                    )
                    queued_protected_ids.append(mid)
                    need_cover -= 1

        if expired_ids or archived_ids or queued_protected_ids:
            self.refresh_profiles([scope])

        return {
            "scope": scope,
            "expired_ids": expired_ids,
            "archived_ids": archived_ids,
            "queued_protected_ids": queued_protected_ids,
            "skipped_pending_protected_ids": skipped_pending_protected_ids,
            "over_limit_protected": over_limit_protected,
        }

    def run_gc_all_scopes(self, *, now_ts: Optional[int] = None) -> list[dict[str, Any]]:
        scopes = [
            str(r["scope"])
            for r in self.state_conn.execute(
                "SELECT DISTINCT scope FROM memory_state WHERE status = 'active'"
            ).fetchall()
        ]
        return [self.run_gc_for_scope(sc, now_ts=now_ts) for sc in scopes]

    def status(self) -> dict[str, Any]:
        """운영 현황: 건수, 설정 provider, 최근 스냅샷·무결성 상태(읽기 전용)."""
        counts = {
            str(r["status"]): int(r["c"]) for r in self.state_conn.execute(
                "SELECT status, COUNT(*) AS c FROM memory_state GROUP BY status"
            ).fetchall()
        }
        archived_total = sum(counts.get(k, 0) for k in ("archived", "expired", "superseded"))
        pending_row = self.state_conn.execute(
            "SELECT COUNT(*) AS c FROM pending_revisions WHERE status = 'pending'"
        ).fetchone()
        bad_integrity = int(
            self.state_conn.execute(
                "SELECT COUNT(*) AS c FROM memory_state WHERE integrity_status != 'ok'"
            ).fetchone()["c"]
        )
        snap = verify_snapshot(self.paths)
        snap_path = self.paths.home / "state_snapshot.json"
        try:
            snap_stat = snap_path.stat()
            snap_meta = {
                "path": str(snap_path),
                "modified_at": int(snap_stat.st_mtime),
                "size_bytes": int(snap_stat.st_size),
            }
        except OSError:
            snap_meta = {"path": str(snap_path), "modified_at": None, "size_bytes": None}
        return {
            "home": str(self.paths.home),
            "counts": {
                "active": int(counts.get("active", 0)),
                "archived": int(archived_total),
                "pending": int(pending_row["c"]),
                "total": int(sum(counts.values())),
                "by_status": counts,
            },
            "embedding": self.embedding_status(),
            "judge": {
                "mode": str(getattr(self.config.judge, "mode", "heuristic")),
                "provider": str(getattr(self.config.judge, "provider", "openai_compatible")),
                "pending": int(self.judge_queue_count()),
                "deferred": int(self.deferred_judge_count()),
            },
            "taint": {
                "idle_ttl_seconds": float(getattr(getattr(self.config, "taint", None), "idle_ttl_seconds", 0.0)),
            },
            "snapshot": {**snap, "recent": snap_meta},
            "integrity": {
                "ok": bad_integrity == 0,
                "issues": bad_integrity,
            },
            "profile_version": int(
                (
                    self.state_conn.execute(
                        "SELECT value FROM daemon_meta WHERE key = 'profile_version'"
                    ).fetchone()
                    or {"value": 0}
                )["value"]
                or 0
            ),
        }

    def set_pinned(self, memory_id: str, pinned: bool) -> dict[str, Any]:
        """분리 승인 채널 전용 pin/unpin (profile_version 갱신 + 이벤트 로그 + CORE_PROFILE 자동 갱신)."""
        now_ts = int(time.time())
        val = 1 if pinned else 0
        row = self.state_conn.execute(
            "SELECT scope FROM memory_state WHERE id = ? AND status = 'active'",
            (memory_id,),
        ).fetchone()
        if row is None:
            return {"status": "not_found_or_inactive", "id": memory_id}
        scope = str(row["scope"])

        self.state_conn.execute("BEGIN IMMEDIATE")
        try:
            cur = self.state_conn.execute(
                "UPDATE memory_state SET pinned = ?, updated_at = ? WHERE id = ? AND status = 'active'",
                (val, now_ts, memory_id),
            )
            if cur.rowcount != 1:
                self.state_conn.execute("ROLLBACK")
                return {"status": "not_found_or_inactive", "id": memory_id}
            p_ver = self.tx._bump_profile_version(memory_id, now_ts)
            self.state_conn.execute("COMMIT")
        except Exception:
            self.state_conn.execute("ROLLBACK")
            raise
        append_state_event(
            self.paths.state_events_path,
            "PIN_CHANGE",
            memory_id,
            {"pinned": val, "profile_version": p_ver},
        )
        rendered = self.refresh_profiles([scope])
        return {
            "status": "ok",
            "id": memory_id,
            "pinned": val,
            "profile_version": p_ver,
            "rendered_profiles": rendered,
        }
