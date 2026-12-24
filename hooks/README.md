# MemBridge host hooks (optional examples)

Lightweight, dependency-free examples that a host (Hermes, Claude Code, Codex, etc.)
can wire into its **pre-prompt** and **pre-compact** hook points. They do not change
the MemBridge core, never edit Vault/state directly, and always exit 0 so a hook
failure cannot break a turn.

## 1. `prompt_recall_hook.py` — automatic recall hints

- Detects recall cues in the user prompt (`예전에`, `원칙`, `결정`, `기억해`, `remember`, `decided`, ...).
- If a cue is present, binds a short-lived read-only IPC session and calls `recall_index`.
- Prints the top 3 **summaries only** (2-step Pull: call `get_memory` for bodies).
  Memories with `external_untrusted` / `taint_flags` are skipped from auto-injection.
- If the cue is absent or the daemon is unreachable, prints nothing (or an empty JSON payload).

Input: stdin plain text / JSON (`{"prompt": "..."}`, `{"user_message": "..."}`, `{"messages": [...]}`)
or `--prompt "..."`.

```bash
# Assistant profile / project scope
echo '{"prompt": "예전에 정한 투자 원칙 기억나?"}' | \
  python hooks/prompt_recall_hook.py --home ~/.membridge --project myproj --json

# Assistant-mode domains
echo '{"prompt": "내 결정 원칙 알려줘"}' | \
  python hooks/prompt_recall_hook.py --home ~/.membridge --mode assistant --domains work,finance
```

Host wiring example (conceptual; use your host's pre-prompt hook mechanism):

```json
{
  "pre_prompt_hook": {
    "command": ["python", "hooks/prompt_recall_hook.py", "--home", "~/.membridge", "--project", "myproj"],
    "stdin": "json",
    "stdout": "append_to_context"
  }
}
```

Use `--json` when your host wants structured output:
`{"cue": "원칙", "injected": [{"id": "mem_...", "summary": "...", "scope": "project/myproj", "score": 0.9}]}`.

## 2. `pre_compact_hook.py` — pre-compaction save reminder

- Scans the transcript/context for decision/preference statements
  (`결정했`, `하기로`, `원칙`, `앞으로`, `기억해`, `decided`, `always`, ...).
- Does **not** write memory itself; prints a checklist reminding the agent to call
  `remember`/`revise_memory` for any unsaved items before compaction.
- Skips questions (`?` endings) and caps output (default 5 items, 200 chars each).

Input: stdin plain text / JSON (`{"transcript": "..."}`, `{"context": "..."}`, `{"messages": [...]}`),
or `--text` / `--file`.

```bash
echo '{"transcript": "이번 분기부터 주말 업무 연락은 받지 않기로 결정했어"}' | \
  python hooks/pre_compact_hook.py --json
```

Host wiring example (conceptual):

```json
{
  "pre_compact_hook": {
    "command": ["python", "hooks/pre_compact_hook.py", "--json"],
    "stdin": "json",
    "stdout": "append_to_context"
  }
}
```

## Notes
- Hooks are **optional**; the core engine and MCP tools are unchanged.
- `prompt_recall_hook.py` needs `membridged` running for the given `--home`;
  `pre_compact_hook.py` is fully offline.
- Keep `SKILL.md` loaded in the agent system prompt for the 2-step Pull and security rules;
  hooks are a safety net, not a replacement.
