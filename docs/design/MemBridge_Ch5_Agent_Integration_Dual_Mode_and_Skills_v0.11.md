<!-- Generated from MemBridge_Ch5_Agent_Integration_Dual_Mode_and_Skills_v0.11.docx (Ch.5 v0.11). Do not edit by hand; edit the docx source and re-export. -->

# MemBridge Ch.5 — 에이전트 연동, Full/Lite 듀얼 아키텍처 및 스킬 규격 (v0.11)

문서 버전: Ch.5 v0.11 (도구 10종, 운영 meta, 스킬 갱신)

상위 문서: MemBridge_Design_Doc_v0.14

작성일: 2026-12-23

관련 모듈: src/membridge/mcp/{adapter.py, stdio_server.py}, src/membridge/lite/cli.py, src/membridge/daemon/profile_renderer.py, skills/membridge-{full,lite}/SKILL.md

## 1. Full / Lite 듀얼 아키텍처

코드 중복과 유지보수 분기를 피하기 위해 공통 코어(3분리 스토리지, 한글 2-gram FTS5, Pre-WAL 마스킹, 선택형 임베딩, 멱등 트랜잭션 엔진)를 100% 공유하고, 실행 인터페이스와 에이전트 행동 매뉴얼(SKILL.md)만 Full과 Lite 두 갈래로 제공한다.

| 비교 항목 | Full 모드 (membridge-full) | Lite 모드 (membridge-lite) |
|---|---|---|
| 프로세스 토폴로지 | 에이전트 → membridge-mcp(stdio) → 로컬 membridged 데몬(UDS / TCP+토큰) | 에이전트 → 셸 membridge-lite CLI 단발성 직접 실행 (데몬 없음) |
| Python 의존성 | pip install -e ".[full]" (mcp, pyyaml, python-ulid, sqlite-vec) | 외부 의존성 0개 (표준 라이브러리만으로 설치·실행) |
| 동시성 및 보안 격리 | 단일 작성자 직렬화, 연결별 스코프 강제, taint/turn-end 판정, admin.token 분리 승인 | SQLite busy_timeout=5000 기반 1인·단일 에이전트 전제 (강제 승인 분리 없음) |
| 공통 코어 기능 | 3분리 스토리지, 한글 2-gram 검색, Pre-WAL 시크릿 마스킹, 선택형 임베딩, needs_revise 충돌 감지, supersedes 계보, verify, purge, gc, CORE_PROFILE.md |  |
| 동봉 스킬 | skills/membridge-full/SKILL.md | skills/membridge-lite/SKILL.md |

## 2. 연결 단위 스코프 바인딩 및 CORE_PROFILE.md

BoundSession 격리: MCP 어댑터 기동 시 bind_session(project_id, agent_id, supports_turn_hooks)로 허용 스코프를 {"global/user", "project/<id>", "agent/<id>"}로 고정한다. 모든 ID 기반 조회·정정·폐기 요청에서 데몬이 스코프를 검증해 타 프로젝트 접근을 403 ScopeForbiddenError로 차단한다.

프로필 경로 격리: ~/.membridge/profiles/<project_slug>/CORE_PROFILE.md에 원자적 교체로 렌더링하여 개인 기억이 팀 Git 저장소로 유출되는 것을 방지한다. CORE_PROFILE.md는 set_pinned, bind_session, verify_vault, GC, flush_wal, approve, purge, quarantine import 후 영향받는 스코프에 대해 자동 재렌더된다(refresh_profiles, bind_session 응답에 profile_path 포함).

분할 토큰 예산(보수적 추정: 문자 2.5자당 ~1토큰): 전역 핀 250 / 프로젝트 핀 400 / 프로젝트 스냅샷(MOC 우선 상위 10건) 400. config.profile.total_token_budget(기본 1200)이 주어지면 고정 헤더·핀 사용량을 제외한 잔여 예산으로 스냅샷 예산을 추가 제한해 전체 프로필이 총 예산을 넘지 않는다.

알림 배너: 변조/누락 파일(INTEGRITY_ALERT), 미등록 격리 파일(QUARANTINE_ALERT), 승인 대기 건수(PENDING_REVISIONS)를 자동 표시한다.

세션 중 버전 동기화: 모든 MCP 응답의 meta에 current_profile_version, changed_pinned_ids(여전히 핀된 활성 ID), removed_pinned_ids(unpin/purge 등으로 프로필에서 빠진 ID), session_tainted를 포함한다. daemon_meta.profile_version 초기값은 '0'이며 첫 핀 변경 시 1로 증가한다. v0.8: 변경 목록은 응답 전달 시점에 ack되어 세션의 last_seen_profile_version을 전진시키므로 같은 변경이 반복 노출되지 않는다. list_pending과 remember(flush=True)의 결과 배열은 세션 스코프로 필터된다.

## 3. Full 모드 MCP 도구 명세 (총 10종, stdio_server.py)

| 도구명 | 주요 인자 | 동작 및 반환 계약 |
|---|---|---|
| recall_index | query, kinds?, limit=10 | 스코프 사전 필터 RRF 검색 + conflict_with(최대 2개) + meta(오염 기억 포함 시 세션 자동 오염) |
| get_memory | ids[] | 실시간 SHA-256 검증 + frontmatter 제외 순수 본문 + 접근 통계 갱신 + trust_level/taint_flags 반환(외부·오염 기억 로드 시 세션 자동 오염) |
| remember | content, event_time?, valid_until?, force=False, flush=False, edges=[], scope? | 정밀 FTS 충돌 감지 시 needs_revise(force로 우회, 완전 동일 문장은 NOOP 경로), 비중복 시 WAL 적재(queued, edges 포함). flush=True면 즉시 소비 후 status·committed_ids와 함께 my_status/my_memory_id/my_revision_id 반환(배열은 세션 스코프 필터). scope 인자로 허용 스코프(global/user 등) 지정 가능(기본 project) |
| revise_memory | request_id, target_id, new_summary, new_body, reason, valid_until?, edges=[] | 훅 지원 시 staged_until_turn_end, 미지원 시 queued_batch_digest(오염 세션은 queued_hard_hitl). 입력은 Pre-WAL 마스킹 후 masked_kinds 반환 |
| retire_memory | request_id, target_id, reason, target_status='archived' | 훅 지원 시 보류, 미지원 시 queued_batch_digest(오염 세션은 queued_hard_hitl, reason 마스킹·masked_kinds) |
| finalize_turn | tainted=False, user_utterance?, user_event_id? | (v0.3 정식 노출) --supports-turn-hooks 세션의 보류 변이 확정/격리(trusted host 런타임이 호출, tainted=True면 세션 오염) |
| list_pending | tier?, limit=20 | 세션 allowed_scopes로 필터된 읽기 전용 승인 대기 목록 조회 |
| search_archive | query, include_superseded=True, limit=5 | 보관/대체 이력 격리 검색 |
| list_judge_queue | limit=10 | host Judge 모드에서 판정 대기 중인 WAL 레코드를 세션 allowed_scopes로 필터해 반환 (event_id, record) |
| submit_judgments | items=[{event_id, candidates}] | 에이전트가 판단한 ADD/NOOP/DEFER 후보를 검증·적용(이벤트 최대 20, 후보 최대 5). 스코프 위반은 FORBIDDEN_SCOPE, 잘못된 후보는 invalid_payload. 원본 WAL edges만 사용 |

## 4. Lite CLI (membridge-lite) 및 관리자 CLI (membridge)

```text
# Lite CLI (모든 출력 JSON, 종료 코드: 0 성공 / 2 APPROVE_TOKEN_REQUIRED / 3 FORBIDDEN_SCOPE / 4 CONFLICT / 5 DAEMON_RUNNING / 6 DB_BUSY)
membridge-lite --project <id> profile
membridge-lite --project <id> recall "<query>" [--limit 10] [--kind atom]
membridge-lite --project <id> get <id1> [id2 ...]
membridge-lite --project <id> remember --summary "..." [--body "..."] [--scope ...] [--force]
membridge-lite --project <id> revise <target_id> --summary "..." --body "..." [--reason "..."]
membridge-lite --project <id> retire <target_id> [--status archived|expired] [--reason "..."]
membridge-lite --project <id> archive "<query>" [--limit 5] [--no-superseded]
membridge-lite --project <id> pin <memory_id> [--unpin]
membridge-lite --project <id> gc | verify | purge <memory_id>
# Lite 동시성/토큰 게이트: 모든 명령이 run/membridged.lock 획득(최대 5초 대기). Full 홈(admin.token 존재)의 purge/pin은 --approve-token 필요
# Admin CLI (Full 모드 운영 및 고위험 승인)
membridge init-token                     # ~/.membridge/admin.token 생성 (0600)
membridge verify | reconcile | flush-wal | gc | rebuild-state
membridge quarantine {list | import <file> --scope <scope> | discard <file>}
membridge --approve-token <TOKEN> {pin | unpin | purge | approve <rev_id> --scope <scope>}
# Admin CLI 종료 코드: 0 성공 / 2 APPROVE_TOKEN_REQUIRED / 5 DAEMON_RUNNING
# 데몬 실행 중 verify/flush-wal/gc는 IPC로 자동 위임(최대 30초)
# pin/unpin/purge/approve/rebuild-state/quarantine import는 데몬 락 보유 시 DAEMON_RUNNING(exit 5)으로 거부
```

v0.7~v0.10 구현 상태: 저장소는 core/membridge(단일 소스) + packages/membridge-full(구현 완료) + packages/membridge-lite(초안) 구조이며 scripts/sync_core.py와 .vendored_core_manifest.json으로 vendoring 복사·--check 검증(고아 검출)을 수행한다. Full은 MCP remember/revise edges, tombstone 사이드카, 이벤트 체크섬·스냅샷 schema 2(strict), GC 소프트 상한, 엣지 원장, 부팅 락 경계, 세션 스코프 격리(list_pending·flush), profile_version 1회 ack, MCP remember scope, 무중단 관리자 RPC, IPC 세션 LRU 상한·stdio 자동 재바인딩, 엣지 스코프 규칙 통일, warnings 전파, 스냅샷 체크섬 능동 검증·schema 1 다운그레이드 거부까지 구현됐다(버전 0.4.0, 테스트 81개). Lite 확장(--edge, membridge-lite reconcile, quarantine 서브커맨드)과 wheel/CI는 남아 있다. v0.11: MCP 도구 10종(list_judge_queue·submit_judgments 추가), 모든 meta에 reindex_required·judge_mode·judge_pending_count 노출, SKILL.md에 host Judge 워크플로·reindex 안내 추가, 버전 0.5.0·테스트 87개.

## 5. 에이전트 스킬 프로토콜 (SKILL.md 2종)

membridge-full/SKILL.md 핵심 지침: Vault 직접 편집 금지, 2단계 Pull 강제, INTEGRITY_BLOCKED 경고, profile_version 상승 시 changed_pinned_ids 재로드(removed_pinned_ids는 제거로 처리), needs_revise 수신 시 revise_memory 전환(독립 사실은 remember force=True, 완전 동일 문장은 NOOP), read-your-writes가 필요하면 flush=True 후 my_status/my_memory_id 확인, 오염 세션 비훅 revise/retire는 hard_hitl 대기, revise/retire의 masked_kinds 확인, conflict_with 사용자 노출, finalize_turn 훅 연동 안내, 승인 우회 금지. v0.8: remember scope 인자와 전달 시점 profile_version ack 동작을 스킬에 반영한다.

membridge-lite/SKILL.md 핵심 지침: 세션 시작 시 profile 조회, recall → get 2단계 흐름, remember 충돌 시 get → revise(또는 독립 사실이면 --force), retire/archive/pin/gc/verify CLI 사용 예시. Lite는 실행 중 데몬이 있으면 DAEMON_RUNNING(exit 5), Full 홈의 purge/pin은 --approve-token이 필요하며 sqlite 오류는 DB_BUSY(exit 6) JSON으로 반환된다.

v0.7 스킬 상태: Full 스킬에 edges 사용법·tainted NOOP edges의 hard_hitl 승인 대기·masked_kinds 안내가 반영됐다. Lite 스킬의 --edge/reconcile/quarantine 사용 예시는 Lite 구현 시까지 보류한다.

## 6. 범용 에이전트 스파이크 게이트 (G1~G5)

Hermes, Claude Code, Codex 등 신규 에이전트 연동 전 5개 실측 항목을 통과해 등급(Tier A/B/C)을 부여한다.

| 게이트 | 검증 항목 | 미충족 시 폴백 |
|---|---|---|
| G1 | MCP stdio 서버 기동 및 10종 도구 스키마 인식 | Lite CLI + SKILL.md 모드 (Tier C) |
| G2 | 세션 시작 시 CORE_PROFILE.md 자동 주입 여부 | 스킬 지침으로 첫 턴 수동 조회 유도 |
| G3 | on_turn_end 훅에서 실제 사용자 발화·event_id 제공 | supports_turn_hooks=False로 batch_digest 적재 (Tier B) |
| G4 | 외부 도구 출력 시 tainted 신호 전파 가능 여부 | 보수적 batch_digest/hard_hitl 승격 + 서버 측 자동 taint(get_memory의 external_untrusted/taint_flags 로드 시 session_tainted=True) |
| G5 | profile_version 상승 감지 및 재로드 동작 확인 | 세션 재시작 시 최신 프로필 반영 |
