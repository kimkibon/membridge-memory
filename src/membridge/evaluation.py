"""Lightweight retrieval evaluation (stdlib only) for `membridge eval`.

Dataset formats (JSON array / JSON object with `cases`/`queries`/`items` / JSONL lines):

    {"query": "왜 PostgreSQL로 정했지?", "expected_ids": ["dec_..."], "scope": "project/A"}
    {"query": "주말 업무 원칙", "expected_keywords": ["주말", "워라밸"]}

Each case needs `query` and at least one of `expected_ids` or `expected_keywords`.
`scope` is optional; when omitted the whole local home is evaluated (operator CLI only,
never exposed as an MCP tool). `kinds` and `include_superseded` are optional.

Metrics are computed over top-k results (k=1 and k=5) plus MRR for `recall_index`
(active index) and/or `search_archive` (archived/superseded index).
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Optional, Sequence

from membridge.retrieval.search import recall_index, search_archive
from membridge.storage.vault import parse_vault_markdown


@dataclass
class EvalCase:
    query: str
    expected_ids: list[str]
    expected_keywords: list[str]
    scope: Optional[str] = None
    kinds: Optional[list[str]] = None
    include_superseded: bool = True
    include_untrusted: bool = False

    @classmethod
    def from_dict(cls, raw: Any, index: int = 0) -> "EvalCase":
        if not isinstance(raw, dict):
            raise ValueError(f"case #{index}: must be a JSON object")
        query = raw.get("query")
        if not isinstance(query, str) or not query.strip():
            raise ValueError(f"case #{index}: 'query' must be a non-empty string")
        ids_raw = raw.get("expected_ids") or []
        keywords_raw = raw.get("expected_keywords") or []
        if isinstance(ids_raw, str):
            ids_raw = [ids_raw]
        if isinstance(keywords_raw, str):
            keywords_raw = [keywords_raw]
        if not isinstance(ids_raw, list) or not all(isinstance(x, str) for x in ids_raw):
            raise ValueError(f"case #{index}: 'expected_ids' must be a list of strings")
        if not isinstance(keywords_raw, list) or not all(isinstance(x, str) for x in keywords_raw):
            raise ValueError(f"case #{index}: 'expected_keywords' must be a list of strings")
        expected_ids = [x.strip() for x in ids_raw if x.strip()]
        expected_keywords = [x.strip() for x in keywords_raw if x.strip()]
        if not expected_ids and not expected_keywords:
            raise ValueError(
                f"case #{index}: provide 'expected_ids' and/or 'expected_keywords'"
            )
        scope = raw.get("scope")
        if scope is not None and (not isinstance(scope, str) or not scope.strip()):
            raise ValueError(f"case #{index}: 'scope' must be a non-empty string when present")
        kinds = raw.get("kinds")
        if kinds is not None:
            if not isinstance(kinds, list) or not all(isinstance(k, str) for k in kinds):
                raise ValueError(f"case #{index}: 'kinds' must be a list of strings")
        return cls(
            query=query.strip(),
            expected_ids=expected_ids,
            expected_keywords=expected_keywords,
            scope=scope.strip() if isinstance(scope, str) else None,
            kinds=list(kinds) if kinds else None,
            include_superseded=bool(raw.get("include_superseded", True)),
            include_untrusted=bool(raw.get("include_untrusted", False)),
        )


def load_eval_dataset(path: Path) -> list[EvalCase]:
    """Load a JSON or JSONL evaluation dataset."""
    text = path.read_text(encoding="utf-8-sig")
    stripped = text.strip()
    if not stripped:
        raise ValueError("dataset is empty")
    raw_cases: Any
    parsed = False
    if path.suffix.lower() in (".json", ".jsonl", ".ndjson") or stripped[0] in "[{":
        try:
            raw_cases = json.loads(stripped)
            parsed = True
        except json.JSONDecodeError:
            parsed = False
    if not parsed:
        raw_cases = []
        for lineno, line in enumerate(stripped.splitlines(), start=1):
            line = line.strip()
            if not line:
                continue
            try:
                raw_cases.append(json.loads(line))
            except json.JSONDecodeError as exc:
                raise ValueError(f"line {lineno}: invalid JSON ({exc.msg})") from exc
    if isinstance(raw_cases, dict):
        for key in ("cases", "queries", "items"):
            if isinstance(raw_cases.get(key), list):
                raw_cases = raw_cases[key]
                break
        else:
            raise ValueError("dataset object must contain a 'cases'/'queries'/'items' list")
    if not isinstance(raw_cases, list) or not raw_cases:
        raise ValueError("dataset must contain at least one case")
    return [EvalCase.from_dict(item, i) for i, item in enumerate(raw_cases)]


def load_eval_suite(path: Path) -> tuple[list[EvalCase], Optional[dict[str, Any]]]:
    """Load a dataset file. If it embeds a `memories` corpus (with `queries`), return it for
    ephemeral seeding; otherwise behave like `load_eval_dataset` (corpus=None)."""
    raw = json.loads(path.read_text(encoding="utf-8-sig").strip())
    if isinstance(raw, dict) and isinstance(raw.get("memories"), list) and raw["memories"]:
        raw_cases = raw.get("queries") or raw.get("cases") or raw.get("items")
        if not isinstance(raw_cases, list) or not raw_cases:
            raise ValueError("corpus dataset must contain a non-empty 'queries'/'cases' list")
        cases = [EvalCase.from_dict(item, i) for i, item in enumerate(raw_cases)]
        memories = raw["memories"]
        if not all(isinstance(m, dict) and str(m.get("summary") or "").strip() for m in memories):
            raise ValueError("every corpus memory must be an object with non-empty 'summary'")
        corpus = {
            "name": str(raw.get("name") or path.stem),
            "default_scope": str(raw.get("scope") or "project/eval"),
            "memories": memories,
        }
        return cases, corpus
    return load_eval_dataset(path), None


def run_corpus_eval(
    memories: Sequence[dict[str, Any]],
    cases: Iterable[EvalCase | dict[str, Any]],
    *,
    config: Any = None,
    sources: Sequence[str] = ("active",),
    limit: int = 10,
    verbose: bool = False,
    include_untrusted: bool = False,
) -> dict[str, Any]:
    """Seed an ephemeral isolated home with a corpus and evaluate retrieval (stdlib + package only).

    Fixture `id` values in `expected_ids` are mapped to the generated memory IDs. The current
    embedding provider from `config` (typically the caller home's config.yaml) is used, so the
    same dataset can be compared before/after switching FTS-only vs hybrid embeddings.
    """
    import tempfile

    from membridge.config import MemBridgePaths
    from membridge.daemon.core import MemBridgeDaemon
    from membridge.models import MemoryDraft

    with tempfile.TemporaryDirectory(prefix="membridge-eval-") as tmp:
        paths = MemBridgePaths(Path(tmp))
        daemon = MemBridgeDaemon(paths, config=config) if config is not None else MemBridgeDaemon(paths)
        try:
            id_map: dict[str, str] = {}
            default_scope = "project/eval"
            for i, m in enumerate(memories):
                fixture_id = str(m.get("id") or f"m{i + 1:03d}")
                scope = str(m.get("scope") or default_scope)
                summary = str(m.get("summary") or "").strip()
                body = str(m.get("body") or summary)
                kind = str(m.get("kind") or "atom")
                decision = m.get("decision")
                draft = MemoryDraft(
                    scope=scope,
                    summary=summary,
                    body=body,
                    kind=kind,  # type: ignore[arg-type]
                    atom_type="semantic" if kind == "atom" else None,
                    trust_level=str(m.get("trust_level") or "user_direct"),  # type: ignore[arg-type]
                    importance=float(m.get("importance", 0.5)),
                    taint_flags=list(m.get("taint_flags") or []),
                    decision=decision if isinstance(decision, dict) else None,
                )
                res = daemon.tx.commit_add(
                    draft,
                    idempotency_key=f"evalset:{fixture_id}",
                    source_channel="cli",
                )
                id_map[fixture_id] = res.memory_id
            norm_cases: list[EvalCase] = []
            for i, c in enumerate(cases):
                case = c if isinstance(c, EvalCase) else EvalCase.from_dict(c, i)
                norm_cases.append(
                    EvalCase(
                        query=case.query,
                        expected_ids=[id_map.get(x, x) for x in case.expected_ids],
                        expected_keywords=case.expected_keywords,
                        scope=case.scope,
                        kinds=case.kinds,
                        include_superseded=case.include_superseded,
                        include_untrusted=case.include_untrusted,
                    )
                )
            result = evaluate_dataset(
                daemon.state_conn,
                daemon.tx.index_conn,
                paths.vault_dir,
                cases=norm_cases,
                sources=sources,
                limit=limit,
                vec_loaded=daemon.tx.vec_loaded,
                embedding_provider=daemon.embedding_provider,
                verbose=verbose,
                include_untrusted=include_untrusted,
            )
            result["corpus"] = {
                "memories": len(memories),
                "seeded_ids": len(id_map),
            }
            result["embedding"] = daemon.embedding_status()
            return result
        finally:
            daemon.close()


def _state_text_for_id(state_conn: Any, vault_dir: Path, memory_id: str) -> str:
    """Best-effort target text for keyword matching (state summary/decision + vault body)."""
    row = state_conn.execute(
        "SELECT summary, decision_json, source_path, scope FROM memory_state WHERE id = ?",
        (memory_id,),
    ).fetchone()
    if row is None:
        return ""
    parts = [str(row["summary"] or "")]
    if row["decision_json"]:
        parts.append(str(row["decision_json"]))
    source_path = row["source_path"]
    if source_path:
        try:
            p = vault_dir / str(source_path)
            if p.exists():
                _, body = parse_vault_markdown(p)
                parts.append(body)
        except Exception:
            pass
    return "\n".join(parts)


def _match_rank(
    case: EvalCase,
    results: Sequence[dict[str, Any]],
    *,
    text_for: Callable[[dict[str, Any]], str],
) -> tuple[Optional[int], Optional[str], Optional[str]]:
    ids = set(case.expected_ids)
    keywords = [k.casefold() for k in case.expected_keywords]
    for rank, item in enumerate(results, start=1):
        item_id = str(item.get("id") or "")
        if ids and item_id in ids:
            return rank, item_id, "id"
        if keywords:
            text = text_for(item).casefold()
            if any(k in text for k in keywords):
                return rank, item_id, "keyword"
    return None, None, None


def _metrics(rows: list[dict[str, Any]]) -> dict[str, Any]:
    n = len(rows)
    if n == 0:
        return {"n": 0, "hit_at_1": 0.0, "hit_at_5": 0.0, "mrr": 0.0, "misses": []}
    h1 = sum(1 for r in rows if r["rank"] is not None and r["rank"] <= 1) / n
    h5 = sum(1 for r in rows if r["rank"] is not None and r["rank"] <= 5) / n
    rr = sum(1.0 / r["rank"] if r["rank"] else 0.0 for r in rows) / n
    misses = [r["query"] for r in rows if r["rank"] is None or r["rank"] > 5]
    return {
        "n": n,
        "hit_at_1": round(h1, 4),
        "hit_at_5": round(h5, 4),
        "mrr": round(rr, 4),
        "misses": misses,
    }


def evaluate_dataset(
    state_conn: Any,
    index_conn: Any,
    vault_dir: Path,
    *,
    cases: Iterable[EvalCase | dict[str, Any]],
    sources: Sequence[str] = ("active",),
    limit: int = 10,
    vec_loaded: bool = False,
    embedding_provider: Any = None,
    verbose: bool = False,
    include_untrusted: bool = False,
) -> dict[str, Any]:
    """Evaluate a dataset against recall_index (active) and/or search_archive."""
    norm_cases = [
        c if isinstance(c, EvalCase) else EvalCase.from_dict(c, i)
        for i, c in enumerate(cases)
    ]
    if not norm_cases:
        raise ValueError("no evaluation cases supplied")
    unknown = [s for s in sources if s not in ("active", "archive")]
    if unknown:
        raise ValueError(f"unknown source(s): {unknown}")
    k_limit = max(int(limit), 5)

    all_scopes = sorted(
        {
            str(r["scope"])
            for r in state_conn.execute("SELECT DISTINCT scope FROM memory_state").fetchall()
            if r["scope"]
        }
    )
    per_source_rows: dict[str, list[dict[str, Any]]] = {s: [] for s in sources}
    details: list[dict[str, Any]] = []

    for case in norm_cases:
        allowed = {case.scope} if case.scope else set(all_scopes)
        case_include_untrusted = bool(include_untrusted or case.include_untrusted)
        for source in sources:
            if source == "active":
                results = recall_index(
                    state_conn,
                    index_conn,
                    query=case.query,
                    allowed_scopes=allowed,
                    kinds=case.kinds,
                    limit=k_limit,
                    vec_loaded=vec_loaded,
                    embedding_provider=embedding_provider,
                    include_untrusted=case_include_untrusted,
                )

                def _text_for(item: dict[str, Any], _allowed: set[str] = allowed) -> str:
                    mid = str(item.get("id") or "")
                    text = _state_text_for_id(state_conn, vault_dir, mid)
                    dec = item.get("decision")
                    if dec:
                        text += "\n" + json.dumps(dec, ensure_ascii=False)
                    return text

            else:
                results = search_archive(
                    index_conn,
                    query=case.query,
                    allowed_scopes=allowed,
                    include_superseded=case.include_superseded,
                    limit=k_limit,
                    state_conn=state_conn,
                    include_untrusted=case_include_untrusted,
                )

                def _text_for(item: dict[str, Any]) -> str:
                    return str(item.get("summary") or "")

            rank, matched_id, matched_by = _match_rank(case, results, text_for=_text_for)
            row = {
                "query": case.query,
                "source": source,
                "rank": rank,
                "matched_id": matched_id,
                "matched_by": matched_by,
                "hit_at_1": bool(rank is not None and rank <= 1),
                "hit_at_5": bool(rank is not None and rank <= 5),
                "reciprocal_rank": round(1.0 / rank, 4) if rank else 0.0,
            }
            per_source_rows[source].append(row)
            if verbose:
                details.append(row)

    out: dict[str, Any] = {
        "queries": len(norm_cases),
        "sources": {s: _metrics(per_source_rows[s]) for s in sources},
    }
    if verbose:
        out["details"] = details
    return out
