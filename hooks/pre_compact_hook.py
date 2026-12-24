#!/usr/bin/env python3
"""Example host pre-compact hook: remind the agent to persist unsaved facts/decisions.

This hook does NOT write memory. It scans the transcript/context for decision or
preference statements and prints a checklist telling the agent to call `remember`
(or `revise_memory`) before the context is compacted.

Input: plain text or JSON via stdin ({"transcript": ...} / {"context": ...} /
{"messages": [...]}), or --text/--file.

Usage:
    echo '{"transcript": "이번 분기부터 주말 업무 연락은 받지 않기로 결정했어"}' | \\
        python hooks/pre_compact_hook.py --json
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

CUE_WORDS = (
    "결정했", "결정했어", "하기로", "원칙", "앞으로", "기억해", "약속", "선호",
    "취향", "중요한", "반드시", "절대", "decided", "always", "never", "remember",
    "prefer", "preference", "principle", "rule", "must",
)
QUESTION_ENDINGS = ("?", "？", "까?", "까？")


def _configure_utf8_stdio() -> None:
    """Hook stdin/stdout are piped as UTF-8 JSON; Windows default locale (cp1252) must not crash Korean output."""
    for name in ("stdin", "stdout", "stderr"):
        stream = getattr(sys, name, None)
        if stream is not None and hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def _flatten_messages(messages: list[Any]) -> list[str]:
    out: list[str] = []
    for msg in messages:
        if isinstance(msg, str):
            out.append(msg)
        elif isinstance(msg, dict):
            content = msg.get("content")
            if isinstance(content, str):
                out.append(content)
            elif isinstance(content, list):
                for part in content:
                    if isinstance(part, str):
                        out.append(part)
                    elif isinstance(part, dict) and isinstance(part.get("text"), str):
                        out.append(part["text"])
    return out


def _read_text(args: argparse.Namespace) -> str:
    if args.text is not None:
        return args.text
    if args.file:
        return Path(args.file).read_text(encoding="utf-8", errors="ignore")
    if sys.stdin is None or sys.stdin.isatty():
        return ""
    raw = sys.stdin.read()
    if not raw.strip():
        return ""
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return raw
    if isinstance(data, str):
        return data
    if isinstance(data, dict):
        for key in ("transcript", "context", "text", "content"):
            if isinstance(data.get(key), str):
                return data[key]
        if isinstance(data.get("messages"), list):
            return "\n".join(_flatten_messages(data["messages"]))
    if isinstance(data, list):
        return "\n".join(_flatten_messages(data))
    return str(data)


def extract_reminders(text: str, *, max_items: int = 5) -> list[str]:
    reminders: list[str] = []
    seen: set[str] = set()
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith(("```", "#")):
            continue
        if line.startswith(("- ", "* ")):
            line = line[2:].strip()
        if not line or line.endswith(QUESTION_ENDINGS):
            continue
        lowered = line.casefold()
        if not any(cue.casefold() in lowered for cue in CUE_WORDS):
            continue
        snippet = line[:200].strip()
        if not snippet or snippet in seen:
            continue
        seen.add(snippet)
        reminders.append(snippet)
        if len(reminders) >= max_items:
            break
    return reminders


def main(argv: list[str] | None = None) -> int:
    _configure_utf8_stdio()
    parser = argparse.ArgumentParser(description="MemBridge example pre-compact hook")
    parser.add_argument("--text", default=None)
    parser.add_argument("--file", default=None)
    parser.add_argument("--max-items", type=int, default=5)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    text = _read_text(args)
    reminders = extract_reminders(text, max_items=max(int(args.max_items), 1))

    if args.json:
        print(
            json.dumps(
                {
                    "reminders": reminders,
                    "count": len(reminders),
                    "instruction": (
                        "컨텍스트 압축 전, 아래 항목이 MemBridge에 저장됐는지 확인하고 "
                        "빠진 사실/결정은 remember 또는 revise_memory로 기록하세요."
                    ),
                },
                ensure_ascii=False,
            )
        )
        return 0
    print("## MemBridge Pre-Compact Reminder")
    if not reminders:
        print("저장할 핵심 사실/결정 후보가 감지되지 않았습니다.")
        print()
        return 0
    print(
        "컨텍스트 압축 전, 아래 핵심 사실/결정이 MemBridge에 이미 저장됐는지 확인하고 "
        "빠진 항목은 `remember`(사용자 원문이면 role=\"user\") 또는 `revise_memory`로 기록하세요."
    )
    for item in reminders:
        print(f"- [ ] {item}")
    print()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
