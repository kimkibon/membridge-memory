from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

from membridge.daemon.transactions import TransactionManager
from membridge.decision import normalize_decision
from membridge.models import EdgeInput, MemoryDraft
from membridge.security.gate import (
    check_exact_noop,
    decide_tier,
    enqueue_pending_revision,
    is_trivial_utterance,
    normalized_text_hash,
)
from membridge.security.pre_wal import sanitize_for_wal


@dataclass
class JudgeCandidate:
    action: str  # ADD | NOOP | DEFER
    summary: str
    body: str
    confidence: float = 0.9
    importance: float = 0.5
    reason: str = "consolidated from WAL"
    edges: list[dict[str, Any]] = field(default_factory=list)
    kind: str = "atom"  # atom | decision
    decision: dict[str, Any] = field(default_factory=dict)


JudgeFn = Callable[[dict[str, Any]], list[JudgeCandidate]]

EDGE_RELATIONS = ("contradicts", "derived_from", "depends_on")


def _new_report() -> dict[str, Any]:
    return {
        "processed_events": 0,
        "committed_ids": [],
        "touched_scopes": [],
        "queued_revisions": [],
        "noop_ids": [],
        "dropped": 0,
        "deferred": 0,
        "judge_enqueued": 0,
        "corrupt_lines": 0,
        "wal_rotated": False,
        "deferred_queue_added": 0,
        "deferred_remaining": 0,
    }


def _normalize_edge_dicts(raw: Any) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    if not isinstance(raw, list):
        return out
    for e in raw:
        if not isinstance(e, dict):
            continue
        rel = str(e.get("relation", ""))
        tid = str(e.get("target_id", ""))
        if tid and rel in EDGE_RELATIONS:
            out.append({"target_id": tid, "relation": rel, "reason": e.get("reason")})
    return out


def _to_edge_inputs(edge_dicts: list[dict[str, Any]]) -> list[EdgeInput]:
    return [
        EdgeInput(target_id=str(e["target_id"]), relation=e["relation"], reason=e.get("reason"))
        for e in edge_dicts
        if e.get("target_id") and e.get("relation") in EDGE_RELATIONS
    ]


def _clamp01(value: Any, default: float) -> float:
    try:
        f = float(value)
    except (TypeError, ValueError):
        return default
    if f != f:  # NaN
        return default
    return max(0.0, min(1.0, f))


def coerce_candidates(raw: Any, record: dict[str, Any], *, max_candidates: int = 5) -> list[JudgeCandidate]:
    """Judge 출력(LLM JSON 또는 호스트 제출)을 안전한 JudgeCandidate 목록으로 검증·정규화한다.

    허용 action은 ADD|NOOP|DEFER뿐이며, 요약/본문 길이·확률 범위를 제한하고 reason은 마스킹한다.
    LLM/호스트가 임의 edges를 주입하지 못하도록 엣지는 원본 WAL 레코드의 것만 사용한다.
    """
    if isinstance(raw, dict) and "candidates" in raw:
        raw = raw.get("candidates")
    if not isinstance(raw, list):
        raise ValueError("candidates must be a list")
    record_edges = _normalize_edge_dicts(record.get("edges"))
    out: list[JudgeCandidate] = []
    for item in raw[:max_candidates]:
        if not isinstance(item, dict):
            continue
        action = str(item.get("action", "")).strip().upper()
        if action not in ("ADD", "NOOP", "DEFER"):
            continue
        summary = str(item.get("summary") or "").strip()[:200]
        body = str(item.get("body") or "").strip()[:20000]
        if action == "ADD" and not summary:
            continue
        if action == "ADD" and not body:
            body = summary
        raw_reason = str(item.get("reason") or "consolidated from WAL")[:300]
        clean_reason, _ = sanitize_for_wal(raw_reason)
        kind = str(item.get("kind") or "atom").strip().lower()
        if kind not in ("atom", "decision"):
            kind = "atom"
        decision: dict[str, Any] = {}
        if kind == "decision":
            raw_decision = item.get("decision")
            if not isinstance(raw_decision, dict):
                kind = "atom"
            else:
                try:
                    decision = normalize_decision(raw_decision)
                except ValueError:
                    continue
        out.append(
            JudgeCandidate(
                action=action,
                summary=summary,
                body=body,
                confidence=_clamp01(item.get("confidence", 0.7), 0.7),
                importance=_clamp01(item.get("importance", 0.5), 0.5),
                reason=clean_reason[:300] or "consolidated from WAL",
                edges=record_edges,
                kind=kind,
                decision=decision,
            )
        )
    if not out:
        raise ValueError("no valid judge candidates")
    return out


def default_heuristic_judge(record: dict[str, Any]) -> list[JudgeCandidate]:
    """외부 LLM Judge 키가 없을 때 동작하는 결정론적 기본 판정기."""
    text = str(record.get("text", "")).strip()
    if not text:
        return []
    first_line = text.splitlines()[0].strip()
    summary = first_line[:160]
    kind = "decision" if str(record.get("kind") or "atom") == "decision" else "atom"
    decision: dict[str, Any] = {}
    if kind == "decision" and isinstance(record.get("decision"), dict):
        try:
            decision = normalize_decision(record.get("decision"))
        except ValueError:
            kind, decision = "atom", {}
    else:
        kind = "atom"
    return [
        JudgeCandidate(
            action="ADD",
            summary=summary,
            body=text,
            confidence=0.9 if record.get("role") == "user" else 0.75,
            importance=0.5,
            reason="WAL consolidation",
            edges=_normalize_edge_dicts(record.get("edges")),
            kind=kind,
            decision=decision,
        )
    ]


class WALConsolidator:
    """Ch.2 §2.1 & Ch.3 §2 WAL(stm_queue.jsonl) 소비 -> 필터 -> Judge -> 멱등 커밋/큐잉 파이프라인."""

    STREAM_NAME = "stm_queue"

    def __init__(
        self,
        tx: TransactionManager,
        *,
        judge_fn: Optional[JudgeFn] = None,
        host_deferred: bool = False,
        wal_rotate_bytes: int = 1_048_576,
    ) -> None:
        self.tx = tx
        self.judge_fn: JudgeFn = judge_fn or default_heuristic_judge
        # v0.11: host 모드에서는 데몬이 휴리스틱 판정을 하지 않고 원문 레코드를 judge_queue에 적재한다.
        self.host_deferred = bool(host_deferred)
        # P1: 소비 완료된 WAL이 이 크기 이상이면 회전한다(0이면 비활성).
        self.wal_rotate_bytes = int(wal_rotate_bytes)

    def _get_offset(self) -> int:
        row = self.tx.state_conn.execute(
            "SELECT last_byte_offset FROM wal_offsets WHERE stream_name = ?",
            (self.STREAM_NAME,),
        ).fetchone()
        return int(row["last_byte_offset"]) if row is not None else 0

    def _save_offset(self, event_id: str, byte_offset: int) -> None:
        now_ts = int(time.time())
        self.tx.state_conn.execute(
            """
            INSERT INTO wal_offsets(stream_name, last_event_id, last_byte_offset, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(stream_name) DO UPDATE SET
                last_event_id = excluded.last_event_id,
                last_byte_offset = excluded.last_byte_offset,
                updated_at = excluded.updated_at
            """,
            (self.STREAM_NAME, event_id, byte_offset, now_ts),
        )

    def _mark_deferred(self, event_id: str, record: dict[str, Any], error: str = "") -> None:
        now_ts = int(time.time())
        session_id = str(record.get("session_id", "")) or None
        self.tx.state_conn.execute(
            """
            INSERT OR IGNORE INTO wal_commits(
                idempotency_key, source_channel, session_id, event_id,
                action, result_memory_id, committed_at
            ) VALUES (?, 'wal', ?, ?, 'DEFER', NULL, ?)
            """,
            (f"{event_id}:defer", session_id, event_id, now_ts),
        )
        self._store_deferred(event_id, record, error)

    def _store_deferred(self, event_id: str, record: dict[str, Any], error: str) -> None:
        """cycle 2: 보류된 원문 레코드를 재판정 대기열(deferred_judge)에 보존한다(WAL 회전과 무관)."""
        if not event_id or not isinstance(record, dict):
            return
        now_ts = int(time.time())
        self.tx.state_conn.execute(
            """
            INSERT INTO deferred_judge(event_id, record_json, attempts, last_error, deferred_at, updated_at)
            VALUES (?, ?, 0, ?, ?, ?)
            ON CONFLICT(event_id) DO UPDATE SET
                record_json = excluded.record_json,
                last_error = excluded.last_error,
                updated_at = excluded.updated_at
            """,
            (event_id, json.dumps(record, ensure_ascii=False), (error or "")[:300], now_ts, now_ts),
        )

    def _bump_deferred(self, event_id: str, error: str) -> None:
        now_ts = int(time.time())
        self.tx.state_conn.execute(
            "UPDATE deferred_judge SET attempts = attempts + 1, last_error = ?, updated_at = ? "
            "WHERE event_id = ?",
            ((error or "")[:300], now_ts, event_id),
        )

    def deferred_count(self) -> int:
        row = self.tx.state_conn.execute("SELECT COUNT(*) AS c FROM deferred_judge").fetchone()
        return int(row["c"]) if row is not None else 0

    def _quarantine_corrupt_line(
        self, wal_file: Path, line_str: str, raw_line: bytes, next_offset: int
    ) -> None:
        """P0-2: 파싱 불가한 WAL 줄을 별도 파일에 격리한다(원문 진단용, 최대 2000자)."""
        q_path = wal_file.parent / "stm_queue.corrupt.jsonl"
        try:
            with open(q_path, "a", encoding="utf-8") as qf:
                qf.write(
                    json.dumps({"offset": next_offset, "raw": line_str[:2000]}, ensure_ascii=False)
                    + "\n"
                )
                qf.flush()
                os.fsync(qf.fileno())
        except OSError:
            pass
        if not raw_line.endswith(b"\n"):
            # 개행 없이 잘린 꼬리 줄 뒤에 다음 append가 붙어 또 다른 손상 줄이 생기지 않게 개행을 보정한다.
            try:
                with open(wal_file, "ab") as wf:
                    wf.write(b"\n")
                    wf.flush()
                    os.fsync(wf.fileno())
            except OSError:
                pass

    def _enqueue_for_host_judge(self, record: dict[str, Any], event_id: str) -> None:
        now_ts = int(time.time())
        self.tx.state_conn.execute(
            "INSERT OR IGNORE INTO judge_queue(event_id, record_json, enqueued_at) VALUES (?, ?, ?)",
            (event_id or f"anon:{now_ts}", json.dumps(record, ensure_ascii=False), now_ts),
        )

    def judge_queue_count(self) -> int:
        row = self.tx.state_conn.execute("SELECT COUNT(*) AS c FROM judge_queue").fetchone()
        return int(row["c"]) if row is not None else 0

    def flush(self) -> dict[str, Any]:
        wal_file = self.tx.paths.wal_dir / "stm_queue.jsonl"
        report: dict[str, Any] = _new_report()
        if not wal_file.exists():
            report["deferred_remaining"] = self.deferred_count()
            return report

        file_size = wal_file.stat().st_size
        offset = self._get_offset()
        if offset > file_size:
            offset = 0

        touched_scopes: set[str] = set()
        last_event_id = ""
        with open(wal_file, "rb") as f:
            f.seek(offset)
            while True:
                raw_line = f.readline()
                if not raw_line:
                    break
                new_offset = f.tell()
                line_str = raw_line.decode("utf-8", errors="replace").strip()
                if not line_str:
                    offset = new_offset
                    continue

                try:
                    record = json.loads(line_str)
                    if not isinstance(record, dict):
                        raise ValueError("WAL line is not a JSON object")
                except Exception:
                    # P0-2: 손상/잘린 한 줄이 flush 전체와 데몬 유지보수 루프를 멈추지 않도록 격리하고 offset을 전진한다.
                    self._quarantine_corrupt_line(wal_file, line_str, raw_line, new_offset)
                    report["corrupt_lines"] += 1
                    offset = new_offset
                    self._save_offset(last_event_id, offset)
                    continue
                event_id = str(record.get("event_id", ""))
                last_event_id = event_id or last_event_id
                text = str(record.get("text", "")).strip()

                report["processed_events"] += 1

                if is_trivial_utterance(text):
                    report["dropped"] += 1
                    offset = new_offset
                    self._save_offset(last_event_id, offset)
                    continue

                if self.host_deferred:
                    # v0.11: 원문을 judge_queue에 적재하고 에이전트가 list_judge_queue/submit_judgments로 판정한다.
                    self._enqueue_for_host_judge(record, event_id)
                    report["judge_enqueued"] = int(report.get("judge_enqueued", 0)) + 1
                    offset = new_offset
                    self._save_offset(last_event_id, offset)
                    continue

                try:
                    candidates = self.judge_fn(record)
                except Exception as exc:
                    # cycle 2: 실패/예산 초과 → 원문을 deferred_judge에 보존하고 DEFER 원장 기록
                    self._mark_deferred(event_id, record, f"JUDGE_ERROR: {type(exc).__name__}")
                    report["deferred"] += 1
                    report["deferred_queue_added"] += 1
                    offset = new_offset
                    self._save_offset(last_event_id, offset)
                    continue

                if (not candidates) or all(c.action == "DEFER" for c in candidates):
                    self._mark_deferred(event_id, record, "JUDGE_DEFERRED")
                    report["deferred"] += 1
                    report["deferred_queue_added"] += 1
                    offset = new_offset
                    self._save_offset(last_event_id, offset)
                    continue

                try:
                    self._apply_candidates(record, candidates, report, touched_scopes)
                except Exception as exc:
                    # 후보 적용 중 예외(손상 필드 등)도 줄 단위로 격리해 뒤 이벤트가 계속 처리되게 한다.
                    self._mark_deferred(event_id, record, f"APPLY_FAILED: {type(exc).__name__}")
                    report["deferred"] += 1
                    report["deferred_queue_added"] += 1
                offset = new_offset
                self._save_offset(last_event_id, offset)

        report["touched_scopes"] = sorted(touched_scopes)
        report["wal_rotated"] = self._maybe_rotate_wal(wal_file, offset, last_event_id)
        report["deferred_remaining"] = self.deferred_count()
        return report

    def retry_deferred(self, *, limit: int = 50) -> dict[str, Any]:
        """deferred_judge에 보류된 레코드를 현재 Judge로 재판정한다(성공 시 대기열/마커 제거)."""
        report: dict[str, Any] = _new_report()
        touched_scopes: set[str] = set()
        rows = self.tx.state_conn.execute(
            "SELECT event_id, record_json FROM deferred_judge ORDER BY deferred_at ASC, event_id ASC LIMIT ?",
            (max(1, int(limit)),),
        ).fetchall()
        for row in rows:
            event_id = str(row["event_id"])
            try:
                record = json.loads(str(row["record_json"]))
                if not isinstance(record, dict):
                    raise ValueError("not an object")
            except Exception:
                self._bump_deferred(event_id, "DEFERRED_RECORD_CORRUPT")
                report["deferred"] += 1
                continue
            report["processed_events"] += 1
            if self.host_deferred:
                self._enqueue_for_host_judge(record, event_id)
                self.tx.state_conn.execute("DELETE FROM deferred_judge WHERE event_id = ?", (event_id,))
                report["judge_enqueued"] = int(report.get("judge_enqueued", 0)) + 1
                continue
            try:
                candidates = self.judge_fn(record)
            except Exception as exc:
                self._bump_deferred(event_id, f"JUDGE_ERROR: {type(exc).__name__}")
                report["deferred"] += 1
                continue
            if (not candidates) or all(c.action == "DEFER" for c in candidates):
                self._bump_deferred(event_id, "JUDGE_DEFERRED")
                report["deferred"] += 1
                continue
            try:
                self._apply_candidates(record, candidates, report, touched_scopes)
            except Exception as exc:
                self._bump_deferred(event_id, f"APPLY_FAILED: {type(exc).__name__}")
                report["deferred"] += 1
                continue
            self.tx.state_conn.execute("DELETE FROM deferred_judge WHERE event_id = ?", (event_id,))
            self.tx.state_conn.execute(
                "DELETE FROM wal_commits WHERE idempotency_key = ?", (f"{event_id}:defer",)
            )
        report["touched_scopes"] = sorted(touched_scopes)
        report["deferred_remaining"] = self.deferred_count()
        return report

    def _maybe_rotate_wal(self, wal_file: Path, offset: int, last_event_id: str) -> bool:
        """P1: 소비 완료된 WAL이 임계 크기를 넘으면 0으로 절단한다(미소비 잔여분이 있으면 보류)."""
        threshold = int(self.wal_rotate_bytes)
        if threshold <= 0:
            return False
        try:
            size = wal_file.stat().st_size
        except OSError:
            return False
        if size < threshold or offset < size:
            return False
        with open(wal_file, "wb") as f:
            f.flush()
            os.fsync(f.fileno())
        self._save_offset(last_event_id, 0)
        return True

    def _apply_candidates(
        self,
        record: dict[str, Any],
        candidates: list[JudgeCandidate],
        report: dict[str, Any],
        touched_scopes: set[str],
    ) -> None:
        event_id = str(record.get("event_id", ""))
        session_id = str(record.get("session_id", "")) or None
        scope = str(record.get("scope", "global/user"))
        role = str(record.get("role", "user"))
        tainted = bool(record.get("tainted", False))
        event_time = int(record.get("event_time", int(time.time())))
        valid_until = record.get("valid_until")
        record_edges = _normalize_edge_dicts(record.get("edges"))

        for cand in candidates:
            if cand.action == "DEFER":
                report["deferred"] += 1
                continue
            if cand.action == "NOOP":
                report["dropped"] += 1
                continue

            idem_key = f"{event_id}:{normalized_text_hash(cand.summary + scope)[:16]}"
            existing_id = check_exact_noop(self.tx.state_conn, scope, cand.summary)
            if existing_id is not None:
                now_ts = int(time.time())
                # P2 원자성 수정: wal_commits INSERT OR IGNORE를 먼저 수행하고 신규 삽입(rowcount==1)일 때만 confirm_count 증가
                self.tx.state_conn.execute("BEGIN IMMEDIATE")
                try:
                    cur = self.tx.state_conn.execute(
                        """
                        INSERT OR IGNORE INTO wal_commits(
                            idempotency_key, source_channel, session_id, event_id,
                            action, result_memory_id, committed_at
                        ) VALUES (?, 'wal', ?, ?, 'NOOP', ?, ?)
                        """,
                        (idem_key, session_id, event_id, existing_id, now_ts),
                    )
                    if cur.rowcount == 1 and role == "user":
                        self.tx.state_conn.execute(
                            "UPDATE memory_state SET confirm_count = confirm_count + 1, "
                            "last_confirmed_at = ? WHERE id = ?",
                            (now_ts, existing_id),
                        )
                    self.tx.state_conn.execute("COMMIT")
                except Exception:
                    self.tx.state_conn.execute("ROLLBACK")
                    raise
                report["noop_ids"].append(existing_id)
                # v0.6: exact-noop 경로에 edges가 오면 기존 메모리에 부착
                # v0.7 정책(C2): 오염 세션의 NOOP edges는 즉시 부착하지 않고 hard_hitl EDGE_ADD 승인 대기
                cand_edges = _normalize_edge_dicts(cand.edges) or record_edges
                if cand_edges:
                    if tainted:
                        rev_id = enqueue_pending_revision(
                            self.tx.state_conn,
                            tier="hard_hitl",
                            action="EDGE_ADD",
                            target_id=existing_id,
                            candidate_payload={
                                "edges": cand_edges,
                                "source": "noop_attach",
                                "source_event_id": event_id,
                            },
                            reason="NOOP edges from tainted session require human approval",
                        )
                        report["queued_revisions"].append(rev_id)
                    else:
                        attached = self.tx.add_edges(
                            source_id=existing_id, edges=_to_edge_inputs(cand_edges)
                        )
                        report["edges_attached"] = int(report.get("edges_attached", 0)) + attached
                continue

            if tainted:
                trust_level = "external_untrusted"
            elif role == "user":
                trust_level = "user_direct"
            else:
                trust_level = "agent_generated"

            tier = decide_tier(
                action=cand.action,
                trust_level=trust_level,  # type: ignore[arg-type]
                confidence=cand.confidence,
            )

            if tier == "auto" and cand.action == "ADD":
                cand_edges = _normalize_edge_dicts(cand.edges) or record_edges
                cand_kind = cand.kind if cand.kind in ("atom", "decision") else "atom"
                cand_decision = cand.decision if (cand_kind == "decision" and cand.decision) else None
                if cand_kind == "decision" and not cand_decision:
                    cand_kind = "atom"
                res = self.tx.commit_add(
                    MemoryDraft(
                        scope=scope,
                        summary=cand.summary,
                        body=cand.body,
                        kind=cand_kind,  # type: ignore[arg-type]
                        atom_type="semantic" if cand_kind == "atom" else None,
                        trust_level=trust_level,  # type: ignore[arg-type]
                        importance=cand.importance,
                        event_time=event_time,
                        valid_until=valid_until,
                        edges=_to_edge_inputs(cand_edges),
                        decision=cand_decision,
                    ),
                    idempotency_key=idem_key,
                    source_channel="wal",
                    session_id=session_id,
                    event_id=event_id,
                )
                report["committed_ids"].append(res.memory_id)
                touched_scopes.add(scope)
            elif tier in ("batch_digest", "hard_hitl"):
                cand_edges = _normalize_edge_dicts(cand.edges) or record_edges
                cand_kind = cand.kind if cand.kind in ("atom", "decision") else "atom"
                cand_decision = cand.decision if (cand_kind == "decision" and cand.decision) else {}
                if cand_kind == "decision" and not cand_decision:
                    cand_kind = "atom"
                rev_id = enqueue_pending_revision(
                    self.tx.state_conn,
                    tier=tier,
                    action=cand.action,
                    target_id=None,
                    candidate_payload={
                        "scope": scope,
                        "trust_level": trust_level,
                        "kind": cand_kind,
                        "decision": cand_decision,
                        "summary": cand.summary,
                        "body": cand.body,
                        "importance": cand.importance,
                        "event_time": event_time,
                        "valid_until": valid_until,
                        "source_event_id": event_id,
                        "edges": cand_edges,
                    },
                    reason=cand.reason,
                )
                report["queued_revisions"].append(rev_id)
                touched_scopes.add(scope)
            else:
                report["dropped"] += 1

    def submit_judgment(self, event_id: str, candidates_raw: Any) -> dict[str, Any]:
        """host 모드: 에이전트가 제출한 판정 후보를 검증해 원본 WAL 레코드에 적용한다."""
        row = self.tx.state_conn.execute(
            "SELECT record_json FROM judge_queue WHERE event_id = ?", (event_id,)
        ).fetchone()
        if row is None:
            return {"status": "not_found", "event_id": event_id}
        record = json.loads(str(row["record_json"]))
        candidates = coerce_candidates(candidates_raw, record)
        report = _new_report()
        report["processed_events"] = 1
        if (not candidates) or all(c.action == "DEFER" for c in candidates):
            # cycle 2: 에이전트가 DEFER로 제출한 레코드도 원문을 보존(deferred_judge)한다
            self._mark_deferred(event_id, record, "JUDGE_DEFERRED")
            report["deferred"] += 1
            report["deferred_queue_added"] += 1
            self.tx.state_conn.execute("DELETE FROM judge_queue WHERE event_id = ?", (event_id,))
            report["touched_scopes"] = []
            return {"status": "deferred", "event_id": event_id, "report": report}
        touched: set[str] = set()
        self._apply_candidates(record, candidates, report, touched)
        self.tx.state_conn.execute("DELETE FROM judge_queue WHERE event_id = ?", (event_id,))
        report["touched_scopes"] = sorted(touched)
        return {"status": "applied", "event_id": event_id, "report": report}
