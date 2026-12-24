from __future__ import annotations

"""LLM Judge adapter (OpenAI-compatible chat/completions, stdlib only).

- Activated when ``judge.mode == "openai_compatible"`` (or mode alias ``ollama|openai|gemini``)
  and ``model_id`` is set. ``judge.provider`` selects endpoint/auth defaults:
  openai_compatible (as configured) | ollama | openai | gemini (all via OpenAI-compatible HTTP).
- Daily token budget (``judge.daily_token_limit``) is accumulated in ``daemon_meta`` keyed by date.
- Failure policy (cycle 2, user gate A): budget exhausted, network/HTTP failure after
  ``judge.max_retries`` (exponential backoff), or unparseable/invalid judge output raise
  ``JudgeDeferError``. WALConsolidator catches it and stores the raw WAL record in
  ``deferred_judge`` so it can be re-judged later (``membridge flush-wal --retry-deferred``)
  instead of committing a low-quality heuristic summary.
- Related active memories in the same scope (top-5, masked) are attached as context so the
  judge can decide ADD vs NOOP and shape decision memories.
- Input text and related summaries are re-masked before leaving the machine.
"""
import json
import os
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Optional

from membridge.config import JudgeConfig
from membridge.daemon.consolidator import (
    JudgeCandidate,
    JudgeFn,
    coerce_candidates,
    default_heuristic_judge,
)
from membridge.security.pre_wal import sanitize_for_wal
from membridge.synthesis import normalize_synthesis_candidate

JUDGE_SYSTEM_PROMPT = (
    "You are a memory consolidation judge. Given one WAL record, decide what durable memory "
    "to store. Reply with strict JSON only, using this shape: "
    '{"candidates":[{"action":"ADD|NOOP|DEFER","summary":"...","body":"...",'
    '"confidence":0.0-1.0,"importance":0.0-1.0,"reason":"...","kind":"atom|decision",'
    '"decision":{"context":"...","chosen":"...",'
    '"alternatives":[{"option":"...","why_not":"..."}],'
    '"rationale":"...","revisit_if":["..."]}}]}. '
    "Use kind='decision' with a decision object when the record captures a decision (a chosen option with context, rejected alternatives, rationale/trade-offs, and/or revisit conditions); "
    "plain preferences, habits, or facts without an explicit choice/trade-off are kind='atom' (never turn a simple preference into a decision). "
    "Use ADD for durable facts/preferences/decisions (summary <= 160 chars, body is full text, preserve the user's language). "
    "If the record changes or conflicts with a related memory, still use ADD — the system handles revision; "
    "use DEFER only when the input text itself is too ambiguous or low-information to extract, never merely because related memories differ. "
    "Write summary, body, reason, and every decision/alternative field in the SAME language as the input text "
    "(Korean input must produce Korean output; never switch to Chinese or English). "
    "NOOP for small talk or exact duplicates. Never invent facts or include secrets."
)

PROVIDER_DEFAULT_BASE_URL = {
    "openai_compatible": "http://127.0.0.1:11434/v1",
    "ollama": "http://127.0.0.1:11434/v1",
    "openai": "https://api.openai.com/v1",
    "gemini": "https://generativelanguage.googleapis.com/v1beta/openai",
}
PROVIDER_DEFAULT_KEY_ENV = {
    "openai_compatible": "OPENAI_API_KEY",
    "openai": "OPENAI_API_KEY",
    "gemini": "GEMINI_API_KEY",
    "ollama": "",
}
DEFAULT_OPENAI_COMPATIBLE_BASE = "http://127.0.0.1:11434/v1"


class JudgeDeferError(RuntimeError):
    """Raised when the LLM judge cannot judge a record; the record must be deferred (kept)."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class LLMJudge:
    def __init__(
        self,
        config: JudgeConfig,
        state_conn: Any,
        *,
        index_conn: Any = None,
        heuristic: Callable[[dict[str, Any]], list[JudgeCandidate]] = default_heuristic_judge,
        provider: Optional[str] = None,
        sleep: Callable[[float], None] = time.sleep,
        backoff_base_seconds: float = 0.25,
    ) -> None:
        self.config = config
        self.state_conn = state_conn
        self.index_conn = index_conn
        self.heuristic = heuristic
        self._provider_override = provider
        self._sleep = sleep
        self.backoff_base_seconds = float(backoff_base_seconds)

    # ── configuration resolution ──
    def provider(self) -> str:
        if self._provider_override:
            p = str(self._provider_override).strip().lower()
        else:
            p = str(getattr(self.config, "provider", "") or "").strip().lower()
            if not p:
                mode = str(self.config.mode).strip().lower()
                p = mode if mode in ("ollama", "openai", "gemini") else "openai_compatible"
        return p if p in PROVIDER_DEFAULT_BASE_URL else "openai_compatible"

    def _base_url(self) -> str:
        p = self.provider()
        base = str(self.config.base_url or "").strip().rstrip("/")
        if not base:
            base = PROVIDER_DEFAULT_BASE_URL[p]
        elif p != "openai_compatible" and base == DEFAULT_OPENAI_COMPATIBLE_BASE:
            # 기본값(로컬 ollama 호환 URL)만 남아 있으면 provider 기본 엔드포인트를 쓴다
            base = PROVIDER_DEFAULT_BASE_URL[p]
        # Ollama OpenAI-compatible endpoint lives under /v1/chat/completions. Accept the
        # documented base URL without /v1 (e.g. http://127.0.0.1:11434) as well.
        if p == "ollama" and not base.endswith(("/chat/completions", "/v1")):
            base = base + "/v1"
        return base

    def _endpoint(self) -> str:
        url = self._base_url()
        if not url.endswith("/chat/completions"):
            url = url + "/chat/completions"
        return url

    def _api_key_env(self) -> str:
        env = str(self.config.api_key_env or "").strip()
        if env:
            return env
        return PROVIDER_DEFAULT_KEY_ENV.get(self.provider(), "")

    # ── token budget ──
    def _today_key(self) -> str:
        return "judge_tokens:" + time.strftime("%Y-%m-%d")

    def _get_used(self) -> int:
        row = self.state_conn.execute(
            "SELECT value FROM daemon_meta WHERE key = ?", (self._today_key(),)
        ).fetchone()
        try:
            return int(row["value"]) if row is not None else 0
        except (TypeError, ValueError):
            return 0

    def _add_used(self, tokens: int) -> None:
        if tokens <= 0:
            return
        self.state_conn.execute(
            "INSERT INTO daemon_meta(key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = CAST(CAST(value AS INTEGER) + ? AS TEXT)",
            (self._today_key(), str(tokens), tokens),
        )

    def budget_remaining(self) -> int:
        return max(0, int(self.config.daily_token_limit) - self._get_used())

    # ── prompt assembly ──
    def _related_memories(self, record: dict[str, Any], text: str) -> list[dict[str, Any]]:
        if self.index_conn is None or not text.strip():
            return []
        try:
            from membridge.retrieval.search import recall_index

            scope = str(record.get("scope", "global/user"))
            hits = recall_index(
                self.state_conn,
                self.index_conn,
                query=text[:200],
                allowed_scopes={scope, "global/user"},
                limit=5,
                # Judge 컨텍스트는 신뢰된 기억만 사용한다(외부/오염 기억의 요약이 프롬프트로 유입되지 않도록).
                include_untrusted=False,
            )
        except Exception:
            return []
        related: list[dict[str, Any]] = []
        for h in hits:
            summary, _ = sanitize_for_wal(str(h.get("summary", ""))[:160])
            item: dict[str, Any] = {
                "id": str(h.get("id", "")),
                "kind": str(h.get("kind", "atom")),
                "summary": summary,
            }
            decision = h.get("decision")
            if isinstance(decision, dict) and decision.get("chosen"):
                chosen, _ = sanitize_for_wal(str(decision.get("chosen"))[:200])
                item["chosen"] = chosen
            related.append(item)
        return related

    def _build_user_content(self, record: dict[str, Any]) -> str:
        text = str(record.get("text", "")).strip()
        clean_text, _ = sanitize_for_wal(text)
        payload = {
            "scope": record.get("scope", "global/user"),
            "role": record.get("role", "user"),
            "tainted": bool(record.get("tainted", False)),
            "event_time": record.get("event_time"),
            "text": clean_text,
            "related": self._related_memories(record, text),
        }
        return json.dumps(payload, ensure_ascii=False)

    # ── HTTP ──
    def _call_api(self, user_content: str) -> tuple[str, int]:
        body = {
            "model": self.config.model_id,
            "messages": [
                {"role": "system", "content": JUDGE_SYSTEM_PROMPT},
                {"role": "user", "content": user_content},
            ],
            "temperature": 0,
        }
        headers = {"Content-Type": "application/json"}
        key_env = self._api_key_env()
        if key_env:
            api_key = os.environ.get(key_env, "")
            if api_key:
                headers["Authorization"] = f"Bearer {api_key}"
        req = urllib.request.Request(
            self._endpoint(),
            data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=max(1, int(self.config.timeout_seconds))) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        content = str(data["choices"][0]["message"]["content"])
        usage = data.get("usage") or {}
        try:
            tokens = int(usage.get("total_tokens") or 0)
        except (TypeError, ValueError):
            tokens = 0
        if tokens <= 0:
            tokens = max(1, (len(JUDGE_SYSTEM_PROMPT) + len(user_content) + len(content)) // 4)
        return content, tokens

    @staticmethod
    def _parse_content(content: str) -> Any:
        text = content.strip()
        if text.startswith("```"):
            lines = text.splitlines()
            if lines and lines[0].startswith("```"):
                lines = lines[1:]
            if lines and lines[-1].strip().startswith("```"):
                lines = lines[:-1]
            text = "\n".join(lines).strip()
        return json.loads(text)

    def __call__(self, record: dict[str, Any]) -> list[JudgeCandidate]:
        text = str(record.get("text", "")).strip()
        if not text:
            return []
        if not self.config.model_id:
            # model_id 미설정은 judge 비활성으로 간주해 기존 휴리스틱 판정을 유지한다
            return self.heuristic(record)
        limit = int(self.config.daily_token_limit)
        if limit <= 0 or self._get_used() >= limit:
            raise JudgeDeferError("JUDGE_BUDGET_EXCEEDED")

        user_content = self._build_user_content(record)
        attempts = max(0, int(self.config.max_retries)) + 1
        last_error = "JUDGE_CALL_FAILED"
        for attempt in range(attempts):
            try:
                content, tokens = self._call_api(user_content)
            except Exception as exc:
                last_error = f"JUDGE_CALL_FAILED: {type(exc).__name__}"
            else:
                self._add_used(tokens)
                try:
                    parsed = self._parse_content(content)
                    return coerce_candidates(parsed, record)
                except Exception as exc:
                    last_error = f"JUDGE_PARSE_FAILED: {type(exc).__name__}"
            if attempt < attempts - 1:
                self._sleep(min(5.0, self.backoff_base_seconds * (2**attempt)))
        raise JudgeDeferError(last_error)


def create_llm_judge(
    config: JudgeConfig,
    state_conn: Any,
    *,
    index_conn: Any = None,
) -> Optional[JudgeFn]:
    """설정이 외부 LLM Judge를 켰고 model_id가 있으면 LLMJudge 콜러블을 반환한다."""
    mode = str(config.mode).strip().lower()
    provider = str(getattr(config, "provider", "") or "openai_compatible").strip().lower() or "openai_compatible"
    if mode in ("ollama", "openai", "gemini"):
        provider = mode
        mode = "openai_compatible"
    if mode != "openai_compatible" or not str(config.model_id).strip():
        return None
    return LLMJudge(config, state_conn, index_conn=index_conn, provider=provider)


SYNTHESIS_SYSTEM_PROMPT = (
    "You synthesize a user's recurring decision criteria (judgment principles) from a list of "
    "past decisions in one scope. Reply with strict JSON only, using this shape: "
    '{"summary":"<=160 chars","body":"...","criteria":["..."]}. '
    "Every criterion must be grounded in the given decisions; cite decision ids in body lines "
    "(e.g., '- [dec_...] ...'), keep the user's language, and never invent facts or secrets. "
    "Write summary, body and criteria in the SAME language as the source decisions (Korean "
    "sources must produce Korean output; never translate to Chinese or English). "
    "The summary should describe the recurring pattern, not a single decision."
)


class SynthesisDeferError(RuntimeError):
    """Raised when LLM synthesis fails; callers must not fall back to heuristic output."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class LLMSynthesizer:
    """Cycle 3: LLM-backed synthesis reusing the Judge provider/budget/retry contract."""

    def __init__(
        self,
        config: JudgeConfig,
        state_conn: Any,
        *,
        provider: Optional[str] = None,
        sleep: Callable[[float], None] = time.sleep,
        backoff_base_seconds: float = 0.25,
    ) -> None:
        self.config = config
        self.state_conn = state_conn
        self._helper = LLMJudge(
            config,
            state_conn,
            provider=provider,
            sleep=sleep,
            backoff_base_seconds=backoff_base_seconds,
        )
        self._sleep = sleep
        self.backoff_base_seconds = float(backoff_base_seconds)

    def provider(self) -> str:
        return self._helper.provider()

    def _call(self, user_content: str) -> tuple[str, int]:
        body = {
            "model": self.config.model_id,
            "messages": [
                {"role": "system", "content": SYNTHESIS_SYSTEM_PROMPT},
                {"role": "user", "content": user_content},
            ],
            "temperature": 0,
        }
        headers = {"Content-Type": "application/json"}
        key_env = self._helper._api_key_env()
        if key_env:
            api_key = os.environ.get(key_env, "")
            if api_key:
                headers["Authorization"] = f"Bearer {api_key}"
        req = urllib.request.Request(
            self._helper._endpoint(),
            data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=max(1, int(self.config.timeout_seconds))) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        content = str(data["choices"][0]["message"]["content"])
        usage = data.get("usage") or {}
        try:
            tokens = int(usage.get("total_tokens") or 0)
        except (TypeError, ValueError):
            tokens = 0
        if tokens <= 0:
            tokens = max(1, (len(SYNTHESIS_SYSTEM_PROMPT) + len(user_content) + len(content)) // 4)
        return content, tokens

    def __call__(self, scope: str, sources: list[dict[str, Any]]) -> Any:
        if not str(self.config.model_id).strip():
            raise SynthesisDeferError("SYNTHESIS_MODEL_MISSING")
        limit = int(self.config.daily_token_limit)
        if limit <= 0 or self._helper._get_used() >= limit:
            raise SynthesisDeferError("JUDGE_BUDGET_EXCEEDED")
        decisions: list[dict[str, Any]] = []
        for s in sources:
            summary, _ = sanitize_for_wal(str(s.get("summary", ""))[:300])
            decisions.append(
                {
                    "id": str(s.get("id", "")),
                    "summary": summary,
                    "decision": s.get("decision") or {},
                    "importance": float(s.get("importance", 0.5)),
                }
            )
        # 입력 요약/결정 필드는 저장 시점에 이미 Pre-WAL 마스킹된 값이므로 여기서 전체 JSON을 다시
        # 마스킹하지 않는다(ULID 등 고엔트로피 ID가 REDACTED로 바뀌어 소스 인용이 깨지는 문제 방지).
        user_content = json.dumps({"scope": scope, "decisions": decisions}, ensure_ascii=False)
        attempts = max(0, int(self.config.max_retries)) + 1
        last_error = "SYNTHESIS_CALL_FAILED"
        for attempt in range(attempts):
            try:
                content, tokens = self._call(user_content)
            except Exception as exc:
                last_error = f"SYNTHESIS_CALL_FAILED: {type(exc).__name__}"
            else:
                self._helper._add_used(tokens)
                try:
                    return normalize_synthesis_candidate(LLMJudge._parse_content(content))
                except Exception as exc:
                    last_error = f"SYNTHESIS_PARSE_FAILED: {type(exc).__name__}"
            if attempt < attempts - 1:
                self._sleep(min(5.0, self.backoff_base_seconds * (2**attempt)))
        raise SynthesisDeferError(last_error)


def create_llm_synthesizer(
    config: JudgeConfig,
    state_conn: Any,
) -> Optional[LLMSynthesizer]:
    """Judge가 외부 LLM 모드(openai_compatible/별칭)이고 model_id가 있으면 LLMSynthesizer를 반환."""
    mode = str(config.mode).strip().lower()
    provider = str(getattr(config, "provider", "") or "openai_compatible").strip().lower() or "openai_compatible"
    if mode in ("ollama", "openai", "gemini"):
        provider = mode
        mode = "openai_compatible"
    if mode != "openai_compatible" or not str(config.model_id).strip():
        return None
    return LLMSynthesizer(config, state_conn, provider=provider)
