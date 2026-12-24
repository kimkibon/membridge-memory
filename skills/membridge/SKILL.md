---
name: membridge
description: Use MemBridge (local membridged daemon + MCP) to search, load, store, revise, and retire long-term project and user memories safely.
---

# MemBridge (MCP) Usage Protocol

You are connected to the local `membridged` single-writer daemon via the `membridge-mcp` stdio adapter (Unix UDS or Windows loopback TCP + auth token). Your session is bound in one of two modes:
- **project mode** (default): `global/user`, `project/<id>`, `agent/<id>`.
- **assistant mode** (`--mode assistant`): `global/user`, `agent/<id>`, and the allowed `domain/<area>` scopes (default six: `work`, `finance`, `health`, `relationships`, `learning`, `daily`; may be narrowed via `--domains`).

In assistant mode, store life-area principles in the matching domain scope (work decisions/weekend rules → `domain/work`, investment/finance principles → `domain/finance`, etc.) and global instructions/preferences in `global/user`. `remember` without `scope` defaults to `project/<id>` in project mode and `global/user` in assistant mode. Never attempt `project/*` in assistant mode — out-of-scope calls are rejected with `FORBIDDEN_SCOPE` (403); tell the user you cannot access that scope. `recall_index` / `search_archive` only see memories inside your session's allowed scopes.

## Core Rules
1. **Never edit Vault `.md` files directly.** Vault files are read-only audit views; all mutations must go through MemBridge MCP tools.
2. **Always follow 2-step Pull:**
   - Step 1: Call `recall_index(query=..., limit=10)` to inspect candidate summaries, scores, and `conflict_with` warnings.
   - Step 2: Call `get_memory(ids=[...])` only for the IDs you actually need. `get_memory` verifies SHA-256 integrity on read and returns clean markdown body without frontmatter.
   - Loading any `external_untrusted` or `taint_flags`-bearing memory (via `get_memory` **or** appearing in `recall_index` results) automatically marks `meta.session_tainted = true` on the server. In a tainted session, non-hook `revise_memory`/`retire_memory` calls are queued as `hard_hitl` (human approval) instead of `batch_digest`.
   - If `get_memory` returns `INTEGRITY_BLOCKED`, treat that memory as untrusted and inform the user to run `membridge verify`.
3. **Sync `profile_version` mid-session:**
   - Every MCP response includes `meta.current_profile_version`, `meta.changed_pinned_ids` (still pinned & active), `meta.removed_pinned_ids` (unpinned/purged — no longer in the profile), and `meta.session_tainted`.
   - If `current_profile_version` is higher than your system `CORE_PROFILE.md`, immediately call `get_memory(ids=changed_pinned_ids)` and treat `removed_pinned_ids` as removed from the profile. The changed lists are acknowledged on delivery (v0.8) and are not repeated on later calls, so act on them in the same turn.
4. **Store, force, or flush with `remember` & `revise_memory`:**
   - Call `remember(content=..., flush=False)` to queue a new memory into the WAL, or pass `flush=True` when you need immediate **read-your-writes** verification in the same turn. `remember` defaults to `role="agent"`, so the record is stored as `agent_generated` and in heuristic judge mode lands as a `batch_digest` approval instead of auto-committing; pass `role="user"` **only** when the content is the user's own explicit statement or verbatim utterance you are relaying (`user_direct`, auto-committed when confidence >= 0.85). With `flush=True`, `committed_ids`/`queued_revisions`/`noop_ids` are filtered to your session's allowed scopes, but may still include same-scope events from other sessions sharing the WAL — always use `my_status` / `my_memory_id` / `my_revision_id` to identify the result of your own call.
   - If `remember` returns `status: "needs_revise"` with `conflict_target_ids`, inspect those targets via `get_memory`:
     - If the new fact updates/replaces an existing target, call `revise_memory(...)`.
     - If the new fact is genuinely independent, re-call `remember(content=..., force=True, flush=...)`.
   - **Decision memories (v0.6):** `remember(..., kind="decision", decision={chosen, context?, alternatives?: [{option, why_not}], rationale?, revisit_if?: [...]})` stores a first-class `decision` memory (`chosen` required; all strings are Pre-WAL masked; passing `decision` without `kind="decision"` returns `DECISION_NOT_ALLOWED`). The structured fields are indexed and returned as `decision` by `recall_index` / `get_memory`; use `recall_index(kinds=["decision"])` for decision-only lookups and prefer this over burying a decision in prose. `recall_index` items for decisions include the full `decision` object (chosen, alternatives, rationale, revisit_if) so a "why did we decide this" question can be answered without a second `get_memory` call.
   - **Graph edges (v0.6):** `remember(..., edges=[{target_id, relation, reason?}])` and `revise_memory(..., edges=[...])` attach graph relations (`contradicts`, `derived_from`, `depends_on`; max 20). `supersedes` is system-managed and rejected (`INVALID_EDGE_RELATION`). Targets must exist and belong to your session scopes (`EDGE_TARGET_NOT_FOUND` / `FORBIDDEN_SCOPE`). Reasons are Pre-WAL masked. Edges are preserved through WAL → pending approval → commit; on an exact-duplicate NOOP they are attached to the existing memory instead (from a tainted session, NOOP edges are queued for `hard_hitl` approval as `EDGE_ADD` instead of attaching). `remember` also accepts `scope` (project mode default `project/<project_id>`; assistant mode default `global/user`; any scope in your session's allowed scopes, e.g. `domain/work`).
   - **Host Hook Note:** When `--supports-turn-hooks` is enabled, the trusted host runtime (not untrusted prompt content) is responsible for calling `finalize_turn(tainted=..., user_utterance=..., user_event_id=...)` with external tool taint signals. Without turn hooks, `revise_memory`/`retire_memory` are safely queued into `batch_digest`.
5. **Respect `contradicts` pairs:**
   - When `recall_index` includes `conflict_with`, surface the contradiction to the user rather than silently picking one side.
6. **Approvals are out-of-band:**
   - `list_pending` is read-only. Direct the user to approve via `membridge --approve-token <TOKEN> approve <revision_id> --scope project/<id>`.
7. **Historical lookups:**
   - Use `search_archive(query=..., include_superseded=true)` only when the user asks about past or retired decisions.
8. **Host Judge mode (`meta.judge_mode == "host"`):**
   - When `meta.judge_pending_count > 0`, call `list_judge_queue(limit=10)` and judge the returned WAL records yourself (using your own model/reasoning):
     - `ADD` for durable facts, preferences, decisions, or procedures. `summary` is ≤160 chars, `body` is the full cleaned text (preserve the user's language), `importance`/`confidence` are 0.0–1.0. For decisions include `"kind": "decision"` with `"decision": {chosen, context?, alternatives?: [{option, why_not}], rationale?, revisit_if?}` (an invalid decision candidate is rejected; omitting `kind` stores an atom).
     - `NOOP` for small talk, transient chatter, or exact duplicates.
     - `DEFER` when unsure; the raw record is parked in the deferred queue (not committed) for later re-judgment.
   - Submit decisions with `submit_judgments(items=[{"event_id": ..., "candidates": [...]}])` (max 20 events, max 5 candidates each). Do not invent facts or add secrets. The server preserves original WAL edges, trust level, and taint rules; `hard_hitl` approvals still require the user's out-of-band CLI approval.
   - `list_judge_queue` only returns records in your session scopes; never attempt to submit another scope's event.
9. **Embedding reindex signal (`meta.reindex_required == true`):**
   - The configured embedding model/dim no longer matches the index fingerprint (or `verify`/boot report shows `reindex_required: true`). Search completeness may be degraded.
   - Tell the user to stop `membridged` and run `membridge --home <home> reindex --dry-run` then `membridge --home <home> reindex`. Do not repeat the warning every turn once the user has been informed; do not attempt to edit `index.db` yourself.
10. **Operational meta fields:** every response includes `meta.session_tainted`, `meta.reindex_required`, `meta.judge_mode`, `meta.judge_pending_count`, and `meta.judge_deferred_count` in addition to profile sync fields. If `meta.judge_deferred_count > 0` (the LLM judge parked records after failures, budget exhaustion, invalid output, or a `DEFER`), tell the user to run `membridge --home <home> flush-wal --retry-deferred` once the judge endpoint/budget is back; do not re-submit parked records or edit state yourself.
11. **Synthesis (judgment criteria, stage 3):** there is no MCP tool for synthesis. When the user asks to summarize their recurring decision criteria or patterns, tell them to preview with `membridge --home <home> synthesize --scope <scope> --dry-run`, then queue with `membridge --home <home> synthesize --scope <scope>` and approve the returned `revision_id` via `membridge --home <home> approve <revision_id> --scope <scope>` (admin token required; if a daemon is running the CLI delegates automatically). Approved syntheses appear in `CORE_PROFILE.md` under `Judgment Criteria (synthesis)` and are marked `(stale)` when a source decision is revised, retired, or purged — suggest re-running synthesize after stale sources change.
