from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from typing import Any, Optional

from membridge.daemon.transactions import ScopeForbiddenError
from membridge.decision import parse_decision_json
from membridge.retrieval.embeddings import EmbeddingProvider
from membridge.security.pre_wal import escape_context_tags
from membridge.storage.tokenizer import tokenize_ko_en
from membridge.storage.vault import parse_vault_markdown, sha256_file

RRF_K = 60

# P1-2: remember() 충돌 오탐 방지용 범용 서술어/기능어 2-gram 및 불용어 목록
_CONFLICT_STOP_TOKENS = frozenset(
    {
        "사용",
        "용한",
        "한다",
        "합니",
        "니다",
        "이다",
        "입니",
        "있다",
        "없다",
        "설정",
        "방식",
        "경우",
        "위해",
        "대한",
        "통해",
        "기반",
        "기본",
        "적용",
        "처리",
        "지원",
        "추가",
        "변경",
        "이용",
        "관한",
        "관련",
        "에서",
        "으로",
        "하고",
        "하는",
        "되는",
        "된다",
        "습니",
        "use",
        "used",
        "using",
        "with",
        "from",
        "that",
        "this",
        "have",
        "will",
        "for",
        "and",
        "the",
        "are",
        "was",
        "were",
    }
)


# P0-1: 질의측 불용어. FTS5는 공백으로 나열한 토큰을 암묵적 AND로 해석하므로 질문형 문장의
# 기능어/의문사 2-gram이 결과를 0건으로 만든다. 문서 토큰은 그대로 두고 질의 토큰만 걸러 OR
# 질의로 완화한다(bm25가 질의 토큰을 더 많이 포함한 문서를 상위로 올린다).
_QUERY_STOP_TOKENS = frozenset(
    {
        # English function words / question words
        "a", "an", "and", "are", "as", "at", "be", "been", "being", "but", "by",
        "can", "could", "did", "do", "does", "for", "from", "had", "has", "have",
        "he", "her", "here", "his", "how", "i", "if", "in", "into", "is", "it",
        "its", "may", "me", "might", "must", "my", "no", "not", "of", "on", "or",
        "our", "per", "she", "should", "so", "than", "that", "the", "their", "them",
        "then", "there", "these", "they", "this", "those", "to", "use", "used",
        "using", "was", "we", "were", "what", "when", "where", "which", "who",
        "why", "will", "with", "would", "you", "your",
        # Korean single-syllable particles / question words
        "가", "과", "는", "도", "를", "로", "및", "뭐", "몇", "에", "와", "은", "을",
        "의", "이", "좀", "왜",
        # Korean question / ending bigrams
        "가나", "가요", "거야", "건가", "게요", "그래", "까요", "나요", "니까", "니다",
        "되나", "되는", "되어", "됩니", "되었", "됐나", "려면", "래서", "무엇", "뭐가",
        "뭐야", "어느", "어디", "어떤", "어떻", "없나", "없어", "있나", "있어", "인가",
        "인지", "일까", "이었", "였나", "합니", "하면", "해도", "하나", "했나", "했지",
        "할까", "언제", "다시", "하기", "기로", "할지", "될지",
    }
)

_QUERY_TOKEN_LIMIT = 32


def _build_fts_match_query(query: str) -> str:
    """질의를 FTS5 OR 질의로 변환한다(불용어 제거, 전부 걸러지면 원본 토큰으로 폴백).

    tokenize_ko_en이 만든 토큰은 [0-9A-Za-z_]+ 또는 한글 2-gram뿐이라 FTS5 구문 주입이 없다.
    """
    raw_tokens = list(dict.fromkeys(tokenize_ko_en(query).split()))
    if not raw_tokens:
        return ""
    filtered = [t for t in raw_tokens if t not in _QUERY_STOP_TOKENS]
    tokens = (filtered or raw_tokens)[:_QUERY_TOKEN_LIMIT]
    return " OR ".join(f'"{t}"' for t in tokens)


def resolve_latest_active_id(state_conn: sqlite3.Connection, memory_id: str) -> Optional[str]:
    """supersedes 체인을 따라 현재 active & ok 상태인 최신 원자 ID를 해석한다."""
    visited: set[str] = set()
    curr = memory_id
    while curr and curr not in visited:
        visited.add(curr)
        row = state_conn.execute(
            "SELECT id, status, integrity_status FROM memory_state WHERE id = ?",
            (curr,),
        ).fetchone()
        if row is None:
            return None
        if row["status"] == "active" and row["integrity_status"] == "ok":
            return str(row["id"])
        nxt = state_conn.execute(
            "SELECT source_id FROM memory_edges WHERE target_id = ? AND relation = 'supersedes' "
            "ORDER BY rowid DESC LIMIT 1",
            (curr,),
        ).fetchone()
        if nxt is None:
            return None
        curr = str(nxt["source_id"])
    return None


def _row_untrusted(trust_level: Any, taint_flags_json: Any) -> bool:
    """external_untrusted 또는 taint_flags가 비어 있지 않은 행 = 기본 검색에서 제외 대상."""
    if str(trust_level) == "external_untrusted":
        return True
    flags = str(taint_flags_json if taint_flags_json is not None else "[]").strip()
    return flags not in ("[]", "", "null")


def untrusted_ids_for_scopes(state_conn: Any, allowed_scopes: set[str]) -> set[str]:
    """허용 스코프 내 비신뢰(untrusted/tainted) 기억 ID 집합 — 랭킹 전 제외용."""
    if not allowed_scopes:
        return set()
    scopes_list = sorted(allowed_scopes)
    ph = ",".join("?" for _ in scopes_list)
    rows = state_conn.execute(
        f"""
        SELECT id, trust_level, taint_flags_json FROM memory_state
        WHERE scope IN ({ph})
          AND status = 'active'
          AND (trust_level = 'external_untrusted'
               OR (taint_flags_json IS NOT NULL
                   AND TRIM(taint_flags_json) NOT IN ('[]', '', 'null')))
        """,
        tuple(scopes_list),
    ).fetchall()
    return {str(r["id"]) for r in rows}


def _trusted_state_filter(alias: str = "") -> str:
    p = f"{alias}." if alias else ""
    return (
        f"{p}trust_level != 'external_untrusted' "
        f"AND ({p}taint_flags_json IS NULL OR TRIM({p}taint_flags_json) IN ('[]', '', 'null'))"
    )


def _find_active_contradictions(
    state_conn: sqlite3.Connection,
    memory_id: str,
    allowed_scopes: set[str],
    max_items: int = 2,
    *,
    include_untrusted: bool = False,
) -> list[dict[str, Any]]:
    """해당 기억(및 과거 superseded 조상 포함)의 contradicts 엣지를 최신 active 원자로 해석해 최대 2개 반환."""
    lineage: set[str] = {memory_id}
    queue = [memory_id]
    while queue:
        cur_id = queue.pop()
        prev_rows = state_conn.execute(
            "SELECT target_id FROM memory_edges WHERE source_id = ? AND relation = 'supersedes'",
            (cur_id,),
        ).fetchall()
        for pr in prev_rows:
            tid = str(pr["target_id"])
            if tid not in lineage:
                lineage.add(tid)
                queue.append(tid)

    placeholders = ",".join("?" for _ in lineage)
    edge_rows = state_conn.execute(
        f"""
        SELECT source_id, target_id, reason FROM memory_edges
        WHERE relation = 'contradicts'
          AND (source_id IN ({placeholders}) OR target_id IN ({placeholders}))
        """,
        (*lineage, *lineage),
    ).fetchall()

    results: list[dict[str, Any]] = []
    seen: set[str] = {memory_id}
    for er in edge_rows:
        other = str(er["target_id"]) if str(er["source_id"]) in lineage else str(er["source_id"])
        latest_other = resolve_latest_active_id(state_conn, other)
        if not latest_other or latest_other in seen:
            continue
        meta = state_conn.execute(
            "SELECT id, scope, summary, trust_level, taint_flags_json FROM memory_state WHERE id = ?",
            (latest_other,),
        ).fetchone()
        if meta is None or meta["scope"] not in allowed_scopes:
            continue
        if not include_untrusted and _row_untrusted(meta["trust_level"], meta["taint_flags_json"]):
            continue
        seen.add(latest_other)
        results.append(
            {
                "id": str(meta["id"]),
                "summary": str(meta["summary"]),
                "reason": er["reason"],
            }
        )
        if len(results) >= max_items:
            break
    return results


def recall_index(
    state_conn: sqlite3.Connection,
    index_conn: sqlite3.Connection,
    *,
    query: str,
    allowed_scopes: set[str],
    kinds: Optional[list[str]] = None,
    limit: int = 10,
    vec_loaded: bool = False,
    query_embedding: Optional[bytes] = None,
    embedding_provider: Optional[EmbeddingProvider] = None,
    include_untrusted: bool = False,
) -> list[dict[str, Any]]:
    """Ch.4 v0.3 사전 필터 하이브리드 검색 + 순수 RRF + contradicts 동반 반환(결과당 최대 2개).

    include_untrusted=False(기본)면 external_untrusted/tainted 기억을 랭킹 전에 제외한다.
    외부 메일/자료를 명시적으로 확인할 때만 True로 열며, 호출자는 노출된 untrusted ID에 대해
    기존 계약대로 세션을 오염(taint) 처리해야 한다.
    """
    if not allowed_scopes:
        return []

    scopes_list = sorted(allowed_scopes)
    scope_ph = ",".join("?" for _ in scopes_list)
    untrusted_ids: set[str] = (
        set() if include_untrusted else untrusted_ids_for_scopes(state_conn, allowed_scopes)
    )

    if vec_loaded and query_embedding is None and embedding_provider is not None:
        query_embedding = embedding_provider.embed(query)

    vec_ranks: dict[str, int] = {}
    if vec_loaded and query_embedding is not None:
        vec_candidates: list[tuple[float, str]] = []
        k_fetch = max(30, min(30 + len(untrusted_ids), 200))
        for sc in scopes_list:
            rows = index_conn.execute(
                f"""
                SELECT m.id, v.distance, m.kind, m.is_stale
                FROM active_vec v
                JOIN active_memories m ON m.doc_rowid = v.doc_rowid
                WHERE v.embedding MATCH ? AND k = {k_fetch} AND v.scope = ?
                """,
                (query_embedding, sc),
            ).fetchall()
            for r in rows:
                if int(r["is_stale"]) != 0:
                    continue
                if kinds and r["kind"] not in kinds:
                    continue
                mid = str(r["id"])
                if mid in untrusted_ids:
                    continue
                vec_candidates.append((float(r["distance"]), mid))
        vec_candidates.sort(key=lambda x: x[0])
        for rank, (_, mid) in enumerate(vec_candidates[:30], start=1):
            if mid not in vec_ranks:
                vec_ranks[mid] = rank

    fts_ranks: dict[str, int] = {}
    q_tokens = _build_fts_match_query(query)
    if q_tokens:
        params: list[Any] = [q_tokens, *scopes_list]
        kind_clause = ""
        if kinds:
            kind_ph = ",".join("?" for _ in kinds)
            kind_clause = f" AND m.kind IN ({kind_ph})"
            params.extend(kinds)
        untrusted_clause = ""
        if untrusted_ids:
            u_ph = ",".join("?" for _ in sorted(untrusted_ids))
            untrusted_clause = f" AND m.id NOT IN ({u_ph})"
            params.extend(sorted(untrusted_ids))

        fts_rows = index_conn.execute(
            f"""
            SELECT m.id
            FROM active_fts f
            JOIN active_memories m ON m.doc_rowid = f.rowid
            WHERE active_fts MATCH ?
              AND m.scope IN ({scope_ph})
              AND m.is_stale = 0
              {kind_clause}
              {untrusted_clause}
            ORDER BY bm25(active_fts)
            LIMIT 30
            """,
            params,
        ).fetchall()
        for rank, r in enumerate(fts_rows, start=1):
            fts_ranks[str(r["id"])] = rank

    # 한글 1글자 질의어(예: "팀 인원"의 "팀")는 2-gram 색인에서 "팀은"과 매칭되지 않으므로
    # 요약 부분문자열 후보를 보강한다(스코프·신뢰·상태 필터 동일 적용).
    import re as _re

    short_ko_terms = [w for w in _re.findall(r"[가-힣]+", str(query or "")) if len(w) == 1]
    if short_ko_terms:
        sp = [*scopes_list]
        like_clause = " OR ".join("summary LIKE ?" for _ in short_ko_terms)
        sp.extend(f"%{w}%" for w in short_ko_terms)
        kind_clause_s = ""
        if kinds:
            kph = ",".join("?" for _ in kinds)
            kind_clause_s = f" AND kind IN ({kph})"
            sp.extend(kinds)
        trust_clause_s = "" if include_untrusted else f" AND {_trusted_state_filter()}"
        st_rows = state_conn.execute(
            f"""
            SELECT id FROM memory_state
            WHERE scope IN ({scope_ph}) AND status = 'active' AND integrity_status = 'ok'
              {trust_clause_s}
              {kind_clause_s}
              AND ({like_clause})
            ORDER BY importance DESC, COALESCE(last_confirmed_at, 0) DESC
            LIMIT 15
            """,
            tuple(sp),
        ).fetchall()
        for r in st_rows:
            mid = str(r["id"])
            if mid not in fts_ranks:
                fts_ranks[mid] = len(fts_ranks) + 1

    candidate_ids = set(vec_ranks.keys()) | set(fts_ranks.keys())
    if not candidate_ids:
        return []

    cand_ph = ",".join("?" for _ in candidate_ids)
    now_ts = int(time.time())
    state_rows = state_conn.execute(
        f"""
        SELECT id, kind, scope, summary, pinned, importance, decision_json,
               trust_level, taint_flags_json,
               COALESCE(last_confirmed_at, 0) AS last_conf
        FROM memory_state
        WHERE id IN ({cand_ph}) AND status = 'active' AND integrity_status = 'ok'
          AND (valid_until IS NULL OR valid_until >= ?)
          {"AND " + _trusted_state_filter() if not include_untrusted else ""}
        """,
        (*candidate_ids, now_ts),
    ).fetchall()

    scored: list[tuple[tuple[float, int, float, int], sqlite3.Row, float]] = []
    for r in state_rows:
        mid = str(r["id"])
        rrf = 0.0
        if mid in vec_ranks:
            rrf += 1.0 / (RRF_K + vec_ranks[mid])
        if mid in fts_ranks:
            rrf += 1.0 / (RRF_K + fts_ranks[mid])
        sort_key = (rrf, int(r["pinned"]), float(r["importance"]), int(r["last_conf"]))
        scored.append((sort_key, r, rrf))

    scored.sort(key=lambda x: x[0], reverse=True)

    output: list[dict[str, Any]] = []
    for _, r, rrf in scored[:limit]:
        mid = str(r["id"])
        conflicts = _find_active_contradictions(
            state_conn,
            mid,
            allowed_scopes,
            max_items=2,
            include_untrusted=include_untrusted,
        )
        try:
            taint_flags = json.loads(str(r["taint_flags_json"] or "[]"))
        except Exception:
            taint_flags = []
        item: dict[str, Any] = {
            "id": mid,
            "kind": str(r["kind"]),
            "scope": str(r["scope"]),
            "summary": str(r["summary"]),
            "score": round(rrf, 6),
            "trust_level": str(r["trust_level"]),
            "taint_flags": taint_flags,
        }
        if str(r["kind"]) == "decision":
            decision = parse_decision_json(r["decision_json"])
            if decision:
                item["decision"] = decision
        if conflicts:
            item["conflict_with"] = conflicts
        output.append(item)
    return output


def get_memory(
    state_conn: sqlite3.Connection,
    vault_dir: Path,
    *,
    ids: list[str],
    allowed_scopes: set[str],
    index_conn: Optional[sqlite3.Connection] = None,
    vec_loaded: bool = False,
) -> list[dict[str, Any]]:
    """2단계 본문 로드: 스코프 권한 검사 + 읽기 시점 해시 검증 + frontmatter 분리 + 접근 통계 갱신."""
    now_ts = int(time.time())
    results: list[dict[str, Any]] = []
    for mid in ids:
        row = state_conn.execute(
            "SELECT * FROM memory_state WHERE id = ?",
            (mid,),
        ).fetchone()
        if row is None:
            continue
        if row["scope"] not in allowed_scopes:
            raise ScopeForbiddenError(f"FORBIDDEN_SCOPE: {mid} belongs to {row['scope']}")

        file_path = vault_dir / str(row["source_path"])
        integrity = str(row["integrity_status"])
        if integrity == "ok":
            if not file_path.exists():
                integrity = "missing_file"
            elif sha256_file(file_path) != str(row["verified_hash"]):
                integrity = "hash_mismatch"

            if integrity != "ok":
                state_conn.execute(
                    "UPDATE memory_state SET integrity_status = ?, updated_at = ? WHERE id = ?",
                    (integrity, now_ts, mid),
                )
                if index_conn is not None:
                    idx_row = index_conn.execute(
                        "SELECT doc_rowid FROM active_memories WHERE id = ?", (mid,)
                    ).fetchone()
                    if idx_row is not None:
                        if vec_loaded:
                            index_conn.execute(
                                "DELETE FROM active_vec WHERE doc_rowid = ?", (idx_row["doc_rowid"],)
                            )
                        index_conn.execute(
                            "DELETE FROM active_memories WHERE doc_rowid = ?", (idx_row["doc_rowid"],)
                        )
                        index_conn.commit()

        if integrity != "ok":
            results.append(
                {
                    "id": mid,
                    "scope": str(row["scope"]),
                    "status": "INTEGRITY_BLOCKED",
                    "integrity_status": integrity,
                    "body": None,
                }
            )
            continue

        meta, clean_body = parse_vault_markdown(file_path)
        taint_flags = json.loads(str(row["taint_flags_json"] or "[]"))
        state_conn.execute(
            "UPDATE memory_state SET access_count = access_count + 1, last_accessed_at = ? WHERE id = ?",
            (now_ts, mid),
        )
        doc: dict[str, Any] = {
            "id": mid,
            "scope": str(row["scope"]),
            "kind": str(row["kind"]),
            "status": str(row["status"]),
            "trust_level": str(row["trust_level"]),
            "taint_flags": taint_flags,
            "integrity_status": "ok",
            "summary": str(row["summary"]),
            "metadata": meta,
            "body": escape_context_tags(clean_body),
        }
        if str(row["kind"]) == "decision":
            decision = parse_decision_json(
                meta.get("decision") or row["decision_json"]
            )
            if decision:
                doc["decision"] = decision
        results.append(doc)
    return results


def search_archive(
    index_conn: sqlite3.Connection,
    *,
    query: str,
    allowed_scopes: set[str],
    include_superseded: bool = True,
    limit: int = 5,
    state_conn: Optional[sqlite3.Connection] = None,
    include_untrusted: bool = False,
) -> list[dict[str, Any]]:
    """보관/대체 이력 전용 텍스트 검색 (active 색인과 완전 격리, 한글 summary_tokens 2-gram 지원).

    state_conn이 주어지면 기본적으로 untrusted/tainted 기억을 제외한다(include_untrusted=True로 허용).
    """
    if not allowed_scopes:
        return []
    q_tokens = _build_fts_match_query(query)
    if not q_tokens:
        return []

    scopes_list = sorted(allowed_scopes)
    scope_ph = ",".join("?" for _ in scopes_list)
    statuses = ("archived", "expired", "superseded") if include_superseded else ("archived", "expired")
    status_ph = ",".join("?" for _ in statuses)
    untrusted_ids: set[str] = set()
    if state_conn is not None and not include_untrusted:
        rows = state_conn.execute(
            f"""
            SELECT id FROM memory_state
            WHERE scope IN ({scope_ph})
              AND (trust_level = 'external_untrusted'
                   OR (taint_flags_json IS NOT NULL
                       AND TRIM(taint_flags_json) NOT IN ('[]', '', 'null')))
            """,
            tuple(scopes_list),
        ).fetchall()
        untrusted_ids = {str(r["id"]) for r in rows}
    untrusted_clause = ""
    params: list[Any] = [q_tokens, *scopes_list, *statuses]
    if untrusted_ids:
        u_ids = sorted(untrusted_ids)
        u_ph = ",".join("?" for _ in u_ids)
        untrusted_clause = f" AND d.id NOT IN ({u_ph})"
        params.extend(u_ids)

    rows = index_conn.execute(
        f"""
        SELECT d.id, d.scope, d.status, d.summary, d.event_time
        FROM archive_fts f
        JOIN archive_docs d ON d.doc_rowid = f.rowid
        WHERE archive_fts MATCH ?
          AND d.scope IN ({scope_ph})
          AND d.status IN ({status_ph})
          {untrusted_clause}
        ORDER BY bm25(archive_fts)
        LIMIT ?
        """,
        (*params, limit),
    ).fetchall()
    out: list[dict[str, Any]] = []
    for rank, r in enumerate(rows, start=1):
        item = dict(r)
        # Active recall exposes a positive, higher-is-better RRF score. Archive is
        # FTS-only, so expose the same contract using rank (never a missing/0.0 field).
        item["score"] = round(1.0 / (RRF_K + rank), 6)
        out.append(item)
    return out


def _extract_distinctive_tokens(text: str) -> list[str]:
    # I8: 첫 줄만 보면 멀티라인 remember의 충돌을 놓치므로 전체 텍스트 토큰을 사용한다
    raw_tokens = tokenize_ko_en(text).split()
    return list(
        dict.fromkeys(
            t for t in raw_tokens if len(t) >= 2 and t not in _CONFLICT_STOP_TOKENS
        )
    )


_CONFLICT_GENERIC_WORDS = frozenset(
    {
        # 도메인/역할 일반명사: 이 단어 하나만 겹치는 독립 주제를 충돌로 오판하지 않는다.
        "백엔드", "프론트엔드", "풀스택", "개발", "개발자", "엔지니어", "디자이너",
        "마케터", "매니저", "기술", "스택", "기술스택", "업무", "프로젝트", "회사",
        "팀", "사용자", "서비스", "시스템", "플랫폼", "기능", "구조", "정책",
        # 서술/일반 동사 어간
        "사용", "이용", "유지", "대신", "위한", "통한", "관한", "대한", "기반",
        "그대로", "포함", "진행", "완료", "예정", "가능", "필요", "모든", "각각",
    }
)
_KO_WORD_SUFFIXES = (
    "에서는", "으로는", "이라고", "이지만", "입니다", "이에요", "에서", "으로", "까지",
    "부터", "보다", "처럼", "같이", "한테", "에게", "라고", "이고", "이며", "이다", "예요",
    "은", "는", "이", "가", "을", "를", "의", "에", "와", "과", "도", "만", "로", "요",
    "한다", "하다", "했다", "했어", "합니다", "된다", "되어", "해서", "하면", "하는", "할", "해",
)


def _conflict_terms(text: str) -> set[str]:
    """충돌 감지용 단어 단위 토큰(조사/어미 제거 + 범용어 제외).

    FTS 색인은 한글 2-gram을 쓰지만, 충돌 판정은 단어 단위 중첩으로 계산해 공통 도메인
    명사 하나(예: '백엔드')만 겹치는 독립 주제의 오탐을 줄인다.
    """
    import re as _re

    out: set[str] = set()
    for raw_word in _re.findall(r"[0-9A-Za-z가-힣]+", str(text or "").lower()):
        word = raw_word
        if any("\uac00" <= ch <= "\ud7a3" for ch in word):
            for _ in range(2):
                stripped = False
                for suffix in _KO_WORD_SUFFIXES:
                    if len(word) > len(suffix) and word.endswith(suffix):
                        word = word[: -len(suffix)]
                        stripped = True
                        break
                if not stripped:
                    break
        if len(word) < 2:
            continue
        if word.isdigit():
            continue
        if word in _CONFLICT_STOP_TOKENS or word in _CONFLICT_GENERIC_WORDS:
            continue
        out.add(word)
    return out


def _is_conflict_overlap(q_terms: set[str], c_terms: set[str]) -> tuple[bool, float, int]:
    """단어 중첩 기반 충돌 판정. 실제 동일 주제 정정은 유지하고 단일 일반명사 오탐을 막는다."""
    shared = q_terms & c_terms
    if not shared:
        return False, 0.0, 0
    min_len = min(len(q_terms), len(c_terms))
    overlap_ratio = len(shared) / max(1, min_len)
    if len(shared) >= 2 and overlap_ratio >= 0.34:
        return True, overlap_ratio, len(shared)
    if len(shared) == 1:
        term = next(iter(shared))
        # 단일 토큰은 '데이터베이스', 'PostgreSQL'처럼 식별력 있는 긴 토큰일 때만 인정
        if len(term) >= 4 or (term.isascii() and len(term) >= 3):
            if overlap_ratio >= 0.2:
                return True, overlap_ratio, 1
    return False, overlap_ratio, len(shared)


def find_conflict_candidates(
    index_conn: sqlite3.Connection,
    *,
    content: str,
    allowed_scopes: set[str],
    limit: int = 3,
    state_conn: Optional[sqlite3.Connection] = None,
    include_untrusted: bool = False,
) -> list[dict[str, Any]]:
    """remember() 동기 충돌 감지: 단어 단위 핵심 토큰 중첩으로 판정한다.

    FTS(2-gram)는 후보 검색에만 쓰고, 충돌 여부는 조사/어미·범용 도메인명사를 제거한
    단어 토큰 중첩으로 계산해 독립 주제 오탐을 줄이며 동일 주제 정정은 유지한다.
    """
    if not allowed_scopes:
        return []
    q_terms = _conflict_terms(content)
    if not q_terms:
        return []
    unique_tokens = _extract_distinctive_tokens(content)[:30]
    if not unique_tokens:
        return []

    or_query = " OR ".join(f'"{t}"' for t in unique_tokens)
    scopes_list = sorted(allowed_scopes)
    scope_ph = ",".join("?" for _ in scopes_list)

    rows = index_conn.execute(
        f"""
        SELECT m.id, m.scope, m.summary, m.summary_tokens, bm25(active_fts) AS rank_score
        FROM active_fts f
        JOIN active_memories m ON m.doc_rowid = f.rowid
        WHERE active_fts MATCH ?
          AND m.scope IN ({scope_ph})
          AND m.is_stale = 0
        ORDER BY rank_score
        LIMIT 20
        """,
        (or_query, *scopes_list),
    ).fetchall()

    matched: list[tuple[float, int, dict[str, Any]]] = []
    untrusted_ids: set[str] = set()
    if state_conn is not None and not include_untrusted:
        untrusted_ids = untrusted_ids_for_scopes(state_conn, allowed_scopes)
    for r in rows:
        if str(r["id"]) in untrusted_ids:
            continue
        c_terms = _conflict_terms(str(r["summary"] or ""))
        if not c_terms:
            continue
        is_conflict, overlap_ratio, shared_count = _is_conflict_overlap(q_terms, c_terms)
        if is_conflict:
            matched.append(
                (
                    overlap_ratio,
                    shared_count,
                    {"id": str(r["id"]), "scope": str(r["scope"]), "summary": str(r["summary"])},
                )
            )

    matched.sort(key=lambda x: (x[0], x[1]), reverse=True)
    return [item for _, _, item in matched[:limit]]
