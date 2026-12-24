"""First-class decision memory (kind='decision').

A decision memory carries a bounded, sanitized structured payload (``decision_json`` in
state.db, ``decision`` in vault frontmatter):

    {
      "schema_version": 1,
      "context": "상황/문제",
      "chosen": "선택",
      "alternatives": [{"option": "...", "why_not": "..."}],
      "rationale": "근거/트레이드오프",
      "revisit_if": ["재검토 조건", ...]
    }

Everything is sanitized (Pre-WAL masking) and length-bounded before storage. The same
payload is rendered to text for FTS indexing so "왜 이 결정을 했지 / 무엇을 버렸지" queries
match the structured fields, not just the prose body.
"""
from __future__ import annotations

from typing import Any

from membridge.security.pre_wal import sanitize_for_wal

DECISION_SCHEMA_VERSION = 1

MAX_CONTEXT_CHARS = 1000
MAX_CHOSEN_CHARS = 400
MAX_OPTION_CHARS = 400
MAX_WHY_NOT_CHARS = 400
MAX_RATIONALE_CHARS = 2000
MAX_REVISIT_CHARS = 300
MAX_ALTERNATIVES = 10
MAX_REVISIT_ITEMS = 10


def _clean(value: Any, max_chars: int) -> str:
    if value is None:
        return ""
    text = str(value).strip()[:max_chars]
    clean, _ = sanitize_for_wal(text)
    return clean.strip()


def merge_decision_update(old: Any, update: Any) -> dict[str, Any]:
    """기존 decision 메타에 부분 갱신을 병합한다. options/revisit_when 별칭도 정규 필드로 매핑한다."""
    if not isinstance(update, dict):
        raise ValueError("decision update must be an object")
    upd = dict(update)
    if "options" in upd:
        if "alternatives" not in upd:
            upd["alternatives"] = upd["options"]
        upd.pop("options", None)
    if "revisit_when" in upd:
        if "revisit_if" not in upd:
            upd["revisit_if"] = upd["revisit_when"]
        upd.pop("revisit_when", None)
    merged = dict(old or {})
    merged.update({k: v for k, v in upd.items() if v is not None})
    return normalize_decision(merged)


def normalize_decision(raw: Any) -> dict[str, Any]:
    """Validate, sanitize and normalize a decision payload. Raises ValueError if invalid."""
    if not isinstance(raw, dict):
        raise ValueError("decision must be a JSON object")
    if "options" in raw and "alternatives" not in raw:
        raw = {**raw, "alternatives": raw["options"]}
    if "revisit_when" in raw and "revisit_if" not in raw:
        raw = {**raw, "revisit_if": raw["revisit_when"]}
    chosen = _clean(raw.get("chosen"), MAX_CHOSEN_CHARS)
    if not chosen:
        raise ValueError("decision.chosen is required")
    context = _clean(raw.get("context", ""), MAX_CONTEXT_CHARS)
    rationale = _clean(raw.get("rationale", ""), MAX_RATIONALE_CHARS)

    alts_raw = raw.get("alternatives") or []
    if isinstance(alts_raw, str):
        alts_raw = [alts_raw]
    if not isinstance(alts_raw, list):
        raise ValueError("decision.alternatives must be a list")
    alternatives: list[dict[str, str]] = []
    for item in alts_raw[:MAX_ALTERNATIVES]:
        if isinstance(item, str):
            option, why_not = _clean(item, MAX_OPTION_CHARS), ""
        elif isinstance(item, dict):
            option = _clean(item.get("option") or item.get("choice") or "", MAX_OPTION_CHARS)
            why_not = _clean(
                item.get("why_not") or item.get("reason") or "", MAX_WHY_NOT_CHARS
            )
        else:
            continue
        if option:
            alternatives.append({"option": option, "why_not": why_not})

    revisit_raw = raw.get("revisit_if") or []
    if isinstance(revisit_raw, str):
        revisit_raw = [revisit_raw]
    if not isinstance(revisit_raw, list):
        raise ValueError("decision.revisit_if must be a list")
    revisit_if = [
        c for c in (_clean(v, MAX_REVISIT_CHARS) for v in revisit_raw[:MAX_REVISIT_ITEMS]) if c
    ]

    return {
        "schema_version": DECISION_SCHEMA_VERSION,
        "context": context,
        "chosen": chosen,
        "alternatives": alternatives,
        "rationale": rationale,
        "revisit_if": revisit_if,
    }


def decision_to_text(decision: Any) -> str:
    """Render decision fields to searchable/indexable text (Korean labels + values)."""
    if not isinstance(decision, dict) or not decision.get("chosen"):
        return ""
    lines: list[str] = []
    if decision.get("context"):
        lines.append(f"상황: {decision['context']}")
    lines.append(f"선택: {decision['chosen']}")
    for alt in decision.get("alternatives") or []:
        if not isinstance(alt, dict):
            continue
        opt = str(alt.get("option") or "").strip()
        why = str(alt.get("why_not") or "").strip()
        if opt:
            lines.append(f"버린 대안: {opt}" + (f" — {why}" if why else ""))
    if decision.get("rationale"):
        lines.append(f"근거: {decision['rationale']}")
    revisit = [str(x).strip() for x in (decision.get("revisit_if") or []) if str(x).strip()]
    if revisit:
        lines.append("재검토 조건: " + "; ".join(revisit))
    return "\n".join(lines)


def compose_index_body(body: str, decision: Any) -> str:
    """Body text stored in the search index: prose body + structured decision fields."""
    dt = decision_to_text(decision)
    if not dt:
        return body
    return f"{body}\n\n{dt}".strip() if body else dt


def parse_decision_json(raw: Any) -> dict[str, Any]:
    """Best-effort parse of a stored decision_json value. Returns {} if absent/invalid."""
    import json

    if isinstance(raw, dict):
        return raw if raw.get("chosen") else {}
    if not raw:
        return {}
    try:
        data = json.loads(str(raw))
    except Exception:
        return {}
    if isinstance(data, dict) and data.get("chosen"):
        return data
    return {}
