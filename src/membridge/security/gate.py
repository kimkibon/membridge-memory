from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import time
from typing import Any, Literal, Optional

from membridge.config import MemBridgePaths
from membridge.decision import normalize_decision
from membridge.daemon.transactions import (
    ConflictError,
    ScopeForbiddenError,
    TransactionManager,
    new_ulid,
)
from membridge.models import EdgeInput, MemoryDraft
from membridge.security.pre_wal import sanitize_for_wal
from membridge.storage.state_db import append_state_event

TierDecision = Literal["auto", "batch_digest", "hard_hitl", "drop"]


def extract_payload_edges(payload: dict[str, Any]) -> list[EdgeInput]:
    """pending/staged payload의 edges를 검증·마스킹해 EdgeInput 목록으로 변환한다."""
    out: list[EdgeInput] = []
    for e in payload.get("edges") or []:
        if not isinstance(e, dict):
            continue
        rel = str(e.get("relation", ""))
        tid = str(e.get("target_id", "")).strip()
        if not tid or rel not in ("contradicts", "derived_from", "depends_on"):
            continue
        clean_reason = (
            sanitize_for_wal(str(e["reason"]))[0]
            if e.get("reason") is not None
            else None
        )
        out.append(EdgeInput(target_id=tid, relation=rel, reason=clean_reason))
    return out
PENDING_TTL_SECONDS = 14 * 24 * 3600
STAGED_TTL_SECONDS = 5 * 60

_TRIVIAL_UTTERANCES = frozenset(
    {
        "안녕",
        "안녕하세요",
        "네",
        "응",
        "예",
        "넵",
        "넹",
        "ㅇㅋ",
        "오케이",
        "ok",
        "okay",
        "thanks",
        "thx",
        "고마워",
        "고마워요",
        "감사",
        "감사합니다",
        "ㅎㅎ",
        "ㅋㅋ",
    }
)


def normalize_for_hash(text: str) -> str:
    return re.sub(r"\s+", " ", text.strip().lower())


def normalized_text_hash(text: str) -> str:
    return hashlib.sha256(normalize_for_hash(text).encode("utf-8")).hexdigest()


def is_trivial_utterance(text: str) -> bool:
    """1차 결정론 필터(P1-3 수정): 1글자 이하 노이즈 또는 정확히 일치하는 단순 인사·맞장구만 드롭 ("Vue", "리액트", "집 임대" 보존)."""
    cleaned = re.sub(r"[\s\.,!?~]+", "", text)
    if len(cleaned) < 2:
        return True
    return cleaned.lower() in _TRIVIAL_UTTERANCES


def check_exact_noop(state_conn: sqlite3.Connection, scope: str, summary: str) -> Optional[str]:
    """LLM 없는 NOOP은 정규화 텍스트 해시가 기존 active 기억과 완전히 일치할 때만 허용 (Ch.3 §2.1)."""
    target_norm = normalize_for_hash(summary)
    rows = state_conn.execute(
        "SELECT id, summary FROM memory_state WHERE scope = ? AND status = 'active' AND integrity_status = 'ok'",
        (scope,),
    ).fetchall()
    for r in rows:
        if normalize_for_hash(str(r["summary"])) == target_norm:
            return str(r["id"])
    return None


def decide_tier(
    *,
    action: str,
    trust_level: str,
    confidence: float,
    target_pinned: int = 0,
    target_untrusted: bool = False,
    has_user_event_evidence: bool = False,
) -> TierDecision:
    """Ch.3 §3 컨펌 티어링 매트릭스 (빈 구간 없음, 기본값 batch_digest, <0.65 drop)."""
    if confidence < 0.65:
        return "drop"

    if (
        target_pinned == 1
        or target_untrusted
        or trust_level == "external_untrusted"
        or action in ("PURGE", "SKILL_ACTIVATE", "PIN")
    ):
        return "hard_hitl"

    if action == "ADD":
        if trust_level in ("user_direct", "agent_generated"):
            return "auto" if confidence >= 0.85 else "batch_digest"
        return "batch_digest"

    if action in ("SUPERSEDE", "RETIRE"):
        if trust_level == "user_requested_revision" and has_user_event_evidence:
            return "auto" if confidence >= 0.85 else "batch_digest"
        return "batch_digest"

    return "batch_digest"


def append_wal_event(
    paths: MemBridgePaths,
    *,
    session_id: str,
    scope: str,
    role: str,
    tainted: bool,
    text: str,
    event_time: Optional[int] = None,
    valid_until: Optional[int] = None,
    edges: Optional[list[dict[str, Any]]] = None,
    kind: str = "atom",
    decision: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """Pre-WAL 정제/마스킹 후 ~/.membridge/wal/stm_queue.jsonl에 1줄 기록."""
    sanitized, findings = sanitize_for_wal(text)
    now_ts = int(time.time())
    raw_kind = str(kind).strip().lower()
    if raw_kind not in ("atom", "decision"):
        raise ValueError(f"Unsupported kind: {kind}")
    rec_kind = raw_kind
    rec_decision: dict[str, Any] = {}
    if rec_kind == "decision":
        if not isinstance(decision, dict):
            raise ValueError("decision payload required for kind='decision'")
        rec_decision = normalize_decision(decision)
    record = {
        "event_id": f"evt_{new_ulid()}",
        "session_id": session_id,
        "scope": scope,
        "role": role,
        "tainted": bool(tainted),
        "kind": rec_kind,
        "decision": rec_decision,
        "event_time": event_time if event_time is not None else now_ts,
        "valid_until": valid_until,
        "text": sanitized,
        "masked_kinds": findings,
        "edges": edges or [],
    }
    paths.wal_dir.mkdir(parents=True, exist_ok=True)
    wal_file = paths.wal_dir / "stm_queue.jsonl"
    with open(wal_file, "a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")
        f.flush()
        os.fsync(f.fileno())
    return record


def enqueue_pending_revision(
    state_conn: sqlite3.Connection,
    *,
    tier: Literal["batch_digest", "hard_hitl"],
    action: str,
    target_id: Optional[str],
    candidate_payload: dict[str, Any],
    reason: str,
) -> str:
    """대상별 pending 최대 1건 유지 + 14일 만료 + target_hash 스냅샷 저장."""
    now_ts = int(time.time())
    rev_id = f"rev_{new_ulid()}"
    target_hash: Optional[str] = None
    if target_id is not None:
        row = state_conn.execute(
            "SELECT content_hash FROM memory_state WHERE id = ?",
            (target_id,),
        ).fetchone()
        if row is not None:
            target_hash = str(row["content_hash"])

    state_conn.execute("BEGIN IMMEDIATE")
    try:
        if target_id is not None:
            state_conn.execute(
                "UPDATE pending_revisions SET status = 'expired', resolved_at = ?, candidate_payload_json = '{}' "
                "WHERE target_id = ? AND status = 'pending'",
                (now_ts, target_id),
            )
        state_conn.execute(
            """
            INSERT INTO pending_revisions(
                revision_id, tier, action, target_id, target_hash,
                candidate_payload_json, reason, status, created_at, expires_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)
            """,
            (
                rev_id,
                tier,
                action,
                target_id,
                target_hash,
                json.dumps(candidate_payload, ensure_ascii=False),
                reason,
                now_ts,
                now_ts + PENDING_TTL_SECONDS,
            ),
        )
        state_conn.execute("COMMIT")
    except Exception:
        state_conn.execute("ROLLBACK")
        raise
    return rev_id


def expire_stale_pending(state_conn: sqlite3.Connection, now_ts: Optional[int] = None) -> int:
    ts = now_ts if now_ts is not None else int(time.time())
    cur = state_conn.execute(
        "UPDATE pending_revisions SET status = 'expired', resolved_at = ?, candidate_payload_json = '{}' "
        "WHERE status = 'pending' AND expires_at < ?",
        (ts, ts),
    )
    return cur.rowcount


def stage_mutation(
    state_conn: sqlite3.Connection,
    *,
    request_id: str,
    session_id: str,
    action: Literal["SUPERSEDE", "RETIRE"],
    target_id: str,
    payload: dict[str, Any],
) -> dict[str, Any]:
    """Ch.3 §4 턴 중간 호출된 정정/폐기를 staged_mutations에 보류."""
    now_ts = int(time.time())
    state_conn.execute(
        """
        INSERT OR REPLACE INTO staged_mutations(
            request_id, session_id, action, target_id, payload_json, created_at, expires_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            request_id,
            session_id,
            action,
            target_id,
            json.dumps(payload, ensure_ascii=False),
            now_ts,
            now_ts + STAGED_TTL_SECONDS,
        ),
    )
    return {"status": "staged_until_turn_end", "request_id": request_id, "target_id": target_id}


def finalize_turn_mutations(
    tx: TransactionManager,
    *,
    session_id: str,
    allowed_scopes: set[str],
    session_tainted: bool,
    user_utterance: Optional[str],
    user_event_id: Optional[str],
) -> list[dict[str, Any]]:
    """on_turn_end 시 보류된 정정/폐기를 오염·사용자 발화 근거와 대조해 확정 또는 큐잉 (항목별 실패 격리 + 성공 후 삭제)."""
    now_ts = int(time.time())
    rows = tx.state_conn.execute(
        "SELECT * FROM staged_mutations WHERE session_id = ? ORDER BY created_at ASC",
        (session_id,),
    ).fetchall()

    results: list[dict[str, Any]] = []
    for r in rows:
        req_id = str(r["request_id"])
        action = str(r["action"])
        target_id = str(r["target_id"])
        payload = json.loads(str(r["payload_json"]))
        # I1 방어: 과거 저장된 staged payload에도 Pre-WAL 마스킹을 재적용
        if action == "SUPERSEDE":
            payload["new_summary"], _ = sanitize_for_wal(str(payload.get("new_summary", "")))
            payload["new_body"], _ = sanitize_for_wal(str(payload.get("new_body", "")))
        payload["reason"], _ = sanitize_for_wal(str(payload.get("reason", "")))
        payload_edges: list[EdgeInput] = extract_payload_edges(payload)

        if int(r["expires_at"]) < now_ts:
            tx.state_conn.execute("DELETE FROM staged_mutations WHERE request_id = ?", (req_id,))
            results.append({"request_id": req_id, "status": "expired"})
            continue

        target = tx.state_conn.execute(
            "SELECT * FROM memory_state WHERE id = ?",
            (target_id,),
        ).fetchone()
        if target is None or target["status"] != "active":
            tx.state_conn.execute("DELETE FROM staged_mutations WHERE request_id = ?", (req_id,))
            results.append({"request_id": req_id, "status": "conflict_already_modified"})
            continue

        has_evidence = bool(user_event_id and user_utterance)
        direct_in_user = False
        if has_evidence and user_utterance:
            if action == "SUPERSEDE":
                new_sum = str(payload.get("new_summary", "")).strip()
                words = [w for w in re.findall(r"[0-9A-Za-z_가-힣]{2,}", new_sum.lower())]
                if words:
                    matched = sum(1 for w in words if w in user_utterance.lower())
                    direct_in_user = (matched / len(words)) >= 0.5
            else:
                direct_in_user = True

        if session_tainted and not direct_in_user:
            trust_level = "external_untrusted"
        elif has_evidence:
            trust_level = "user_requested_revision"
        else:
            trust_level = "agent_generated"

        try:
            target_taint = json.loads(str(target["taint_flags_json"] or "[]"))
        except Exception:
            target_taint = []
        target_untrusted = str(target["trust_level"] or "") == "external_untrusted" or bool(target_taint)
        tier = decide_tier(
            action=action,
            trust_level=trust_level,
            confidence=float(payload.get("confidence", 0.9)),
            target_pinned=int(target["pinned"]),
            target_untrusted=target_untrusted,
            has_user_event_evidence=has_evidence and (not session_tainted or direct_in_user),
        )

        try:
            if tier == "auto":
                if action == "SUPERSEDE":
                    res = tx.revise_memory(
                        request_id=req_id,
                        target_id=target_id,
                        new_summary=str(payload["new_summary"]),
                        new_body=str(payload["new_body"]),
                        reason=str(payload.get("reason", "user revision")),
                        allowed_scopes=allowed_scopes,
                        trust_level=trust_level,
                        valid_until=payload.get("valid_until"),
                        session_id=session_id,
                        event_id=user_event_id,
                        decision=payload.get("decision") if isinstance(payload.get("decision"), dict) else None,
                        edges=payload_edges,
                    )
                    item_res: dict[str, Any] = {
                        "request_id": req_id,
                        "status": "committed",
                        "old_id": target_id,
                        "new_id": res.memory_id,
                        "scope": str(target["scope"]),
                    }
                else:
                    res = tx.retire_memory(
                        request_id=req_id,
                        target_id=target_id,
                        reason=str(payload.get("reason", "user retire")),
                        allowed_scopes=allowed_scopes,
                        target_status=str(payload.get("target_status", "archived")),
                        session_id=session_id,
                        event_id=user_event_id,
                    )
                    item_res = {
                        "request_id": req_id,
                        "status": "committed",
                        "id": target_id,
                        "new_status": res.status,
                        "scope": str(target["scope"]),
                    }
                    if res.warnings:
                        item_res["warnings"] = list(res.warnings)
            elif tier in ("batch_digest", "hard_hitl"):
                rev_id = enqueue_pending_revision(
                    tx.state_conn,
                    tier=tier,
                    action=action,
                    target_id=target_id,
                    candidate_payload=payload,
                    reason=str(payload.get("reason", f"queued as {tier}")),
                )
                item_res = {
                    "request_id": req_id,
                    "status": f"queued_{tier}",
                    "revision_id": rev_id,
                    "target_id": target_id,
                }
            else:
                item_res = {"request_id": req_id, "status": "dropped"}

            tx.state_conn.execute("DELETE FROM staged_mutations WHERE request_id = ?", (req_id,))
            results.append(item_res)
        except ConflictError as exc:
            tx.state_conn.execute("DELETE FROM staged_mutations WHERE request_id = ?", (req_id,))
            results.append({"request_id": req_id, "status": "conflict_already_modified", "message": str(exc)})
        except ScopeForbiddenError as exc:
            tx.state_conn.execute("DELETE FROM staged_mutations WHERE request_id = ?", (req_id,))
            results.append({"request_id": req_id, "status": "forbidden_scope", "message": str(exc)})

    return results


def approve_pending_revision(
    tx: TransactionManager,
    *,
    revision_id: str,
    allowed_scopes: set[str],
) -> dict[str, Any]:
    """분리 승인 채널에서 pending_revisions 항목 승인 (ADD/PIN/SUPERSEDE/RETIRE/ARCHIVE/PURGE 지원)."""
    now_ts = int(time.time())
    row = tx.state_conn.execute(
        "SELECT * FROM pending_revisions WHERE revision_id = ?",
        (revision_id,),
    ).fetchone()
    if row is None:
        return {"status": "not_found", "revision_id": revision_id}
    if row["status"] != "pending":
        return {"status": f"already_{row['status']}", "revision_id": revision_id}
    if int(row["expires_at"]) < now_ts:
        tx.state_conn.execute(
            "UPDATE pending_revisions SET status = 'expired', resolved_at = ?, candidate_payload_json = '{}' "
            "WHERE revision_id = ?",
            (now_ts, revision_id),
        )
        return {"status": "expired", "revision_id": revision_id}

    target_id = row["target_id"]
    target_scope: Optional[str] = None
    if target_id is not None:
        target = tx.state_conn.execute(
            "SELECT scope, status, content_hash FROM memory_state WHERE id = ?",
            (target_id,),
        ).fetchone()
        if target is None or target["status"] != "active" or str(target["content_hash"]) != str(row["target_hash"]):
            tx.state_conn.execute(
                "UPDATE pending_revisions SET status = 'expired', resolved_at = ?, candidate_payload_json = '{}' "
                "WHERE revision_id = ?",
                (now_ts, revision_id),
            )
            return {"status": "STALE_REVISION", "revision_id": revision_id}
        target_scope = str(target["scope"])

    payload = json.loads(str(row["candidate_payload_json"]))
    action = str(row["action"])
    approve_edges = extract_payload_edges(payload)
    outcome: dict[str, Any] = {"status": "approved", "revision_id": revision_id, "action": action}

    if action == "ADD":
        scope = str(payload.get("scope", "global/user"))
        if scope not in allowed_scopes:
            raise ScopeForbiddenError(f"Scope '{scope}' not permitted for approval")
        try:
            importance = float(payload.get("importance", 0.5))
        except (TypeError, ValueError):
            return {"status": "invalid_payload", "field": "importance", "revision_id": revision_id}
        if not (0.0 <= importance <= 1.0):
            return {"status": "invalid_payload", "field": "importance", "revision_id": revision_id}
        if not str(payload.get("summary", "")).strip():
            return {"status": "invalid_payload", "field": "summary", "revision_id": revision_id}
        clean_sum, _ = sanitize_for_wal(str(payload["summary"]))
        clean_body, _ = sanitize_for_wal(str(payload.get("body", payload["summary"])))
        # 사람이 명시 승인한 기억은 사용자의 승인으로 확정된 기억이므로 user_direct로 승격한다.
        # (승인 후 recall이 세션을 다시 오염시키지 않도록 taint_flags도 비운다.)
        approved_trust = "user_direct"
        approved_kind = str(payload.get("kind") or "atom")
        if approved_kind not in ("atom", "decision", "synthesis"):
            approved_kind = "atom"
        approved_decision: Optional[dict[str, Any]] = None
        approved_syn_sources: list[dict[str, str]] = []
        if approved_kind == "decision":
            raw_decision = payload.get("decision")
            if not isinstance(raw_decision, dict):
                return {"status": "invalid_payload", "field": "decision", "revision_id": revision_id}
            try:
                approved_decision = normalize_decision(raw_decision)
            except ValueError as exc:
                return {
                    "status": "invalid_payload",
                    "field": "decision",
                    "message": str(exc),
                    "revision_id": revision_id,
                }
        elif approved_kind == "synthesis":
            raw_srcs = payload.get("synthesis_sources")
            if not isinstance(raw_srcs, list) or not raw_srcs:
                return {
                    "status": "invalid_payload",
                    "field": "synthesis_sources",
                    "revision_id": revision_id,
                }
            for item in raw_srcs:
                if (
                    not isinstance(item, dict)
                    or not str(item.get("source_id") or "").strip()
                    or not str(item.get("source_hash") or "").strip()
                ):
                    return {
                        "status": "invalid_payload",
                        "field": "synthesis_sources",
                        "revision_id": revision_id,
                    }
                approved_syn_sources.append(
                    {
                        "source_id": str(item["source_id"]).strip(),
                        "source_hash": str(item["source_hash"]).strip(),
                    }
                )
        draft = MemoryDraft(
            scope=scope,
            summary=clean_sum,
            body=clean_body,
            kind=approved_kind,  # type: ignore[arg-type]
            atom_type="semantic" if approved_kind == "atom" else None,
            trust_level=approved_trust,  # type: ignore[arg-type]
            taint_flags=[],
            importance=importance,
            event_time=payload.get("event_time"),
            valid_until=payload.get("valid_until"),
            edges=approve_edges,
            decision=approved_decision,
            synthesis_sources=approved_syn_sources,
        )
        try:
            res = tx.commit_add(
                draft,
                idempotency_key=f"approve_{revision_id}",
                source_channel="cli",
                event_id=payload.get("source_event_id"),
            )
        except ValueError as exc:
            if str(exc).startswith("SYNTHESIS_SOURCE"):
                tx.state_conn.execute(
                    "UPDATE pending_revisions SET status = 'expired', resolved_at = ?, "
                    "candidate_payload_json = '{}' WHERE revision_id = ?",
                    (now_ts, revision_id),
                )
                return {
                    "status": "STALE_REVISION",
                    "reason": str(exc),
                    "revision_id": revision_id,
                }
            raise
        outcome["memory_id"] = res.memory_id
        outcome["scope"] = scope
        if approved_kind == "synthesis":
            # D3(P-09): 새 합성 승인 시 같은 scope의 기존 active synthesis를 자동 supersede.
            superseded_ids = tx.supersede_old_syntheses(
                new_id=res.memory_id,
                scope=scope,
                reason="auto-supersede: newer synthesis approved",
            )
            if superseded_ids:
                outcome["superseded_ids"] = superseded_ids
    elif action == "PIN" and target_id is not None:
        pin_val = 1 if bool(payload.get("pinned", True)) else 0
        tx.state_conn.execute("BEGIN IMMEDIATE")
        try:
            cur = tx.state_conn.execute(
                "UPDATE memory_state SET pinned = ?, updated_at = ? WHERE id = ? AND status = 'active'",
                (pin_val, now_ts, target_id),
            )
            if cur.rowcount != 1:
                tx.state_conn.execute("ROLLBACK")
                return {"status": "STALE_REVISION", "revision_id": revision_id}
            p_ver = tx._bump_profile_version(target_id, now_ts)
            tx.state_conn.execute("COMMIT")
        except Exception:
            tx.state_conn.execute("ROLLBACK")
            raise
        append_state_event(
            tx.paths.state_events_path,
            "PIN_CHANGE",
            target_id,
            {"pinned": pin_val, "profile_version": p_ver},
        )
        outcome["pinned"] = pin_val
        outcome["scope"] = target_scope
    elif action == "SUPERSEDE" and target_id is not None:
        clean_sum, _ = sanitize_for_wal(str(payload["new_summary"]))
        clean_body, _ = sanitize_for_wal(str(payload["new_body"]))
        clean_reason, _ = sanitize_for_wal(str(row["reason"]))
        rev_decision = payload.get("decision")
        if rev_decision is not None and not isinstance(rev_decision, dict):
            return {
                "status": "invalid_payload",
                "field": "decision",
                "revision_id": revision_id,
            }
        try:
            res = tx.revise_memory(
                request_id=f"approve_{revision_id}",
                target_id=target_id,
                new_summary=clean_sum,
                new_body=clean_body,
                reason=clean_reason,
                allowed_scopes=allowed_scopes,
                trust_level="user_direct",
                taint_flags=[],
                decision=rev_decision,
                valid_until=payload.get("valid_until"),
                source_channel="cli",
                edges=approve_edges,
            )
        except ValueError as exc:
            if str(exc).startswith("INVALID_DECISION") or "decision update" in str(exc):
                return {
                    "status": "invalid_payload",
                    "field": "decision",
                    "message": str(exc),
                    "revision_id": revision_id,
                }
            raise
        outcome["new_id"] = res.memory_id
        outcome["scope"] = target_scope
    elif action == "EDGE_ADD" and target_id is not None:
        if target_scope not in allowed_scopes:
            raise ScopeForbiddenError(f"Scope '{target_scope}' not permitted for approval")
        added = tx.add_edges(source_id=target_id, edges=approve_edges)
        outcome["target_id"] = target_id
        outcome["edges_added"] = added
        outcome["scope"] = target_scope
    elif action == "RETIRE" and target_id is not None:
        res = tx.retire_memory(
            request_id=f"approve_{revision_id}",
            target_id=target_id,
            reason=sanitize_for_wal(str(row["reason"]))[0],
            allowed_scopes=allowed_scopes,
            target_status=str(payload.get("target_status", "archived")),
            source_channel="cli",
        )
        outcome["new_status"] = res.status
        outcome["scope"] = target_scope
        if res.warnings:
            outcome["warnings"] = list(res.warnings)
    elif action == "ARCHIVE" and target_id is not None:
        res = tx.retire_memory(
            request_id=f"approve_{revision_id}",
            target_id=target_id,
            reason=sanitize_for_wal(str(row["reason"]))[0],
            allowed_scopes=allowed_scopes,
            target_status="archived",
            source_channel="cli",
        )
        outcome["new_status"] = res.status
        outcome["scope"] = target_scope
        if res.warnings:
            outcome["warnings"] = list(res.warnings)
    elif action == "PURGE" and target_id is not None:
        outcome["purge"] = tx.purge_memory(target_id)
        outcome["scope"] = target_scope
    else:
        return {"status": "unsupported_action", "action": action, "revision_id": revision_id}

    tx.state_conn.execute(
        "UPDATE pending_revisions SET status = 'approved', resolved_at = ?, candidate_payload_json = '{}' "
        "WHERE revision_id = ?",
        (now_ts, revision_id),
    )
    return outcome


def reject_pending_revision(
    tx: TransactionManager,
    *,
    revision_id: str,
    allowed_scopes: Optional[set[str]] = None,
    reason: Optional[str] = None,
) -> dict[str, Any]:
    """승인 대기 리비전을 거절(rejected) 처리하고 후보 payload를 0바이트 수준으로 비운다."""
    row = tx.state_conn.execute(
        "SELECT revision_id, action, target_id, status, candidate_payload_json, reason "
        "FROM pending_revisions WHERE revision_id = ?",
        (revision_id,),
    ).fetchone()
    if row is None:
        return {"status": "not_found", "revision_id": revision_id}
    if str(row["status"]) != "pending":
        return {
            "status": "already_resolved",
            "revision_id": revision_id,
            "current_status": str(row["status"]),
        }
    scope: Optional[str] = None
    target_id = row["target_id"]
    if target_id:
        trow = tx.state_conn.execute(
            "SELECT scope FROM memory_state WHERE id = ?", (target_id,)
        ).fetchone()
        if trow is not None:
            scope = str(trow["scope"])
    if scope is None:
        try:
            payload = json.loads(str(row["candidate_payload_json"] or "{}"))
            scope = str(payload.get("scope") or "") or None
        except Exception:
            scope = None
    if allowed_scopes is not None and scope is not None and scope not in allowed_scopes:
        raise PermissionError(f"FORBIDDEN_SCOPE: {scope}")
    now_ts = int(time.time())
    tx.state_conn.execute("BEGIN IMMEDIATE")
    try:
        cur = tx.state_conn.execute(
            "UPDATE pending_revisions SET status = 'rejected', resolved_at = ?, candidate_payload_json = '{}' "
            "WHERE revision_id = ? AND status = 'pending'",
            (now_ts, revision_id),
        )
        if cur.rowcount != 1:
            tx.state_conn.execute("ROLLBACK")
            return {"status": "already_resolved", "revision_id": revision_id}
        tx.state_conn.execute("COMMIT")
    except Exception:
        tx.state_conn.execute("ROLLBACK")
        raise
    out = {
        "status": "rejected",
        "revision_id": revision_id,
        "action": str(row["action"]),
        "scope": scope,
        "reason": reason or "rejected by operator",
    }
    return out
