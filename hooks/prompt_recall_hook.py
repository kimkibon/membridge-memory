#!/usr/bin/env python3
"""Example host pre-prompt hook: inject top-3 MemBridge recall summaries on recall cues.

Input: plain prompt text or JSON via stdin, or --prompt. Common JSON keys
(prompt/user_message/message/content, or messages[-1].content) are accepted.

Usage:
    echo '{"prompt": "예전에 정한 투자 원칙 기억나?"}' | \\
        python hooks/prompt_recall_hook.py --home ~/.membridge --project myproj

The hook is read-only (recall_index summaries only; no bodies, no writes) and
never fails the host turn: daemon/transport errors yield empty output.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if (ROOT / "src").is_dir() and str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from membridge.config import MemBridgePaths  # noqa: E402
from membridge.daemon.ipc import MemBridgeIPCClient  # noqa: E402

CUE_WORDS = (
    "예전에", "이전에", "지난번", "저번에", "작년", "앞서", "아까",
    "기억해", "기억나", "원칙", "결정", "규칙", "취향", "선호", "remember",
    "previously", "last time", "decided", "preference", "principle", "rule",
)


def _configure_utf8_stdio() -> None:
    """Hook stdin/stdout are piped as UTF-8 JSON; Windows default locale (cp1252) must not crash Korean output."""
    for name in ("stdin", "stdout", "stderr"):
        stream = getattr(sys, name, None)
        if stream is not None and hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def _read_prompt(args: argparse.Namespace) -> str:
    if args.prompt is not None:
        return args.prompt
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
        for key in ("prompt", "user_message", "user_input", "message", "content"):
            val = data.get(key)
            if isinstance(val, str):
                return val
        msgs = data.get("messages")
        if isinstance(msgs, list):
            for m in reversed(msgs):
                if isinstance(m, str):
                    return m
                if isinstance(m, dict) and isinstance(m.get("content"), str):
                    return m["content"]
    return ""


def _find_cue(text: str) -> str | None:
    lowered = text.casefold()
    for cue in CUE_WORDS:
        if cue.casefold() in lowered:
            return cue
    return None


def main(argv: list[str] | None = None) -> int:
    _configure_utf8_stdio()
    parser = argparse.ArgumentParser(description="MemBridge example prompt recall hook")
    parser.add_argument("--home", default="~/.membridge")
    parser.add_argument("--project", default="hook")
    parser.add_argument("--agent", default="hook")
    parser.add_argument("--mode", choices=("project", "assistant"), default="project")
    parser.add_argument("--domains", default="", help="Comma-separated domains for assistant mode")
    parser.add_argument("--prompt", default=None)
    parser.add_argument("--limit", type=int, default=3)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    prompt = _read_prompt(args).strip()
    cue = _find_cue(prompt) if prompt else None
    if not cue:
        if args.json:
            print(json.dumps({"injected": [], "reason": "no_cue"}, ensure_ascii=False))
        return 0

    injected: list[dict[str, Any]] = []
    error: str | None = None
    client = None
    try:
        paths = MemBridgePaths(Path(args.home).expanduser())
        client = MemBridgeIPCClient.from_run_dir(paths.run_dir)
        # Hooks must never stall the host prompt: keep a short read/connect budget.
        hook_timeout = 3.0
        bound = client.call(
            "bind_session",
            {
                "project_id": args.project,
                "agent_id": args.agent,
                "mode": args.mode,
                "domains": [d.strip() for d in args.domains.split(",") if d.strip()],
                "supports_turn_hooks": False,
            },
            timeout=hook_timeout,
        )
        sid = str(bound["session_id"])
        res = client.call(
            "recall_index",
            {"session_id": sid, "query": prompt[:500], "limit": max(int(args.limit), 1)},
            timeout=hook_timeout,
        )
        for item in (res.get("items") or []):
            # 오염/외부 기억 요약은 자동 주입하지 않는다
            if item.get("trust_level") == "external_untrusted" or item.get("taint_flags"):
                continue
            injected.append(
                {
                    "id": item.get("id"),
                    "summary": item.get("summary"),
                    "scope": item.get("scope"),
                    "score": item.get("score"),
                }
            )
            if len(injected) >= max(int(args.limit), 1):
                break
    except Exception as exc:  # never break host prompt flow
        error = f"{type(exc).__name__}: {exc}"
    finally:
        if client is not None:
            try:
                client.close()
            except Exception:
                try:
                    client._sock.close()  # type: ignore[attr-defined]
                except Exception:
                    pass

    if args.json:
        out: dict[str, Any] = {"cue": cue, "injected": injected}
        if error:
            out["error"] = error
        print(json.dumps(out, ensure_ascii=False))
        return 0
    if error:
        return 0
    if not injected:
        return 0
    print("## MemBridge Recall Hints (top 3 summaries; use get_memory for bodies)")
    for item in injected:
        print(f"- `{item['id']}` ({item['scope']}): {item['summary']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
