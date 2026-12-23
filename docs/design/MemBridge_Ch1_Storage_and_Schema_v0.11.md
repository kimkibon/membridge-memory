<!-- Generated from MemBridge_Ch1_Storage_and_Schema_v0.11.docx (Ch.1 v0.11). Do not edit by hand; edit the docx source and re-export. -->

# MemBridge Ch.1 — 3분리 스토리지 및 단일 스키마 계약 (v0.11)

문서 버전: Ch.1 v0.11 (공개 릴리스 반영: judge_queue schema v4, 임베딩 지문)

상위 문서: MemBridge_Design_Doc_v0.14

작성일: 2026-12-23

관련 모듈: src/membridge/storage/{vault.py, state_db.py, index_db.py, tokenizer.py, recovery.py}, src/membridge/models.py, src/membridge/config.py

## 1. 3분리 스토리지 아키텍처 원칙

MemBridge는 단일 DB 또는 단일 마크다운 폴더에 모든 책임을 몰아넣지 않고, 불변 본문(Vault), 권위 상태 및 권한(state.db), 재생성 가능한 검색 색인(index.db)의 3개 계층으로 저장소를 엄격히 분리한다. 모든 식별자는 ULID 접두사 규약(mem_/moc_/syn_/skl_)을 따르며, DB 내 시각 컬럼은 UTC Unix epoch 정수(INTEGER)로 통일한다. 무의존성 Lite 환경에서 python-ulid가 없으면 26자 UUID hex 폴백을 사용한다(시간 정렬 ULID 아님).

| 계층 | 경로 및 형식 | 정본 데이터(Source of Truth) | 무결성·재생성 특성 |
|---|---|---|---|
| Vault | ~/.membridge/vault/**/*.md | id, logical_id, revision, kind, scope, 시각, supersedes, moc_refs, edges, summary, 본문 | 읽기 전용 감사 뷰(직접 편집 금지), .gitattributes(* -text) LF 고정, 원자적 쓰기 |
| state.db | ~/.membridge/state.db (SQLite WAL) | 상태, 권한(trust_level), 오염 플래그, 핀, 중요도, 접근·확인 통계, 해시, 그래프, 묘비, 대기열, WAL 오프셋 | synchronous=FULL, secure_delete=ON, 유실 시 Vault + state_events.jsonl로 복구 |
| index.db | ~/.membridge/index.db (FTS5 + vec0) | 2-gram 토큰 색인, 임베딩 벡터, 보관/대체 아카이브 FTS 색인 | 완전 재생성 가능, active(status='active' & ok)와 archive 완전 격리, 블루-그린 교체 |

## 2. 홈 디렉터리 구조 및 경로 규약

```text
~/.membridge/
├── config.yaml                          # 사용자 오버라이드 설정 (default.yaml 병합)
├── admin.token                          # 고위험 CLI 승인 토큰 (0600, fail-closed)
├── state.db (+ -wal, -shm)              # 권위 상태 DB (user_version = 2)
├── state_events.jsonl                   # state.db 유실 복구용 경량 이벤트 로그
├── index.db (+ -wal, -shm)              # 검색 색인 DB (FTS5 + 선택적 sqlite-vec)
├── wal/
│   └── stm_queue.jsonl                  # Pre-WAL 정제/마스킹된 단기 입력 큐
├── profiles/
│   └── <project_slug>/CORE_PROFILE.md   # 프로젝트별 격리 프로필 (팀 Git 유출 방지)
├── run/
│   ├── membridged.lock                  # 단일 데몬 배타적 파일 락
│   ├── membridged.sock                  # Unix/macOS 전용 UDS 소켓 (0600)
│   ├── membridged.port                  # Windows/TCP 전용 루프백 포트
│   └── membridged.token                 # Windows/TCP 전용 세션 인증 토큰 (0600)
└── vault/
    ├── .gitattributes                   # "* -text" (OS 간 CRLF 해시 불일치 방지)
    ├── .staging/                        # 원자적 쓰기 임시 파일 영역 (*.tmp)
    ├── _quarantine/                     # state.db 미등록 파일 무삭제 격리소
    ├── atoms/<scope_slug>/YYYY/MM/<mem_id>.md
    ├── mocs/<scope_slug>/moc_<logical_id>_r<rev>.md
    ├── synthesis/<scope_slug>/<syn_id>.md
    └── skills/<scope_slug>/<logical_id>/r<rev>/SKILL.md
```

v0.6 경로 추가: vault/_tombstones/<id>.json — retire(archived/expired) 상태 사이드카. {id, scope, status, reason, content_hash, retired_at, schema_version}을 원자적 쓰기(tmp+fsync+replace)로 기록한다. purged는 사이드카를 만들지 않고 state.db 묘비만 남기며, purge 시 기존 사이드카도 삭제한다.

v0.7 경로 추가: vault/_edges.jsonl — NOOP 부착 등 기존 메모리에 추가된 그래프 엣지 원장(한 줄 JSON: schema_version, source_id, target_id, relation, reason, added_at). rebuild에서 Vault frontmatter에 없는 엣지를 복원하며, purge 시 해당 메모리를 참조하는 줄을 원자적으로 제거한다.

### 2.1 스코프 슬러그 충돌 방지 (v0.3 보강)

단순 정규식 치환만 수행하면 project/a_b, project/a-b, project/a/b가 동일 디렉터리로 충돌할 수 있다. v0.3에서는 앞뒤 슬래시를 제거한 정규화 문자열의 SHA-256 앞 8자리를 서픽스로 부여한다.

```text
def scope_to_slug(scope: str) -> str:
    normalized = scope.strip("/")
    base = re.sub(r"[^0-9A-Za-z._-]+", "_", normalized) or "root"
    digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:8]
    return f"{base}__{digest}"
```

### 2.2 ID 접두사 및 Frontmatter 분리 파싱 계약

kind별 접두사(KIND_PREFIX): atom → mem_, moc → moc_, synthesis → syn_, procedural → skl_ (revise 시에도 원본 kind 접두사를 유지).

logical_id 및 revision: atom과 synthesis는 파일마다 독립 ID를 가지며, moc와 procedural(SKILL.md)은 logical_id를 고정하고 개정마다 revision + 1로 신규 파일을 생성한다.

원자적 쓰기(atomic_write_md): vault/.staging/<name>.<pid>.tmp에 CRLF→LF 정규화 바이트 기록 → flush() → os.fsync() → os.replace() 순서로 교체하고 SHA-256 해시를 반환한다.

Frontmatter 분리(parse_vault_markdown): YAML frontmatter와 순수 Markdown 본문을 분리한다. PyYAML 미설치 환경에서는 JSON 스칼라 기반 경량 파서 폴백을 사용한다. 색인(active_memories, archive_docs)과 조회(get_memory)는 반드시 frontmatter를 제거한 순수 본문만 사용한다.

Frontmatter 항목: schema_version(0.4.3), managed_by, id, logical_id, revision, kind, type, scope, created_at(ISO-8601 UTC), event_time, valid_from, valid_until, supersedes, moc_refs, derived_from, edges, summary. derived_from은 edges 중 relation='derived_from'의 target_id 목록으로 기록된다.

## 3. state.db 권위 스키마 계약 (user_version = 2, 총 12개 테이블)

연결 시 필수 PRAGMA: busy_timeout = 5000, journal_mode = WAL, synchronous = FULL, foreign_keys = ON, secure_delete = ON, check_same_thread = False(Full 모드는 IPC _write_lock으로 쓰기 직렬화).

| 테이블명 | PK / 주요 제약·인덱스 | 역할 |
|---|---|---|
| daemon_meta | PK(key) | 전역 메타데이터. 초기값 profile_version = '0' (첫 핀 변경 시 1로 증가) |
| profile_changes | PK(version AUTOINCREMENT) | pinned 기억 변경 이력. 세션별 changed_pinned_ids 증분 동기화 기준 |
| memory_state | PK(id), idx_state_scope_status, idx_state_logical_rev, idx_state_pinned_status, 부분 인덱스 idx_state_valid_until | 기억 상태 정본 (status, is_stale, trust_level, taint_flags_json, pinned, importance, access_count, confirm_count, content_hash, verified_hash, integrity_status) |
| memory_moc | PK(moc_logical_id, memory_id), FK CASCADE | MOC 논리 ID와 소속 기억 간 다대다 정규화 매핑 (페이지네이션 조회용) |
| memory_edges | PK(source_id, target_id, relation), CHECK 4종 | 방향성 그래프 (supersedes, derived_from, contradicts, depends_on) |
| tombstones | PK(id), CHECK reason 4종 | 폐기·대체·완전 삭제·외부 삭제 이력. 부팅 복구 시 삭제본 재부활 차단 |
| purge_jobs | PK(job_id), stage 4단계 | 중단 재개 가능 연쇄 완전 삭제 상태 머신 (queued → state_cleaned → index_rebuilt → done) |
| synthesis_sources | PK(synthesis_id, source_id), FK CASCADE | 합성 문서의 원본 해시 추적. 원본 변경·폐기 시 is_stale=1 전파 (Phase 2+) |
| wal_offsets | PK(stream_name) | WAL 스트림(stm_queue)별 마지막 event_id 및 바이트 오프셋 저장 |
| wal_commits | PK(idempotency_key), action 8종 | WAL/MCP/CLI 채널별 멱등 커밋·재시도 보호 및 DEFER/NOOP 원장 |
| staged_mutations | PK(request_id), idx_staged_session | 턴 종료 훅 지원 세션의 중간 revise/retire 보류 버퍼 (5분 TTL) |
| pending_revisions | PK(revision_id), UNIQUE(target_id) WHERE pending | Batch Digest / Hard HITL 승인 대기열 (대상별 최대 1건, 14일 TTL, target_hash 검증) |

### 3.1 memory_state CHECK 제약 조건 상세

```text
kind             IN ('atom', 'moc', 'synthesis', 'procedural')
status           IN ('active', 'superseded', 'expired', 'archived', 'draft', 'needs_review')
trust_level      IN ('user_direct', 'user_requested_revision', 'agent_generated', 'external_untrusted')
integrity_status IN ('ok', 'hash_mismatch', 'missing_file', 'parse_error')
importance       BETWEEN 0.0 AND 1.0
is_stale, pinned IN (0, 1)
```

## 4. index.db 색인 스키마 및 한국어 2-gram 토크나이저

활성 기억 색인(active_*)과 보관/대체 이력 색인(archive_*)을 물리적으로 분리하여 과거 폐기·대체 기억이 일반 검색 결과에 섞이는 문제를 구조적으로 차단한다. active_memories에는 status = 'active' AND integrity_status = 'ok'인 행만 적재된다.

```text
-- active_fts (content='active_memories', tokenize='unicode61')
-- 트리거 3종: trg_active_memories_ai / _ad / _au
-- active_vec (sqlite-vec 로드 시에만 생성)
CREATE VIRTUAL TABLE IF NOT EXISTS active_vec USING vec0(
    doc_rowid INTEGER PRIMARY KEY,
    scope TEXT PARTITION KEY,
    embedding FLOAT[<dim>]
);
-- archive_docs(id, scope, status, summary, summary_tokens, body_tokens, event_time)
-- archive_fts (content='archive_docs', tokenize='unicode61', 컬럼: summary_tokens, body_tokens)
-- 트리거 3종: trg_archive_docs_ai / _ad / _au (ON CONFLICT DO UPDATE 시에도 FTS 동기화)
-- schema_version: 0.4.3 (구버전 DB는 connect 시 _migrate_archive_schema_if_needed가 자동 마이그레이션)
```

### 4.1 한국어 2-gram 전처리 (tokenizer.py)

설계 이유: SQLite 내장 FTS5 unicode61 토크나이저는 한국어 조사를 분리하지 못한다. 외부 형태소 분석기(MeCab 등) 의존성을 피하기 위해 경량 정규식 [0-9A-Za-z_]+|[가-힣]+를 사용한다.

규칙: 영문/숫자는 소문자 원형 유지, 한글 2글자 이상 단어는 원형을 넣지 않고 순수 2-gram으로 분해한다. (예: "저장소는" → "저장 장소 소는", 쿼리 "저장소" → "저장 장소"로 조사 결합 문장 매칭 성공. 원형과 2-gram을 병행 적재하면 FTS5 AND 쿼리에서 조사 없는 쿼리가 실패하므로 순수 2-gram으로 통일.)

알려진 한계: 1음절 한글 쿼리(예: "집")는 "집에서"(→ "집에 에서")에 매칭되지 않으며, 한·영·숫자 외 문자(일본어, 한자 등)는 드롭된다. 추후 CJK/1음절 보조 검색이나 임베딩 활성화로 보완한다. 또한 영문은 소문자 원형 토큰 완전 일치만 지원하므로 'postgres'는 'postgresql'에 매칭되지 않는다.

## 5. state_events.jsonl 및 rebuild-state 복구 계약 (v0.7 보강)

Vault frontmatter에는 의도적으로 가변 메타데이터(importance, trust_level, pinned, taint_flags)를 기록하지 않는다(조회·핀 변경 시 원본 파일 재작성 방지). 대신 핵심 상태 전이마다 본문·시크릿을 제외한 경량 JSONL 이벤트 로그(state_events.jsonl)에 fsync 기록한다.

| event_type | 기록 필드 (fields) | rebuild-state 재생 동작 |
|---|---|---|
| CREATE | scope, status, trust_level, importance, taint_flags | trust_level, importance, taint_flags_json 복원 |
| SUPERSEDE | old_id, scope, trust_level, importance, pinned, taint_flags, profile_version(옵션) | 구 ID를 superseded로 전이하고 신규 ID 메타·pinned·profile_version 복원 |
| STATUS_CHANGE | status(archived/expired), reason, profile_version(옵션) | 상태 전이 및 tombstones(reason='retired') 재삽입 |
| PIN_CHANGE | pinned(0/1), profile_version | pinned 갱신 및 profile_changes 로그 삽입 |
| PURGE | job_id, purged_artifacts, scope, profile_version(옵션) | memory_state/edges 삭제 및 tombstones(reason='purged', scope 포함) 유지 |

복구 완료 시 state.rebuild.db와 index.rebuild.db를 블루-그린 os.replace로 교체하며, profile_version은 MAX(profile_changes.version)과 이벤트 로그의 최대 profile_version 중 큰 값으로 복원해 클라이언트의 증분 핀 동기화 단절을 막는다. profile_changes 행은 이벤트의 profile_version 번호를 그대로 보존해 복원한다(번호 재사용/누락 방지).

재색인 규칙(v0.4): rebuild는 config.yaml의 embedding.model_id/dim을 사용해 index.db를 생성하고, sqlite-vec가 로드되면 임베딩 제공자로 벡터를 재계산한다. Vault 스캔에서 supersedes 대상으로 등장한 ID는 스캔 순서와 무관하게 전역으로 superseded 처리해 이전 리비전이 active로 부활하지 않는다.

알려진 한계: state_events.jsonl은 state.db 커밋 이후 fsync되므로 커밋 직후 크래시 시 importance/trust_level은 기본값으로 복원될 수 있다. supersedes 체인이 purge로 끊긴 경우 이벤트 로그 없이 Vault만으로는 이전 리비전의 superseded 상태를 복원할 수 없다.

손상 이벤트 처리(v0.5): state_events.jsonl의 파싱 불가/비객체 줄은 건너뛰고 events_skipped로 집계해 한 줄 손상으로 전체 rebuild가 중단되지 않는다.

이벤트 체크섬(v0.6): append_state_event는 각 줄에 checksum=sha256(canonical_json(record without checksum))을 기록하고, 복구 시 체크섬이 있는 줄은 검증해 불일치·파싱 불가 줄을 건너뛰고 events_skipped로 집계한다. 체크섬 없는 구버전 줄은 레거시로 수용한다. 복구 리포트에는 events_checksum_failed(불일치 수)와 events_legacy_lines(체크섬 없는 구버전 줄 수)도 포함한다. v0.8: 스냅샷이 존재하는 홈의 현재 이벤트 파일에서 체크섬 키가 없는 줄은 다운그레이드 우회로 간주해 events_checksum_failed로 skip한다(아카이브 폴백의 레거시 줄은 계속 수용).

스냅샷·로테이션(v0.6): state_snapshot.json(profile_version, memories{id:{status, trust_level, importance, pinned, taint_flags}}, tombstones[])을 데몬 부팅·주기 루프와 Lite reconcile/rebuild 시 생성한다. 이벤트가 1000줄을 초과하면 스냅샷을 먼저 원자적으로 기록한 뒤 state_events.jsonl을 state_events.<epoch>.jsonl로 로테이션하고 새 파일을 시작한다(아카이브 보존). v0.7 운영 정책: 이벤트가 0줄이면 부팅 시에도 아카이브 파일을 만들지 않고 스냅샷만 갱신한다. 아카이브(state_events.<epoch>.jsonl)는 무기한 보존하며 별도 자동 삭제는 하지 않는다. v0.8: 스냅샷 memories에 access_count·last_accessed_at을, 별도 synthesis_sources 배열을 포함해 복구 후 GC last_touch 정렬과 synthesis stale 추적을 보존한다.

재구성 순서(v0.7): rebuild-state는 ① Vault 스캔(헤더 파싱·해시) → ② state_snapshot.json 적용(있으면) → ③ tombstone 사이드카 적용(archived/expired 확정, tombstones 재삽입) → ④ vault/_edges.jsonl 원장 적용 → ⑤ 이벤트 재생 순으로 복원한다. 스냅샷이 없거나 손상돼 적용되지 않으면 state_events.<epoch>.jsonl 아카이브를 시간순으로 먼저 재생하고 현재 state_events.jsonl을 이어서 재생하는 폴백을 사용한다(리포트에 snapshot_corrupt, events_files_replayed 포함). 이벤트 재생 후 purge된 타깃/소스가 존재하지 않는 dangling edge를 정리한다. purge 완료 시 스냅샷을 즉시 갱신한다.

v0.9 보강: state_snapshot.json은 schema_version '2'와 sha256 checksum을 기록하며 verify_snapshot()이 파싱/체크섬을 능동 검증한다(verify_vault 결과의 snapshot.ok로 노출, 불일치 시 snapshot_corrupt로 폴백 복구). profile_changes는 최근 1000행(PROFILE_CHANGES_MAX_ROWS)만 유지·스냅샷에 포함한다. 부팅과 purge는 스냅샷만 갱신(rotate=False)하고, 이벤트 아카이브 로테이션은 1000줄 임계 또는 rebuild에서만 수행한다.

v0.10 보강(3차 점검): verify_snapshot()은 schema_version '1'(체크섬 없음)을 LEGACY_UNVERIFIED_SCHEMA로 ok=false 처리하고, rebuild_state_from_vault_and_events()도 schema 2 체크섬이 유효한 스냅샷만 수용한다. schema 1로 낮춰 체크섬을 제거하는 다운그레이드 우회는 snapshot_corrupt로 처리되어 아카이브 이벤트 폴백으로 복구된다.

v0.11 보강: state schema v4는 host Judge 대기열 judge_queue(event_id, record_json, enqueued_at)를 추가한다. index_meta의 embedding_model_id/embedding_dim/embedding_provider는 기존 인덱스에서 덮어쓰지 않고 보존해 reindex_required 감지에 사용한다.
