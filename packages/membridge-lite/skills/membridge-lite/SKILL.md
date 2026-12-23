---
name: membridge-lite
description: Use MemBridge Lite (daemon-less local CLI) via shell commands to search, load, store, revise, and retire long-term memories without running an MCP server.
---

# MemBridge Lite (CLI) Usage Protocol

Use the `membridge-lite` CLI directly from the shell. All commands output structured JSON and share the same 3-split local storage (`Vault/*.md`, `state.db`, `index.db`), Korean 2-gram FTS5 search (including archived summaries), optional vector embeddings (`ollama`/`openai`/`gemini`), and Pre-WAL secret masking as MemBridge Full. `membridge-lite` acquires the same writer lock as the daemon (waits up to 5s) — if `membridged` is running it returns `DAEMON_RUNNING` (exit 5), and on a Full-mode home (`admin.token` exists) `purge`/`pin` additionally require `--approve-token <TOKEN>`.

> **Scope & Safety Note:** Lite mode runs without a background daemon and is designed for single-user, single-agent local workflows. Never edit Vault `.md` files directly; always use `membridge-lite` commands.

## Standard Workflow

### 1. Check Core Profile at Session Start
```bash
membridge-lite --project <project_slug> profile
```

### 2. Search Before Answering or Saving (2-Step Pull)
```bash
membridge-lite --project <project_slug> recall "<query>" --limit 10
membridge-lite --project <project_slug> get <id1> <id2>
```

### 3. Store or Revise Memories
```bash
membridge-lite --project <project_slug> remember \
  --summary "<one-line summary>" \
  --body "<detailed markdown body>"
```
- If the output returns `"status": "needs_revise"` with `conflict_target_ids`:
  1. Inspect with `membridge-lite get <target_id>`.
  2. Update with `membridge-lite --project <project_slug> revise <target_id> --summary "..." --body "..." --reason "..."`.
  3. Or re-run `remember` with `--force` if it is a separate fact.

### 4. Retire, Archive Search, GC, and Maintenance
```bash
membridge-lite --project <project_slug> retire <target_id> --reason "<reason>"
membridge-lite --project <project_slug> archive "<query>"
membridge-lite --project <project_slug> pin <memory_id>
membridge-lite --project <project_slug> gc
membridge-lite verify
```
