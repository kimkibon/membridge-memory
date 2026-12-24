from __future__ import annotations

"""v0.11 LLM Judge 어댑터 (OpenAI-compatible chat/completions, 표준 라이브러리만 사용).

- judge.mode == "openai_compatible"일 때만 사용된다.
- 하루 토큰 예산(judge.daily_token_limit)을 state.db daemon_meta에 날짜별로 누적한다.
- 타임아웃·재시도·파싱 실패·예산 초과 시에는 휴리스틱 판정으로 폴백한다(fail-open).
- 외부 전송 전 텍스트를 다시 한 번 Pre-WAL 마스킹한다.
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

JUDGE_SYSTEM_PROMPT = (
    "You are a memory consolidation judge. Given one WAL record, decide what durable memory "
    "to store. Reply with strict JSON only, using this shape: "
    '{"candidates":[{"action":"ADD|NOOP|DEFER","summary":"...","body":"...",'
    '"confidence":0.0-1.0,"importance":0.0-1.0,"reason":"...","kind":"atom|decision",'
    '"decision":{"context":"...","chosen":"...",'
    '"alternatives":[{"option":"...","why_not":"..."}],'
    '"rationale":"...","revisit_if":["..."]}}]}. '
    "Use kind='decision' with a decision object when the record captures a decision (situation, "
    "chosen option, rejected alternatives, rationale/trade-offs, revisit conditions); else "
    "kind='atom'. Use ADD for durable facts/preferences/decisions (summary <= 160 chars, body "
    "is full text, preserve the user's language), NOOP for small talk or duplicates, DEFER if "
    "unsure. Never invent facts or include secrets."
)


class LLMJudge:
    def __init__(
        self,
        config: JudgeConfig,
        state_conn: Any,
        *,
        heuristic: Callable[[dict[str, Any]], list[JudgeCandidate]] = default_heuristic_judge,
    ) -> None:
        self.config = config
        self.state_conn = state_conn
        self.heuristic = heuristic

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

    def _endpoint(self) -> str:
        url = self.config.base_url.rstrip("/")
        if not url.endswith("/chat/completions"):
            url = url + "/chat/completions"
        return url

    def _build_user_content(self, record: dict[str, Any]) -> str:
        text = str(record.get("text", "")).strip()
        clean_text, _ = sanitize_for_wal(text)
        payload = {
            "scope": record.get("scope", "global/user"),
            "role": record.get("role", "user"),
            "tainted": bool(record.get("tainted", False)),
            "event_time": record.get("event_time"),
            "text": clean_text,
        }
        return json.dumps(payload, ensure_ascii=False)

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
        if self.config.api_key_env:
            api_key = os.environ.get(self.config.api_key_env, "")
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

    def _fallback(self, record: dict[str, Any]) -> list[JudgeCandidate]:
        fallback = self.heuristic(record)
        for cand in fallback:
            cand.reason = ((cand.reason or "") + " (llm fallback)").strip()[:300]
        return fallback

    def __call__(self, record: dict[str, Any]) -> list[JudgeCandidate]:
        text = str(record.get("text", "")).strip()
        if not text:
            return []
        if not self.config.model_id:
            return self.heuristic(record)
        if int(self.config.daily_token_limit) <= 0 or self._get_used() >= int(self.config.daily_token_limit):
            return self._fallback(record)

        user_content = self._build_user_content(record)
        attempts = max(0, int(self.config.max_retries)) + 1
        for _attempt in range(attempts):
            try:
                content, tokens = self._call_api(user_content)
                self._add_used(tokens)
                parsed = self._parse_content(content)
                return coerce_candidates(parsed, record)
            except Exception:
                continue
        return self._fallback(record)


def create_llm_judge(config: JudgeConfig, state_conn: Any) -> Optional[JudgeFn]:
    """설정이 openai_compatible이고 model_id가 있으면 LLMJudge 콜러블을 반환한다."""
    if str(config.mode).strip().lower() != "openai_compatible" or not str(config.model_id).strip():
        return None
    return LLMJudge(config, state_conn)
