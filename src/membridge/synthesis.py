from __future__ import annotations

"""Cycle 3 (stage 3): synthesis of recurring judgment criteria from decisions.

Pure logic shared by the daemon worker, approval path and eval harness:
- collect_synthesis_sources(): active, non-tainted, non-external decisions in one scope.
- heuristic_synthesize(): deterministic keyword/pattern synthesis (no external calls).
- normalize_synthesis_candidate(): bounded, Pre-WAL-masked validation of synth output.
- existing_synthesis_source_sets(): dedupe ("UP_TO_DATE") checks against active syntheses.

LLM-backed synthesis lives in membridge.daemon.llm_judge.LLMSynthesizer (shares the
Judge provider/budget/retry policy and raises SynthesisDeferError on failure).
"""
import json
import re
from dataclasses import dataclass, field
from typing import Any

from membridge.security.pre_wal import sanitize_for_wal

MIN_SYNTHESIS_SOURCES = 2
MAX_SYNTHESIS_SOURCES = 12
MAX_CRITERIA = 6

_WORD_RE = re.compile(r"[0-9A-Za-z_]+|[가-힣]+")
_KO_PARTICLES = (
    "에서는", "으로는", "에서", "으로", "까지", "부터", "처럼", "보다", "하고",
    "은", "는", "이", "가", "을", "를", "의", "에", "로", "와", "과", "도", "만",
)
_STOPWORDS = {
    "그리고", "그러나", "하지만", "또는", "그래서", "때문", "위해", "통해", "대한",
    "한다", "했다", "이다", "있다", "없다", "같다", "이런", "그런", "저런", "우리",
    "이것", "그것", "저것", "경우", "것을", "것은", "것이", "하는", "되는", "하면",
    "결정", "선택", "검토", "결과", "이유", "대안", "상황", "문제", "사용", "처리",
    "기준", "패턴", "정책", "방식", "내용", "때문에", "위해서", "통해서",
    "가기", "거야", "다시", "하자", "하기", "해서", "하고", "하지", "된다", "되면",
    "같아", "있어", "없어", "해줘", "했어", "정해", "정했", "말고", "쓰기", "위해",
    "통해", "합니다", "입니다", "한다면", "라면", "면서", "려고",
    # 휴리스틱 합성 잡음 방지: 범용 업무어·서술 어미/반복 구호
    "업무", "재검토", "재검토한다", "재검토하기로", "재검토해", "정했다", "결정했어",
    "결정했다", "하기로", "다는", "사항", "경우에는", "때문에", "위해서", "통해서",
    "the", "and", "for", "with", "that", "this", "from", "into", "than", "then",
    "use", "used", "using", "are", "was", "were", "will", "not", "but", "have",
    "has", "had", "its", "our", "their", "about", "because", "when", "where",
}


@dataclass
class SynthesisCandidate:
    summary: str
    body: str
    criteria: list[str] = field(default_factory=list)
    importance: float = 0.65
    confidence: float = 0.7

    def to_dict(self) -> dict[str, Any]:
        return {
            "summary": self.summary,
            "body": self.body,
            "criteria": list(self.criteria),
            "importance": self.importance,
            "confidence": self.confidence,
        }


def _clamp01(value: Any, default: float) -> float:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return default
    return max(0.0, min(1.0, v))


def normalize_synthesis_candidate(raw: dict[str, Any]) -> SynthesisCandidate:
    """LLM/승인 payload의 합성 후보를 검증·정제한다(마스킹·길이 제한)."""
    if not isinstance(raw, dict):
        raise ValueError("synthesis candidate must be an object")
    summary_raw = str(raw.get("summary") or "").strip()
    if not summary_raw:
        raise ValueError("synthesis summary is required")
    summary, _ = sanitize_for_wal(summary_raw[:160])
    body_raw = str(raw.get("body") or summary).strip()
    body, _ = sanitize_for_wal(body_raw[:4000])
    criteria: list[str] = []
    raw_criteria = raw.get("criteria") or []
    if isinstance(raw_criteria, list):
        for item in raw_criteria:
            c, _ = sanitize_for_wal(str(item or "").strip()[:60])
            if c and c not in criteria:
                criteria.append(c)
            if len(criteria) >= MAX_CRITERIA:
                break
    return SynthesisCandidate(
        summary=summary or "synthesis",
        body=body or summary,
        criteria=criteria,
        importance=_clamp01(raw.get("importance", 0.65), 0.65),
        confidence=_clamp01(raw.get("confidence", 0.7), 0.7),
    )


def collect_synthesis_sources(
    state_conn: Any,
    scope: str,
    *,
    limit: int = MAX_SYNTHESIS_SOURCES,
    min_sources: int = MIN_SYNTHESIS_SOURCES,
) -> list[dict[str, Any]]:
    """합성 소스: 해당 스코프의 활성 결정 중 비오염·비외부(external_untrusted 제외)."""
    lim = max(int(min_sources), min(int(limit), 100))
    rows = state_conn.execute(
        """
        SELECT id, summary, decision_json, content_hash, importance, updated_at
        FROM memory_state
        WHERE kind = 'decision'
          AND scope = ?
          AND status = 'active'
          AND integrity_status = 'ok'
          AND trust_level != 'external_untrusted'
          AND (taint_flags_json IS NULL OR taint_flags_json IN ('[]', ''))
        ORDER BY importance DESC, updated_at DESC, id ASC
        LIMIT ?
        """,
        (scope, lim),
    ).fetchall()
    sources: list[dict[str, Any]] = []
    for r in rows:
        try:
            decision = json.loads(str(r["decision_json"] or "{}"))
        except (TypeError, ValueError):
            decision = {}
        if not isinstance(decision, dict):
            decision = {}
        sources.append(
            {
                "id": str(r["id"]),
                "summary": str(r["summary"]),
                "decision": decision,
                "content_hash": str(r["content_hash"]),
                "importance": float(r["importance"]),
                "updated_at": int(r["updated_at"]),
            }
        )
    return sources


def existing_synthesis_source_sets(state_conn: Any, scope: str) -> dict[str, set[str]]:
    """활성 synthesis별 소스 id 집합 (synthesis_id -> set(source_id))."""
    rows = state_conn.execute(
        """
        SELECT m.id AS synthesis_id, ss.source_id AS source_id
        FROM memory_state m
        LEFT JOIN synthesis_sources ss ON ss.synthesis_id = m.id
        WHERE m.kind = 'synthesis' AND m.scope = ? AND m.status = 'active'
        """,
        (scope,),
    ).fetchall()
    out: dict[str, set[str]] = {}
    for r in rows:
        sid = str(r["synthesis_id"])
        out.setdefault(sid, set())
        if r["source_id"] is not None:
            out[sid].add(str(r["source_id"]))
    return out


def decision_text(source: dict[str, Any]) -> str:
    decision = source.get("decision") or {}
    parts: list[str] = [str(source.get("summary", ""))]
    for key in ("context", "chosen", "rationale"):
        val = str(decision.get(key) or "").strip()
        if val:
            parts.append(val)
    for alt in decision.get("alternatives") or []:
        if isinstance(alt, dict):
            parts.append(str(alt.get("option") or ""))
            parts.append(str(alt.get("why_not") or ""))
    for item in decision.get("revisit_if") or []:
        parts.append(str(item))
    return " ".join(p for p in parts if p)


def extract_terms(text: str) -> list[str]:
    """한국어 조사 제거 + 영문/숫자 원형 토큰 목록(표시용 기준어 추출)."""
    terms: list[str] = []
    for match in _WORD_RE.finditer(text.lower()):
        word = match.group(0)
        if "가" <= word[0] <= "힣":
            for suffix in _KO_PARTICLES:
                if len(word) > len(suffix) + 1 and word.endswith(suffix):
                    word = word[: -len(suffix)]
                    break
            if len(word) < 2:
                continue
        else:
            if len(word) < 3 or word.isdigit():
                continue
        if word in _STOPWORDS:
            continue
        terms.append(word)
    return terms


def heuristic_synthesize(
    scope: str, sources: list[dict[str, Any]]
) -> SynthesisCandidate | None:
    """결정 텍스트에서 2건 이상 결정에 반복 등장하는 '판단 기준어'를 합성한다."""
    if len(sources) < MIN_SYNTHESIS_SOURCES:
        return None
    doc_freq: dict[str, int] = {}
    term_freq: dict[str, int] = {}
    for source in sources:
        terms = extract_terms(decision_text(source))
        seen = set(terms)
        for t in seen:
            doc_freq[t] = doc_freq.get(t, 0) + 1
        for t in terms:
            term_freq[t] = term_freq.get(t, 0) + 1
    recurring = [
        (t, df, term_freq.get(t, 0))
        for t, df in doc_freq.items()
        if df >= 2
    ]
    if len(recurring) < 2:
        return None
    recurring.sort(key=lambda item: (-item[1], -item[2], item[0]))
    criteria = [t for t, _, _ in recurring[:5]]

    lines = [
        f"반복 판단 기준 후보: {', '.join(criteria)}",
        "",
        f"근거 결정 ({len(sources)}건):",
    ]
    for source in sources:
        decision = source.get("decision") or {}
        chosen = str(decision.get("chosen") or "").strip()
        suffix = f" → 선택: {chosen}" if chosen else ""
        lines.append(f"- [{source['id']}] {source['summary']}{suffix}")
    summary = f"판단 기준 패턴: {', '.join(criteria)}"[:160]
    return SynthesisCandidate(
        summary=summary,
        body="\n".join(lines),
        criteria=criteria,
        importance=0.65,
        confidence=0.6,
    )
