<!-- Generated from MemBridge_Ch4_Retrieval_Embeddings_Graph_and_GC_v0.11.docx (Ch.4 v0.11). Do not edit by hand; edit the docx source and re-export. -->

# MemBridge Ch.4 — 하이브리드 검색, 선택형 임베딩, 그래프 및 GC (v0.11)

문서 버전: Ch.4 v0.11 (임베딩 지문·reindex)

상위 문서: MemBridge_Design_Doc_v0.14

작성일: 2026-12-23

관련 모듈: src/membridge/retrieval/{search.py, embeddings.py}, src/membridge/config.py, src/membridge/daemon/server.py

## 1. 2단계 Pull 검색 아키텍처

에이전트 컨텍스트 윈도우 낭비와 오염 확산을 막기 위해, 검색은 요약 목록만 반환하는 1단계(recall_index)와 선택된 ID의 순수 본문만 읽는 2단계(get_memory)로 분리한다.

```text
[1단계: recall_index(query, allowed_scopes, kinds, limit)]
  -> (선택) active_vec: 허용 스코프별 WHERE v.scope = ? 분할 KNN 조회 (각 k=30, 병합 후 상위 30)
  -> (필수) active_fts: 2-gram 전처리 AND 쿼리 (scope IN (...), is_stale=0, bm25 정렬 상위 30)
  -> 순수 RRF 결합: score = 1/(60 + rank_vec) + 1/(60 + rank_fts)
  -> state.db 조인 필터(status='active' AND integrity_status='ok')
  -> 동점 처리: (rrf DESC, pinned DESC, importance DESC, last_confirmed_at DESC)
  -> 각 결과에 최신 active로 해석된 contradicts 최대 2개(conflict_with) 동반 반환

[2단계: get_memory(ids, allowed_scopes)]
  -> 스코프 권한 검사 (불일치 시 ScopeForbiddenError)
  -> 실시간 SHA-256 검증 (변조/누락 감지 시 즉시 색인 제거 + INTEGRITY_BLOCKED)
  -> parse_vault_markdown()으로 frontmatter 분리 (순수 본문 + metadata 딕셔너리 반환)
  -> 본문 내 [membridge_context] 태그 이스케이프
  -> access_count + 1, last_accessed_at 갱신
```

v0.5: recall_index의 state.db 필터는 status='active' AND integrity_status='ok'에 더해 valid_until이 현재 시각보다 과거인 항목을 즉시 제외한다(GC 이전에도 만료 기억이 노출되지 않음).

## 2. 선택형 임베딩 제공자 (EmbeddingProvider, v0.3 신규)

에이전트 LLM(Claude Code 등)과 MemBridge 내부 검색용 임베딩 모델은 서로 달라도 무방하다. 외부 SDK 의존성 없이 Python 표준 라이브러리(urllib.request, struct)만으로 4가지 제공자를 지원하며, API 장애나 키 미설정 시 None을 반환해 트랜잭션 커밋을 차단하지 않는다(FTS5 단독 그레이스풀 폴백).

| provider | 기본 엔드포인트 / 모델 예시 | 인증 / 특징 |
|---|---|---|
| none (기본값) | 비활성 (NoOpEmbeddingProvider) | 한글 2-gram FTS5 단독 검색, 외부 의존성 0개 (Lite 모드 권장 기본값) |
| ollama (로컬) | http://127.0.0.1:11434/api/embed / 예: bge-m3 | 무료·오프라인·데이터 외부 미전송 (embeddings/embedding 응답 키 모두 파싱) |
| openai | https://api.openai.com/v1/embeddings / 예: text-embedding-3-small | OPENAI_API_KEY (config api_key_env로 변경 가능), dimensions 파라미터 전달 |
| gemini | https://generativelanguage.googleapis.com/v1beta/models/<id>:embedContent / 예: gemini-embedding-001 | GEMINI_API_KEY (x-goog-api-key 헤더), outputDimensionality 파라미터 전달 |

직렬화 및 모델 교체 유의사항: 모든 벡터는 struct.pack("<Nf", *values)로 little-endian float32 바이트화되어 sqlite-vec vec0 테이블에 적재된다. 서로 다른 임베딩 모델은 벡터 공간이 호환되지 않으므로, 모델·차원 변경 시에는 index.db를 블루-그린 전체 재색인해야 한다(전용 membridge reindex CLI는 Phase 2 로드맵 항목). rebuild-state와 purge 블루-그린 재색인 모두 config.yaml의 embedding 설정을 따르고, sqlite-vec 로드 시 제공자로 벡터를 재계산한다.

## 3. 보조 검색 및 그래프 최신 체인 해석

### 3.1 contradicts 엣지 계보 추적

기억 A와 B 사이에 contradicts 엣지가 있을 때 A가 A'로 정정(SUPERSEDE)되더라도 모순 관계가 조용히 사라지지 않도록, _find_active_contradictions()는 다음 절차를 수행한다.

대상 기억 A'에서 supersedes 역방향 체인을 BFS로 탐색해 과거 조상 계보(lineage = {A', A, ...})를 수집한다.

memory_edges에서 relation = 'contradicts'이고 양 끝 중 하나가 계보에 속하는 엣지를 찾는다.

반대편 노드 B를 resolve_latest_active_id()로 최신 active & ok 원자 B'로 해석하고, 현재 세션의 allowed_scopes에 속한 경우에만 최대 2개까지 conflict_with 필드에 담아 반환한다.

### 3.2 아카이브 격리 검색 및 충돌 후보 OR 검색

search_archive: archive_docs·archive_fts만 조회한다. archive_fts는 summary_tokens(2-gram)와 body_tokens 컬럼을 사용하며, include_superseded=True일 때는 (archived, expired, superseded), False일 때는 (archived, expired)만 필터링한다. 요약에만 한글이 있는 보관 기억도 2-gram 토큰으로 매칭된다.

find_conflict_candidates: remember() 호출 시 전체 텍스트에서 2-gram/영문 토큰(길이 2 이상)을 추출하고 범용 서술어·기능어(사용, 한다, 설정, 방식, 적용 등)를 불용어로 제거한 뒤 최대 20개 토큰의 OR 쿼리로 후보를 조회한다. 후보별 summary_tokens와의 중첩으로 정밀 판정한다: 공유 토큰 2개 이상 AND min(|Q|,|C|) 대비 >= 34%, 또는 토큰 수가 2 이하일 때 공유 1개 이상 AND >= 50%. 조건 충족 시 needs_revise를 반환하고, 독립 사실이면 MCP remember(force=True)로 우회한다. 정규화 텍스트가 기존 요약과 완전히 동일한 후보는 충돌이 아니라 NOOP 후보로 취급해 제외한다(멀티라인 입력도 전체 토큰으로 감지).

## 4. 핵심 기억 보호형 GC 및 config.yaml 연동 (v0.3 완성)

config/default.yaml(패키지 내장) → ~/.membridge/config.yaml → 명시적 설정 파일의 3단 병합 로더(load_config(), PyYAML 미설치 시 2단계 중첩 경량 파서 폴백)가 구현되어 GC·프로필·임베딩·IPC 설정이 실제 런타임에 연결되었다. rebuild-state도 동일한 config embedding 설정을 사용해 index.db를 재생성하고 벡터를 재계산한다.

| GC 단계 | 조건 및 기본 임계값 | 동작 |
|---|---|---|
| 1. 만료 처리 | status='active' AND valid_until < now_epoch | retire_memory(target_status='expired') 즉시 실행 |
| 2. 하드 상한 정렬 | global/user 500건, project/* 1,000건 초과 (pinned=0 대상) | COALESCE(last_accessed_at, last_confirmed_at, created_at) ASC 오래된 순 정렬 (v0.3에서 access_count/last_accessed_at 및 confirm_count/last_confirmed_at 갱신 연결 완료) |
| 3. 핵심 기억 보호 | importance >= 0.8 OR 활성 depends_on 엣지의 target 노드 | 자동 보관 제외하고 pending_revisions(tier='batch_digest', action='ARCHIVE')로 이관 (revise 시 incoming depends_on 승계로 보호 유지) |
| 4. 실행 트리거 | gc.interval_seconds = 300 | 데몬 기동 시 1회 + 백그라운드 300초 주기 실행 + membridge gc / membridge-lite gc 수동 실행 |

## 5. Phase 2+ 확장 항목 (Dream / Synthesis / MOC 페이지네이션)

Synthesis 자동 재합성: 현재 synthesis_sources 테이블과 is_stale = 1 전파 로직은 구현 완료. 실제 LLM 재합성 워커는 Phase 2에서 추가한다.

MOC 페이지네이션 조회 API: memory_moc 매핑 테이블은 활성화됨. 20개 단위 전용 조회 MCP 도구는 Phase 2에서 확장한다.

임베딩 모델 교체 전용 재색인(reindex): rebuild-state는 config embedding 설정을 따르지만, 기존 index.db의 index_meta.embedding_model_id / embedding_dim 불일치를 자동 감지해 블루-그린 재색인하는 전용 CLI는 추가 예정이다.

v0.6 GC 정책: active_limit은 소프트 상한이다. pinned는 상한 계산에서 제외(pinned=0 대상만 계산)되고, importance>=0.8 또는 활성 depends_on target인 보호 항목은 자동 archive 대신 pending ARCHIVE로 이관되며 overflow에서 차감하지 않는다. GC 결과는 over_limit_protected(보호 항목 때문에 남은 초과 활성 수)를 반환한다.

v0.7 GC 정책: overflow가 있으면 일반 항목(pinned=0, importance<threshold, depends_on 타깃 아님)을 오래된 순으로 필요한 수만큼만 자동 archive하고, 그래도 남는 초과분만 보호 항목을 pending ARCHIVE(batch_digest)로 큐잉한다. 동일 타깃에 이미 pending ARCHIVE가 있으면 재큐잉하지 않고 skipped_pending_protected_ids로 보고하며, over_limit_protected는 보호 항목 때문에 남은 초과 활성 수를 반환한다.

v0.8 보강: 스냅샷이 access_count·last_accessed_at을 보존하므로 복구 후 GC last_touch 정렬(last_accessed_at→last_confirmed_at→created_at)이 유지된다.

v0.9 보강: profile_changes 이력은 최근 1000행으로 제한되어 스냅샷·복구 크기가 무한히 증가하지 않는다.

v0.11 보강: index_meta 지문(model_id/dim/provider)이 현재 설정과 다르면 meta.reindex_required·verify·부팅 리포트가 true를 반환한다. `membridge reindex [--dry-run]`은 active+archive를 새 임시 인덱스에 재구축해 원자적으로 교체하며, 임베딩이 하나라도 실패하면 기존 인덱스를 유지하고 EMBEDDING_FAILED를 반환한다. provider가 none이면 skipped, sqlite-vec가 없으면 SQLITE_VEC_UNAVAILABLE.
