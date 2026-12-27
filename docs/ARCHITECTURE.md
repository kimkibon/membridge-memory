# MemBridge Architecture

MemBridge gives AI agents durable, local, project- and user-scoped memory without coupling to one agent runtime.
It ships as a single Python package, `membridge` (`src/membridge`), exposing three entry points:

- `membridged`: single-writer daemon (writer lock, WAL consolidation, GC, profile rendering, boot recovery).
- `membridge-mcp`: stdio MCP bridge with 11 tools.
- `membridge`: admin CLI.

The earlier daemon-less `membridge-lite` draft is retired; there is one storage/home layout and one implementation.

## Storage split

| Location | Role | Mutability |
|---|---|---|
| `~/.membridge/vault/` | Human-readable Markdown memory files + audit views (`CORE_PROFILE.md`, `_tombstones/`, `_edges.jsonl`, `_quarantine/`) | Written only by MemBridge; treated read-only for audits. Frontmatter also snapshots governance metadata at write time (`status`, `trust_level`, `importance`, `pinned`, `taint_flags`) so `rebuild-state` can restore trust/importance/taint from Vault alone (`pinned`/status changes after commit remain owned by state events, snapshot and tombstone sidecars) |
| `~/.membridge/state.db` | Runtime state: memory rows, scopes, edges, tombstones, pending revisions, WAL offsets, judge queue, deferred judge queue, ids, hashes | SQLite (WAL mode, synchronous=FULL, secure_delete=ON) |
| `~/.membridge/index.db` | Search index: FTS5 tokens, archive docs, optional sqlite-vec vectors + embedding fingerprint | Rebuildable from Vault/state |
| `~/.membridge/wal/stm_queue.jsonl` | Append-only staging queue for `remember` and judge input | Consumed by daemon with byte offsets; corrupt lines are quarantined to `stm_queue.corrupt.jsonl`; truncated to zero at `judge.wal_rotate_bytes` (1 MiB) once fully consumed |
| `~/.membridge/state_events.jsonl` | Append-only state event log with per-line SHA-256 | Rotated at 1000 lines or rebuild |
| `~/.membridge/state_snapshot.json` | Schema 2 snapshot + SHA-256 checksum | Rewritten on boot/purge/rotation |

## Write path

1. Agent calls an MCP tool → `membridge-mcp` connects to `membridged` over UDS (Unix) or loopback TCP + token (Windows/fallback), binds a session with `{global/user, project/<id>, agent/<id>}` scopes. Each connection is served on its own thread with a 30s idle timeout while all request dispatch still serializes through the single write lock; `remember` defaults to `role="agent"` (`agent_generated`) and only an explicit `role="user"` records `user_direct`. The client response timeout defaults to 60s; after a request is sent, a timeout is not auto-retried (only pre-send connection failure may refresh the endpoint and retry once).
2. Mutations pass Pre-WAL secret masking and scope/taint checks, then land in the WAL or staged mutation queue.
3. The daemon is the single writer: `membridged` acquires `run/membridged.lock` before any recovery, WAL flush, GC or snapshot write (`--once` too). IPC admin calls share the same lock.
4. WAL consolidation runs a **Judge** (heuristic / host-delegated / OpenAI-compatible) producing `ADD`/`NOOP`/`DEFER` candidates, then commits or queues for approval:
   - non-hook sessions and low-confidence, pinned, or tainted mutations become `hard_hitl` / `batch_digest` pending revisions;
   - project-session agent writes to `global/user` are queued as `hard_hitl` ADD approval (`GLOBAL_SCOPE_APPROVAL_REQUIRED`); only `role="user"` direct instruction bypasses this approval;
   - untrusted/tainted **targets** also require `hard_hitl` regardless of session taint (no automatic taint from lookup);
   - GC protects `gc.protect_kinds` (default `decision`, `synthesis`), `importance >= protect_importance_threshold`, and `depends_on` targets; protected overflow becomes pending `ARCHIVE`, not automatic archive;
   - only the user can approve them via CLI with `admin.token`.
5. Commits write Vault Markdown atomically, update `state.db`, append a checksummed state event, update `index.db` (FTS + optional embedding), and refresh `CORE_PROFILE.md` when pinned state changes.

## Recovery & integrity

- `rebuild-state` replays in this order: Vault scan → `state_snapshot.json` (strict schema 2 checksum) → tombstone sidecars (`retired_at >= updated_at`) → edge ledger → current events → archived events (chronological fallback when the snapshot is missing or corrupt). Boot reconcile also reconciles the archive index: missing `archive_docs` rows for retired/superseded/expired memories are restored from state rows and orphan archive rows are removed.
- Event lines and snapshots are checksummed; schema-1 snapshots and checksum-less current event lines (when a snapshot exists) are rejected and trigger archive fallback.
- Purged memories leave only a tombstone row; sidecar files and edge ledger references are pruned, and cascading deletion covers vault, indexes, pending items, the WAL lines of the memory's source events (with `wal_offsets` adjusted so unconsumed lines are not re-read) and matching `judge_queue` records.
- `profile_changes` is capped to the latest 1000 rows; boot/purge refresh the snapshot without creating archives (rotation happens only at the 1000-line threshold or rebuild).

## Decision memories (kind='decision')

Decisions are a first-class memory kind (state schema v5 added `memory_state.decision_json` and the `decision` kind; schema v6 adds `deferred_judge`; older v4 DBs are migrated by a table-copy rebuild in `state_db._migrate_state_schema`). The payload (`src/membridge/decision.py`) is bounded and Pre-WAL masked: `chosen` (required), `context`, `alternatives[{option, why_not}]`, `rationale`, `revisit_if[]`, with the same object written to Vault frontmatter (`decisions/...`) and `memory_state.decision_json`. Structured fields are rendered into the FTS body text and returned by `recall_index` / `get_memory` as `decision`; the heuristic judge passes through `kind`/`decision` from the WAL record, the host/LLM judges may emit them as candidate fields, and pending approvals preserve kind/decision (and `external_untrusted` trust). Snapshot, rebuild-state, archive index and reindex all carry the decision payload; `scripts/eval_decisions.py` gates recall and field recovery in CI.

## Synthesis memories (kind='synthesis', stage 3)

`kind='synthesis'` memories capture recurring judgment criteria derived from decisions in one scope (`src/membridge/synthesis.py` + `LLMSynthesizer` in `daemon/llm_judge.py`). Source selection: active `decision` rows in the same scope, excluding `external_untrusted` and tainted rows, ordered by importance/recency (max 12). `MemBridgeDaemon.synthesize(scope, dry_run=..., limit=...)` returns `preview` / `queued_for_approval` / `skipped` (`NOT_ENOUGH_SOURCES`, `NO_PATTERN`, `UP_TO_DATE`, `PENDING_DUPLICATE`) or `deferred` (LLM failure; heuristic output is never substituted). A same-source-set pending synthesis is skipped instead of creating a duplicate revision. Queued syntheses live in `pending_revisions` (`tier=batch_digest`, `action=ADD`, payload includes `kind='synthesis'` and `synthesis_sources[{source_id, source_hash}]`) and only an explicit approval commits them. `commit_add` validates each source is active, non-synthesis and hash-matching, writes `synthesis_sources` rows plus `derived_from` edges, and stores `synthesis_sources` in Vault frontmatter (restored by `rebuild-state` and the snapshot). Approving a new synthesis in the same scope supersedes older active syntheses and records `supersedes` lineage. Revising/retiring/purging a source marks the synthesis stale through the existing `synthesis_sources.is_stale` propagation, and `CORE_PROFILE.md` renders active syntheses (project scope + `global/user`) under `## Judgment Criteria (synthesis)` within `synthesis_budget`. CLI `membridge synthesize --scope ... [--dry-run] [--limit N]` and IPC `admin_synthesize` both require the admin token; `scripts/eval_synthesis.py` gates the pipeline in CI.

## Search & retrieval

- Korean/English 2-gram tokenizer backed by SQLite FTS5, RRF fusion, optional vector similarity when `sqlite-vec` is available. Query tokens drop stopwords/question words and are joined as an explicit OR query so question-style prompts still recall; bm25 ranks docs matching more query terms higher.
- Scope pre-filtering happens in SQL; `recall_index` returns summaries + conflict warnings, `get_memory` loads bodies and verifies content hashes at read time.
- Embedding providers: `none`, `ollama`, `openai`, `gemini` (stdlib HTTP). `index_meta` stores the embedding fingerprint; mismatches surface `reindex_required` and `membridge reindex` rebuilds the index blue-green, aborting without replacing on embedding failure.

## Judge modes

- `heuristic`: deterministic first-line summary; zero external calls.
- `host`: daemon queues raw WAL records in `judge_queue`; the connected agent (whose own model does the reasoning) calls `list_judge_queue` and `submit_judgments`. No API keys stored by MemBridge.
- `openai_compatible`: calls `{base_url}/chat/completions`, records daily token usage in `daemon_meta`, times out, retries with exponential backoff, and validates/clamps output. `judge.provider` (`openai_compatible|ollama|openai|gemini`, also accepted as `judge.mode` aliases) selects default base URL and API-key env (`OPENAI_API_KEY` / `GEMINI_API_KEY` / none for ollama). The prompt carries re-masked input plus top-5 related active memories from the same scope and `global/user` as `related` context.
- Failure policy (cycle 2, state schema v6): budget exhaustion, HTTP/timeout failure after retries, unparseable JSON, or a candidate set with no valid item raise `JudgeDeferError`. The consolidator parks the raw (already masked) WAL record in `deferred_judge` and writes a `DEFER` ledger row instead of committing a heuristic summary; parked rows survive WAL rotation. `membridge flush-wal --retry-deferred [--limit N]` re-judges parked rows (host mode moves them back to `judge_queue`); a successful retry deletes the parked row and the DEFER marker, a failure bumps `attempts`/`last_error`. Host-mode `DEFER` submissions are parked the same way. Consumers see `meta.judge_deferred_count` and `deferred_judge_count` in verify/reconcile reports.

## Security model

- Pre-WAL masking covers known token patterns and high-entropy strings; short plaintext secrets are not detected.
- Loading untrusted/tainted memories taints the session; subsequent hookless revisions/retirements require `hard_hitl` approval. Edges are validated at ingress and again at commit time (`{base_scope, global/user}`).
- `admin.token` / `membridged.token` guard out-of-band operations against accidents and casual bypass; they are readable by the same OS user, so OS account isolation is the real boundary.
- `list_pending`, judge queue listing/submission, flush result arrays, and profile change notifications are scoped to the bound session. MCP tool errors such as `FORBIDDEN_SCOPE` and `CONFLICT_ALREADY_MODIFIED` return `is_error=True` with a structured JSON payload (`status`, `error_code`, `target_id`, `scope`, `hint`) and no traceback.

## Distribution & CI

- `src/membridge` is the single source and the only package; the former `core/` → `packages/` vendoring (`scripts/sync_core.py`, `.vendored_core_manifest.json`) and the `membridge-lite` draft distribution were removed with the single-package consolidation.
- GitHub Actions runs compile, stdlib-only tests and tests-with-optional-deps on Linux and Windows across supported Python versions, then runs the retrieval, decision, judge-pipeline and synthesis eval gates (`scripts/eval_retrieval.py --min-recall5 0.9`, `scripts/eval_decisions.py --min-recall5 0.9 --min-field 0.9`, `scripts/eval_judge.py --min-accuracy 0.9 --min-field 0.9`, `scripts/eval_synthesis.py --min-accuracy 0.9 --min-criteria 0.9 --min-citations 0.9`), builds wheel + sdist, smoke-installs the wheel in an isolated venv, and attaches artifacts to GitHub Releases on version tags. macOS is supported by the code (same POSIX paths/UDS) but is not part of the hosted CI matrix to keep runs fast and reliable.
