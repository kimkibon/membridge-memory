from __future__ import annotations

import json
import os
import sqlite3
import time
from dataclasses import dataclass, field
from typing import Any, Optional

from membridge.daemon.profile_renderer import get_changed_pinned_since, get_profile_version
from membridge.daemon.core import MemBridgeDaemon
from membridge.daemon.transactions import ConflictError, ScopeForbiddenError, new_ulid
from membridge.decision import merge_decision_update, normalize_decision, parse_decision_json
from membridge.models import EdgeInput
from membridge.retrieval.search import (
    find_conflict_candidates,
    get_memory,
    recall_index,
    search_archive,
)
from membridge.security.gate import (
    append_wal_event,
    enqueue_pending_revision,
    normalize_for_hash,
    stage_mutation,
)
from membridge.security.pre_wal import sanitize_for_wal


DEFAULT_ASSISTANT_DOMAINS = ("work", "finance", "health", "relationships", "learning", "daily")
DEFAULT_TAINT_IDLE_TTL_SECONDS = 0.0  # 기본 비활성 (config: taint.idle_ttl_seconds)


def _has_taint_flags(raw: Any) -> bool:
    if raw is None:
        return False
    try:
        if isinstance(raw, str):
            parsed = json.loads(raw)
        else:
            parsed = raw
        return bool(parsed)
    except Exception:  # noqa: BLE001
        return str(raw).strip().lower() not in ("", "[]", "null", "none")


def _target_is_untrusted(row: sqlite3.Row) -> bool:
    return str(row["trust_level"] or "") == "external_untrusted" or _has_taint_flags(
        row["taint_flags_json"]
    )


def taint_idle_ttl_seconds(configured: float = DEFAULT_TAINT_IDLE_TTL_SECONDS) -> float:
    """세션 오염 유휴 TTL(초). config 값이 기본이며, env MEMBRIDGE_TAINT_IDLE_TTL_SECONDS가 있으면 우선한다."""
    raw = os.environ.get("MEMBRIDGE_TAINT_IDLE_TTL_SECONDS")
    if raw is not None:
        try:
            return float(raw)
        except ValueError:
            pass
    try:
        return float(configured)
    except (TypeError, ValueError):
        return DEFAULT_TAINT_IDLE_TTL_SECONDS


@dataclass
class BoundSession:
    session_id: str
    project_id: str
    agent_id: str
    mode: str = "project"  # project | assistant
    domains: tuple[str, ...] = ()
    last_seen_profile_version: int = 0
    _session_tainted: bool = field(default=False, repr=False)
    tainted_at: float = 0.0
    last_activity_at: float = field(default_factory=time.time)
    taint_idle_ttl: float = DEFAULT_TAINT_IDLE_TTL_SECONDS
    supports_turn_hooks: bool = False

    @property
    def session_tainted(self) -> bool:
        """유휴 TTL(config taint.idle_ttl_seconds, 기본 0=비활성)을 지난 오염은 자동 해제한다."""
        if not self._session_tainted:
            return False
        ttl = taint_idle_ttl_seconds(self.taint_idle_ttl)
        if ttl > 0 and (time.time() - self.last_activity_at) >= ttl:
            self._session_tainted = False
            self.tainted_at = 0.0
            return False
        return True

    @session_tainted.setter
    def session_tainted(self, value: bool) -> None:
        if value:
            if not self._session_tainted:
                self.tainted_at = time.time()
            # 오염을 새로 표시한 호출에서 곧바로 TTL 만료로 해제되지 않도록 활동 시각을 갱신한다
            self.last_activity_at = time.time()
        self._session_tainted = bool(value)

    def touch(self) -> None:
        self.last_activity_at = time.time()

    def clear_taint(self) -> None:
        self._session_tainted = False
        self.tainted_at = 0.0

    @property
    def allowed_scopes(self) -> set[str]:
        if self.mode == "assistant":
            areas = self.domains or DEFAULT_ASSISTANT_DOMAINS
            return {"global/user", f"agent/{self.agent_id}"} | {
                f"domain/{d}" for d in areas
            }
        return {"global/user", f"project/{self.project_id}", f"agent/{self.agent_id}"}

    @property
    def project_scope(self) -> str:
        return f"project/{self.project_id}"

    @property
    def default_scope(self) -> str:
        return "global/user" if self.mode == "assistant" else self.project_scope


class MemBridgeMCPAdapter:
    """Ch.5 v0.3.1 연결 단위 스코프 바인딩 + Phase 1 MCP 도구 어댑터."""

    def __init__(
        self,
        daemon: MemBridgeDaemon,
        *,
        project_id: str,
        agent_id: str,
        mode: str = "project",
        domains: Optional[list[str] | tuple[str, ...]] = None,
        supports_turn_hooks: bool = False,
    ) -> None:
        self.daemon = daemon
        clean_mode = "assistant" if str(mode).strip().lower() == "assistant" else "project"
        clean_domains: tuple[str, ...] = ()
        if clean_mode == "assistant":
            raw_domains = list(domains or DEFAULT_ASSISTANT_DOMAINS)
            for item in raw_domains:
                slug = str(item).strip().lower()
                if slug and slug not in clean_domains:
                    clean_domains += (slug,)
            if not clean_domains:
                clean_domains = DEFAULT_ASSISTANT_DOMAINS
        self.session = BoundSession(
            session_id=f"sess_{new_ulid()}",
            project_id=project_id,
            agent_id=agent_id,
            mode=clean_mode,
            domains=clean_domains,
            last_seen_profile_version=get_profile_version(daemon.state_conn),
            taint_idle_ttl=float(getattr(getattr(daemon.config, "taint", None), "idle_ttl_seconds", 0.0)),
            supports_turn_hooks=supports_turn_hooks,
        )

    def _meta(self) -> dict[str, Any]:
        current_ver = get_profile_version(self.daemon.state_conn)
        changed = (
            get_changed_pinned_since(self.daemon.state_conn, self.session.last_seen_profile_version)
            if current_ver > self.session.last_seen_profile_version
            else []
        )
        alive: list[str] = []
        removed: list[str] = []
        for cid in changed:
            row = self.daemon.state_conn.execute(
                "SELECT 1 FROM memory_state WHERE id = ? AND status = 'active' AND pinned = 1 "
                "AND integrity_status = 'ok'",
                (cid,),
            ).fetchone()
            (alive if row is not None else removed).append(cid)
        # v0.8(P1-3): 전달 시점에 확인(ack) — 같은 changed_pinned_ids가 매 호출 반복되지 않도록 세션 포인터를 전진
        self.session.last_seen_profile_version = current_ver
        # 유휴 TTL 판정은 이번 호출 활동을 갱신하기 전에 평가하고, 호출 종료 시점에 touch한다.
        tainted_now = self.session.session_tainted
        self.session.touch()
        return {
            "current_profile_version": current_ver,
            "changed_pinned_ids": alive,
            "removed_pinned_ids": removed,
            "session_tainted": tainted_now,
            # v0.11: 호스트(에이전트)가 운영 상태를 감지할 수 있도록 노출
            "reindex_required": bool(getattr(self.daemon, "reindex_required", False)),
            "judge_mode": getattr(self.daemon, "judge_mode", "heuristic"),
            "judge_pending_count": int(self.daemon.judge_queue_count())
            if hasattr(self.daemon, "judge_queue_count")
            else 0,
            "judge_deferred_count": int(self.daemon.deferred_judge_count())
            if hasattr(self.daemon, "deferred_judge_count")
            else 0,
        }

    def _scope_filtered_flush_report(self, flush_rep: dict[str, Any]) -> dict[str, Any]:
        """v0.8(P0-4): 공유 WAL flush 결과 배열을 세션 allowed_scopes로 필터링해 타 프로젝트 ID 노출을 막는다."""
        allowed = self.session.allowed_scopes
        committed = [str(x) for x in (flush_rep.get("committed_ids") or [])]
        noop = [str(x) for x in (flush_rep.get("noop_ids") or [])]
        ids = list(dict.fromkeys(committed + noop))
        scope_by_id: dict[str, str] = {}
        if ids:
            ph = ",".join("?" for _ in ids)
            for r in self.daemon.state_conn.execute(
                f"SELECT id, scope FROM memory_state WHERE id IN ({ph})", tuple(ids)
            ).fetchall():
                scope_by_id[str(r["id"])] = str(r["scope"])
        queued: list[Any] = []
        for rev_id in flush_rep.get("queued_revisions") or []:
            row = self.daemon.state_conn.execute(
                "SELECT target_id, candidate_payload_json FROM pending_revisions WHERE revision_id = ?",
                (str(rev_id),),
            ).fetchone()
            sc: Optional[str] = None
            if row is not None:
                if row["target_id"] is not None:
                    mrow = self.daemon.state_conn.execute(
                        "SELECT scope FROM memory_state WHERE id = ?", (str(row["target_id"]),)
                    ).fetchone()
                    sc = str(mrow["scope"]) if mrow is not None else None
                else:
                    try:
                        sc = json.loads(str(row["candidate_payload_json"])).get("scope")
                    except Exception:
                        sc = None
            if sc in allowed:
                queued.append(rev_id)
        out = dict(flush_rep)
        out["committed_ids"] = [i for i in committed if scope_by_id.get(i) in allowed]
        out["noop_ids"] = [i for i in noop if scope_by_id.get(i) in allowed]
        out["queued_revisions"] = queued
        return out

    EDGE_RELATIONS = ("contradicts", "derived_from", "depends_on")

    def _validate_edges(
        self, edges: Any, *, base_scope: Optional[str] = None
    ) -> tuple[list[dict[str, Any]], list[str], Optional[dict[str, Any]]]:
        """v0.6 edges 인자 검증: {target_id, relation, reason} 최대 20개.

        supersedes는 시스템 관리 전용으로 거부, target은 존재하고 엣지 허용 스코프
        ({base_scope, global/user})에 속해야 하며 reason은 마스킹한다. (v0.9: 커밋 시점 재검증 규칙과 통일)
        """
        if edges is None:
            return [], [], None
        if not isinstance(edges, list):
            return [], [], {"status": "invalid_payload", "error_code": "INVALID_EDGES"}
        if len(edges) > 20:
            return [], [], {"status": "invalid_payload", "error_code": "TOO_MANY_EDGES"}
        out: list[dict[str, Any]] = []
        masked: list[str] = []
        for e in edges:
            if not isinstance(e, dict):
                return [], [], {"status": "invalid_payload", "error_code": "INVALID_EDGE"}
            rel = str(e.get("relation") or "")
            target_id = str(e.get("target_id") or "").strip()
            if rel == "supersedes" or rel not in self.EDGE_RELATIONS:
                return (
                    [],
                    [],
                    {
                        "status": "invalid_payload",
                        "error_code": "INVALID_EDGE_RELATION",
                        "relation": rel,
                        "hint": "Allowed relations: contradicts, derived_from, depends_on",
                    },
                )
            if not target_id:
                return [], [], {"status": "invalid_payload", "error_code": "EDGE_TARGET_NOT_FOUND"}
            row = self.daemon.state_conn.execute(
                "SELECT scope FROM memory_state WHERE id = ?", (target_id,)
            ).fetchone()
            if row is None:
                return (
                    [],
                    [],
                    {
                        "status": "invalid_payload",
                        "error_code": "EDGE_TARGET_NOT_FOUND",
                        "target_id": target_id,
                    },
                )
            if str(row["scope"]) not in {base_scope or self.session.project_scope, "global/user"}:
                raise ScopeForbiddenError(f"FORBIDDEN_SCOPE: {target_id}")
            reason_val = e.get("reason")
            clean_reason: Optional[str] = None
            if reason_val is not None and str(reason_val).strip():
                clean_reason, mk = sanitize_for_wal(str(reason_val))
                masked.extend(mk)
            out.append({"target_id": target_id, "relation": rel, "reason": clean_reason})
        return out, masked, None

    def _ids_tainted(self, ids: list[str]) -> bool:
        if not ids:
            return False
        ph = ",".join("?" for _ in ids)
        rows = self.daemon.state_conn.execute(
            f"SELECT trust_level, taint_flags_json FROM memory_state WHERE id IN ({ph})",
            tuple(ids),
        ).fetchall()
        for r in rows:
            if str(r["trust_level"]) == "external_untrusted":
                return True
            flags = str(r["taint_flags_json"] or "[]").strip()
            if flags not in ("[]", "", "null"):
                return True
        return False

    def tool_recall_index(
        self,
        *,
        query: str,
        kinds: Optional[list[str]] = None,
        limit: int = 10,
        include_untrusted: bool = False,
    ) -> dict[str, Any]:
        items = recall_index(
            self.daemon.state_conn,
            self.daemon.tx.index_conn,
            query=query,
            allowed_scopes=self.session.allowed_scopes,
            kinds=kinds,
            limit=limit,
            vec_loaded=self.daemon.tx.vec_loaded,
            embedding_provider=self.daemon.embedding_provider,
            include_untrusted=bool(include_untrusted),
        )
        # D7 보완: 요약만 노출돼도 오염 기억이 섞이면 세션을 오염 표시한다
        if items and not self.session.session_tainted:
            if self._ids_tainted([str(it["id"]) for it in items]):
                self.session.session_tainted = True
        return {"items": items, "meta": self._meta()}

    def tool_get_memory(self, *, ids: list[str]) -> dict[str, Any]:
        docs = get_memory(
            self.daemon.state_conn,
            self.daemon.paths.vault_dir,
            ids=ids,
            allowed_scopes=self.session.allowed_scopes,
            index_conn=self.daemon.tx.index_conn,
            vec_loaded=self.daemon.tx.vec_loaded,
        )
        # P2 서버 측 오염 자동 전파: external_untrusted 또는 taint_flags가 있는 기억을 읽으면 세션 오염 표시
        for d in docs:
            if d.get("trust_level") == "external_untrusted" or d.get("taint_flags"):
                self.session.session_tainted = True
                break
        return {"memories": docs, "meta": self._meta()}

    def _resolve_flush_outcome(self, event_id: str) -> tuple[str, Optional[str], Optional[str]]:
        """공유 WAL flush 후 이 호출의 event_id가 어떤 결과가 되었는지 원장에서 조회한다."""
        conn = self.daemon.state_conn
        try:
            prow = conn.execute(
                "SELECT revision_id FROM pending_revisions "
                "WHERE status = 'pending' AND json_extract(candidate_payload_json, '$.source_event_id') = ? "
                "ORDER BY created_at DESC LIMIT 1",
                (event_id,),
            ).fetchone()
        except sqlite3.OperationalError:
            prow = None
        if prow is not None:
            # v0.7: 동일 이벤트에 승인 대기(예: 오염 세션 NOOP EDGE_ADD)가 있으면 wal_commits보다 우선 보고
            return "queued_for_approval", None, str(prow["revision_id"])
        row = conn.execute(
            "SELECT action, result_memory_id FROM wal_commits "
            "WHERE event_id = ? AND action IN ('ADD', 'NOOP') ORDER BY committed_at DESC LIMIT 1",
            (event_id,),
        ).fetchone()
        if row is not None:
            if row["action"] == "ADD":
                return "committed", (str(row["result_memory_id"]) if row["result_memory_id"] else None), None
            return "noop", (str(row["result_memory_id"]) if row["result_memory_id"] else None), None
        drow = conn.execute(
            "SELECT 1 FROM wal_commits WHERE event_id = ? AND action = 'DEFER' LIMIT 1",
            (event_id,),
        ).fetchone()
        if drow is not None:
            return "deferred", None, None
        return "dropped", None, None

    def tool_remember(
        self,
        *,
        content: str,
        event_time: Optional[int] = None,
        valid_until: Optional[int] = None,
        force: bool = False,
        flush: bool = False,
        edges: Optional[list[dict[str, Any]]] = None,
        scope: Optional[str] = None,
        role: str = "agent",
        kind: str = "atom",
        decision: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        """신규 기억 큐잉: 정밀 FTS 충돌 검사(force=True로 우회 가능) + 선택적 즉시 소비(flush=True로 read-your-writes 지원).

        role: 이 호출자를 기본 'agent'로 본다(WAL trust_level=agent_generated). 사용자의 명시적 발화를
        그대로 옮기는 경우에만 role='user'를 지정한다(user_direct 자동 커밋 경로).
        kind: 'atom'(기본) 또는 'decision'. decision 지정 시 kind='decision'이고 decision 객체가 필수다:
        {chosen, context?, alternatives?: [{option, why_not}], rationale?, revisit_if?: [..]}.
        """
        req_scope = scope or self.session.default_scope
        if req_scope not in self.session.allowed_scopes:
            raise ScopeForbiddenError(f"FORBIDDEN_SCOPE: {req_scope}")
        raw_kind = str(kind).strip().lower()
        if raw_kind not in ("atom", "decision"):
            return {
                "status": "invalid_payload",
                "error_code": "INVALID_KIND",
                "hint": "remember kind must be 'atom' or 'decision'",
                "meta": self._meta(),
            }
        req_kind = raw_kind
        req_decision: Optional[dict[str, Any]] = None
        if req_kind == "decision":
            if not isinstance(decision, dict):
                return {
                    "status": "invalid_payload",
                    "error_code": "DECISION_REQUIRED",
                    "hint": "kind='decision' requires decision={chosen, context?, alternatives?, rationale?, revisit_if?}",
                    "meta": self._meta(),
                }
            try:
                req_decision = normalize_decision(decision)
            except ValueError as exc:
                return {
                    "status": "invalid_payload",
                    "error_code": "INVALID_DECISION",
                    "message": str(exc),
                    "meta": self._meta(),
                }
        elif decision:
            return {
                "status": "invalid_payload",
                "error_code": "DECISION_NOT_ALLOWED",
                "hint": "Pass kind='decision' together with a decision object.",
                "meta": self._meta(),
            }
        wal_role = "user" if str(role).strip().lower() == "user" else "agent"
        edge_norm, edge_masked, edge_err = self._validate_edges(edges, base_scope=req_scope)
        if edge_err is not None:
            return {**edge_err, "meta": self._meta()}
        # 프로젝트 세션에서 전역 스코프로 정책을 승격하는 쓰기는 에이전트 자율 커밋을 금지한다.
        # 사용자 직접 발화(role=user)만 예외이며, 그 외에는 hard_hitl 승인 대기(pending_revisions)로 보낸다.
        if self.session.mode == "project" and req_scope == "global/user" and wal_role != "user":
            summary_line = (content.splitlines()[0] if content.splitlines() else content).strip()[:160]
            candidate_payload = {
                "scope": req_scope,
                "trust_level": "agent_generated",
                "kind": req_kind,
                "decision": req_decision or {},
                "summary": summary_line,
                "body": content,
                "importance": 0.5,
                "edges": edge_norm or [],
            }
            rev_id = enqueue_pending_revision(
                self.daemon.state_conn,
                tier="hard_hitl",
                action="ADD",
                target_id=None,
                candidate_payload=candidate_payload,
                reason="global scope promotion from project session requires approval",
            )
            return {
                "status": "approval_required",
                "error_code": "GLOBAL_SCOPE_APPROVAL_REQUIRED",
                "approval_required": True,
                "tier": "hard_hitl",
                "revision_id": rev_id,
                "scope": req_scope,
                "hint": "Project-session global writes require approval; retry with role='user' only for an explicit user instruction, or approve the pending revision.",
                "meta": self._meta(),
            }
        if not force:
            hits = find_conflict_candidates(
                self.daemon.tx.index_conn,
                content=content,
                allowed_scopes=self.session.allowed_scopes,
                limit=3,
                state_conn=self.daemon.state_conn,
                include_untrusted=False,
            )
            # I9: 완전 동일 문장은 충돌이 아니라 NOOP 후보이므로 WAL로 흘려보내 confirm_count 경로를 타게 한다
            predicted_summary = (content.splitlines()[0] if content.splitlines() else content).strip()[:160]
            norm_pred = normalize_for_hash(predicted_summary)
            hits = [h for h in hits if normalize_for_hash(str(h["summary"])) != norm_pred]
            if hits:
                return {
                    "status": "needs_revise",
                    "conflict_target_ids": [h["id"] for h in hits],
                    "conflicts": hits,
                    "hint": "Inspect conflict_target_ids and call revise_memory, or call remember(..., force=True) if this is an independent fact.",
                    "meta": self._meta(),
                }

        rec = append_wal_event(
            self.daemon.paths,
            session_id=self.session.session_id,
            scope=req_scope,
            role=wal_role,
            tainted=self.session.session_tainted,
            text=content,
            event_time=event_time,
            valid_until=valid_until,
            edges=edge_norm,
            kind=req_kind,
            decision=req_decision,
        )
        if flush:
            flush_rep = self._scope_filtered_flush_report(self.daemon.flush_wal())
            my_status, my_memory_id, my_revision_id = self._resolve_flush_outcome(rec["event_id"])
            return {
                "status": "committed" if flush_rep["committed_ids"] else "flushed",
                "queued_id": rec["event_id"],
                "my_status": my_status,
                "my_memory_id": my_memory_id,
                "my_revision_id": my_revision_id,
                "committed_ids": flush_rep["committed_ids"],
                "queued_revisions": flush_rep["queued_revisions"],
                "noop_ids": flush_rep["noop_ids"],
                "valid_until": valid_until,
                "hint": "flush=True drains the shared WAL; committed_ids/queued_revisions/noop_ids are filtered to your session scopes. Use my_status/my_memory_id for this call.",
                "meta": self._meta(),
            }

        return {
            "status": "queued",
            "queued_id": rec["event_id"],
            "valid_until": valid_until,
            "scope": req_scope,
            "hint": "Queued in WAL; pass flush=True for immediate read-your-writes or wait for daemon flush.",
            "meta": self._meta(),
        }

    def reset_session(self) -> dict[str, Any]:
        """새 대화 시작 등에 서버 측 세션 오염 표시를 명시적으로 초기화한다."""
        was_tainted = bool(self.session.session_tainted)
        self.session.clear_taint()
        return {
            "status": "reset",
            "session_id": self.session.session_id,
            "was_tainted": was_tainted,
            "session_tainted": False,
            "meta": self._meta(),
        }

    def tool_revise_memory(
        self,
        *,
        request_id: str,
        target_id: str,
        new_summary: str,
        new_body: str,
        reason: str,
        valid_until: Optional[int] = None,
        edges: Optional[list[dict[str, Any]]] = None,
        decision: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        row = self.daemon.state_conn.execute(
            "SELECT scope, status, pinned, kind, decision_json, trust_level, taint_flags_json "
            "FROM memory_state WHERE id = ?",
            (target_id,),
        ).fetchone()
        if row is None:
            return {
                "status": "not_found",
                "error_code": "MEMORY_NOT_FOUND",
                "target_id": target_id,
                "meta": self._meta(),
            }
        if str(row["scope"]) not in self.session.allowed_scopes:
            raise ScopeForbiddenError(f"FORBIDDEN_SCOPE: {target_id}")
        if str(row["status"]) != "active":
            raise ConflictError(f"CONFLICT_ALREADY_MODIFIED: {target_id} is {row['status']}")

        edge_norm, edge_masked, edge_err = self._validate_edges(edges, base_scope=str(row["scope"]))
        if edge_err is not None:
            return {**edge_err, "meta": self._meta()}

        # I1: MCP revise 입력도 Pre-WAL 정제·마스킹을 통과시켜 Vault/pending 원문 저장을 막는다
        clean_summary, m_sum = sanitize_for_wal(new_summary)
        clean_body, m_body = sanitize_for_wal(new_body)
        clean_reason, m_reason = sanitize_for_wal(reason)
        masked_kinds = sorted(set(m_sum + m_body + m_reason + edge_masked))
        updated_decision: Optional[dict[str, Any]] = None
        if decision is not None:
            if str(row["kind"]) != "decision":
                return {
                    "status": "invalid_payload",
                    "error_code": "DECISION_UPDATE_NOT_ALLOWED",
                    "message": "decision update is only allowed for kind='decision'",
                    "target_id": target_id,
                    "meta": self._meta(),
                }
            if not isinstance(decision, dict):
                return {
                    "status": "invalid_payload",
                    "error_code": "INVALID_DECISION",
                    "message": "decision must be an object",
                    "target_id": target_id,
                    "meta": self._meta(),
                }
            old_decision = parse_decision_json(row["decision_json"]) if row["decision_json"] else {}
            try:
                updated_decision = merge_decision_update(old_decision, decision)
            except ValueError as exc:
                return {
                    "status": "invalid_payload",
                    "error_code": "INVALID_DECISION",
                    "message": str(exc),
                    "target_id": target_id,
                    "meta": self._meta(),
                }
        payload = {
            "new_summary": clean_summary,
            "new_body": clean_body,
            "reason": clean_reason,
            "valid_until": valid_until,
            "edges": edge_norm,
        }
        if updated_decision is not None:
            payload["decision"] = updated_decision
        # I2 + P1-2 + D3(P-07): 세션 오염·pinned·untrusted/tainted 대상 변이는 hard_hitl (Ch.3 §3)
        tier = (
            "hard_hitl"
            if (self.session.session_tainted or int(row["pinned"]) == 1 or _target_is_untrusted(row))
            else "batch_digest"
        )
        if not self.session.supports_turn_hooks:
            rev_id = enqueue_pending_revision(
                self.daemon.state_conn,
                tier=tier,
                action="SUPERSEDE",
                target_id=target_id,
                candidate_payload=payload,
                reason=clean_reason,
            )
            self.daemon.refresh_profiles([self.session.project_scope])
            return {
                "status": "queued_batch_digest" if tier == "batch_digest" else "queued_hard_hitl",
                "tier": tier,
                "revision_id": rev_id,
                "target_id": target_id,
                "masked_kinds": masked_kinds,
                "meta": self._meta(),
            }

        staged = stage_mutation(
            self.daemon.state_conn,
            request_id=request_id,
            session_id=self.session.session_id,
            action="SUPERSEDE",
            target_id=target_id,
            payload=payload,
        )
        return {**staged, "masked_kinds": masked_kinds, "meta": self._meta()}

    def tool_retire_memory(
        self,
        *,
        request_id: str,
        target_id: str,
        reason: str,
        target_status: str = "archived",
    ) -> dict[str, Any]:
        row = self.daemon.state_conn.execute(
            "SELECT scope, status, pinned, trust_level, taint_flags_json FROM memory_state WHERE id = ?",
            (target_id,),
        ).fetchone()
        if row is None:
            return {
                "status": "not_found",
                "error_code": "MEMORY_NOT_FOUND",
                "target_id": target_id,
                "meta": self._meta(),
            }
        if str(row["scope"]) not in self.session.allowed_scopes:
            raise ScopeForbiddenError(f"FORBIDDEN_SCOPE: {target_id}")
        if str(row["status"]) != "active":
            raise ConflictError(f"CONFLICT_ALREADY_MODIFIED: {target_id} is {row['status']}")

        # I1: retire reason도 마스킹 후 저장
        clean_reason, m_reason = sanitize_for_wal(reason)
        payload = {"reason": clean_reason, "target_status": target_status}
        # D3(P-07): 세션 오염·pinned·untrusted/tainted 대상 변이는 hard_hitl
        tier = (
            "hard_hitl"
            if (self.session.session_tainted or int(row["pinned"]) == 1 or _target_is_untrusted(row))
            else "batch_digest"
        )
        if not self.session.supports_turn_hooks:
            rev_id = enqueue_pending_revision(
                self.daemon.state_conn,
                tier=tier,
                action="RETIRE",
                target_id=target_id,
                candidate_payload=payload,
                reason=clean_reason,
            )
            self.daemon.refresh_profiles([self.session.project_scope])
            return {
                "status": "queued_batch_digest" if tier == "batch_digest" else "queued_hard_hitl",
                "tier": tier,
                "revision_id": rev_id,
                "target_id": target_id,
                "masked_kinds": sorted(set(m_reason)),
                "meta": self._meta(),
            }

        staged = stage_mutation(
            self.daemon.state_conn,
            request_id=request_id,
            session_id=self.session.session_id,
            action="RETIRE",
            target_id=target_id,
            payload=payload,
        )
        return {**staged, "masked_kinds": sorted(set(m_reason)), "meta": self._meta()}

    def tool_list_pending(
        self,
        *,
        tier: Optional[str] = None,
        limit: int = 20,
    ) -> dict[str, Any]:
        allowed = sorted(self.session.allowed_scopes)
        ph = ",".join("?" for _ in allowed)
        sql = (
            "SELECT p.revision_id, p.tier, p.action, p.target_id, p.reason, p.expires_at "
            "FROM pending_revisions p "
            "LEFT JOIN memory_state m ON m.id = p.target_id "
            "WHERE p.status = 'pending' "
            f"AND COALESCE(m.scope, CASE WHEN json_valid(p.candidate_payload_json) "
            f"THEN json_extract(p.candidate_payload_json, '$.scope') ELSE NULL END) IN ({ph}) "
        )
        params: list[Any] = list(allowed)
        if tier:
            sql += "AND p.tier = ? "
            params.append(tier)
        sql += "ORDER BY p.created_at DESC LIMIT ?"
        params.append(limit)
        rows = self.daemon.state_conn.execute(sql, tuple(params)).fetchall()
        return {"pending": [dict(r) for r in rows], "meta": self._meta()}

    def tool_list_judge_queue(self, *, limit: int = 10) -> dict[str, Any]:
        """v0.11 host Judge 모드: 판정 대기 중인 WAL 레코드를 세션 스코프 내에서 반환한다."""
        records = self.daemon.list_judge_queue(
            allowed_scopes=self.session.allowed_scopes, limit=limit
        )
        return {
            "records": records,
            "pending_count": int(self.daemon.judge_queue_count()),
            "judge_mode": getattr(self.daemon, "judge_mode", "heuristic"),
            "meta": self._meta(),
        }

    def tool_submit_judgments(self, *, items: Any) -> dict[str, Any]:
        """v0.11 host Judge 모드: 에이전트가 판단한 후보 목록을 제출해 WAL 레코드에 적용한다."""
        if not isinstance(items, list) or not items:
            return {
                "status": "invalid_payload",
                "error_code": "INVALID_JUDGMENT",
                "meta": self._meta(),
            }
        results: list[dict[str, Any]] = []
        for item in items[:20]:
            if not isinstance(item, dict):
                results.append({"status": "invalid_payload", "error_code": "INVALID_JUDGMENT"})
                continue
            event_id = str(item.get("event_id", ""))
            row = self.daemon.state_conn.execute(
                "SELECT record_json FROM judge_queue WHERE event_id = ?", (event_id,)
            ).fetchone()
            if row is None:
                results.append({"status": "not_found", "event_id": event_id})
                continue
            try:
                record = json.loads(str(row["record_json"]))
            except Exception:
                results.append({"status": "invalid_payload", "error_code": "INVALID_JUDGMENT"})
                continue
            if str(record.get("scope", "global/user")) not in self.session.allowed_scopes:
                raise ScopeForbiddenError(f"FORBIDDEN_SCOPE: {event_id}")
            try:
                res = self.daemon.submit_judgment(event_id, item.get("candidates"))
            except ValueError as exc:
                res = {"status": "invalid_payload", "error_code": "INVALID_JUDGMENT", "message": str(exc)}
            results.append(res)
        return {"results": results, "meta": self._meta()}

    def tool_search_archive(
        self,
        *,
        query: str,
        include_superseded: bool = True,
        limit: int = 5,
        include_untrusted: bool = False,
    ) -> dict[str, Any]:
        items = search_archive(
            self.daemon.tx.index_conn,
            query=query,
            allowed_scopes=self.session.allowed_scopes,
            include_superseded=include_superseded,
            limit=limit,
            state_conn=self.daemon.state_conn,
            include_untrusted=bool(include_untrusted),
        )
        # recall_index와 동일한 오염 계약: 명시적으로 연 untrusted 아카이브 요약도 세션을 오염시킨다.
        if items and not self.session.session_tainted:
            if self._ids_tainted([str(it.get("id")) for it in items]):
                self.session.session_tainted = True
        return {"items": items, "meta": self._meta()}
