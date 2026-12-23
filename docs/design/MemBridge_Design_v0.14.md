<!-- Generated from MemBridge_Design_Doc_v0.14.docx (Master v0.14). Do not edit by hand; edit the docx source and re-export. -->

# MemBridge 통합 아키텍처 마스터 설계서 v0.14

문서 상태: Master v0.14 (Ch.1~Ch.5 v0.11 + 공개 릴리스 준비: Judge 3모드, reindex·임베딩 지문, wheel/CI/Release, 버전 0.5.0. 테스트 87개)

작성일: 2026-12-23

목표: 에이전트 비종속적(Hermes, Claude Code, Cursor, OpenAI Agents 등 범용), 로컬 전용·크로스플랫폼 장기 기억 프레임워크 구축

## 1. v0.13 대비 주요 변경 요약 (공개 릴리스·Judge·reindex)

Judge 3모드: heuristic(기본) / host(MCP list_judge_queue·submit_judgments로 에이전트가 직접 판정, state schema v4 judge_queue) / openai_compatible(호환 API, 일일 토큰 예산·타임아웃·재시도·휴리스틱 폴백, 마스킹 후 전송).

임베딩 지문·reindex: index_meta에 embedding model/dim/provider를 보존하고 설정과 불일치하면 meta.reindex_required·verify·부팅 리포트로 알린다. `membridge reindex [--dry-run]`은 블루-그린으로 전체 인덱스를 재구축하며 임베딩 실패 시 기존 인덱스를 유지한다.

배포·문서화: 버전 0.5.0, MIT LICENSE, GitHub Actions CI(다중 OS·Python, vendoring 검증, Full/Lite 테스트, wheel 빌드 및 격리 venv 스모크 설치)와 태그 푸시 시 GitHub Release 첨부 워크플로, wheel에 SKILL.md/LICENSE 포함, README/ARCHITECTURE 전면 갱신.

MCP·스킬 확장: 도구 10종(judge 2종 추가), 모든 응답 meta에 reindex_required·judge_mode·judge_pending_count 노출, SKILL.md에 host Judge 워크플로와 reindex 안내 추가.

검증·남은 작업: 단위 테스트 87개(1 skip; pyyaml/sqlite-vec/mcp 설치 환경에서도 통과 확인). 남은 것은 Lite 재설계(--edge, reconcile, quarantine), git.auto_commit_on_session_end 실행기, 이벤트 아카이브 정리 정책, PyPI 정식 배포(선택)다.

## 2. 전체 시스템 토폴로지

```text
[Full 모드 — 다중 에이전트 / 보안 격리]
  에이전트 + skills/membridge-full/SKILL.md
      └──(MCP stdio, 10 tools)──> membridge-mcp (BoundSession)
                                     └──(Unix UDS 0600 | Win 127.0.0.1 TCP+Token)──> membridged (단일 작성자)
                                                                                         ├── WALConsolidator (60s)
                                                                                         ├── GC / 만료 루프 (300s)
                                                                                         ├── TransactionManager
                                                                                         └── Vault / state.db / index.db

[Lite 모드 — 1인·단일 에이전트 / 무의존성]
  에이전트 + skills/membridge-lite/SKILL.md
      └──(Shell JSON CLI)──> membridge-lite (busy_timeout=5000)
                                 └── Vault / state.db / index.db  (동일 포맷·동일 코어 100% 공유)
```

## 3. 챕터별 상세 설계 매핑 (Ch.1 ~ Ch.5 v0.11)

| 챕터 문서 | 핵심 책임 | 구현 모듈 |
|---|---|---|
| Ch.1 Storage & Schema v0.11 | 3분리 스토리지, LF 고정, 해시 서픽스 슬러그, state.db 12개 테이블, index.db FTS5+vec0(archive summary_tokens·3트리거·자동 마이그레이션), 순수 2-gram, state_events 체크섬·스냅샷/rebuild(사이드카·config 임베딩·부활 방지·손상 줄 skip) | storage/{vault, state_db, index_db, tokenizer, recovery}.py, models.py, config.py |
| Ch.2 Daemon & Integrity v0.11 | 크로스플랫폼 IPC(UDS/TCP), 4종 트랜잭션 및 승계, _quarantine 무삭제 격리, purge 아카이브 보존·재시도/재연결·사이드카 삭제, 이중 무결성 차단, CLI IPC 위임·DAEMON_RUNNING 보호, Lite 락/토큰 게이트, 락 경합 패자 안전 종료 | daemon/{server, ipc, transactions}.py |
| Ch.3 Security Gate v0.11 | Pre-WAL 마스킹·이스케이프(MCP revise/retire·edges reason 포함), WALConsolidator(trivial 필터·원자적 NOOP 확인통계·edges 승계), taint/finalize_turn+서버 자동 오염(recall 포함)·오염 비훅 hard_hitl, 훅 미지원 폴백, 티어링, admin.token fail-closed, pending payload 스크럽 | security/{pre_wal, gate}.py, daemon/consolidator.py, cli/main.py |
| Ch.4 Retrieval & GC v0.11 | EmbeddingProvider 4종, 스코프 분할 RRF, contradicts 계보, 불용어·중첩률·전체 텍스트 충돌 감지, valid_until 즉시 제외, 소프트 상한 GC(+over_limit_protected), config.yaml 병합(rebuild 포함) | retrieval/{search, embeddings}.py, config/default.yaml |
| Ch.5 Dual Mode & Skills v0.11 | Full/Lite 2패키지 분리, BoundSession, CORE_PROFILE.md 예산(total 포함)·자동 재렌더·버전 동기화(removed_pinned_ids), MCP 10종(remember/revise edges, force/flush, host judge queue tools), Lite CLI(--edge·reconcile·quarantine·락/토큰 게이트), SKILL.md 2종, G1~G5 | mcp/{adapter, stdio_server}.py, lite/cli.py, daemon/profile_renderer.py, skills/* |

## 4. 패키징, 실행 진입점 및 기본 설정 (config/default.yaml)

```text
# monorepo 0.5.0 — core/membridge 단일 소스 → scripts/sync_core.py vendoring (manifest 기반 고아 검출)
# packages/membridge-full/pyproject.toml (version = 0.5.0, entrypoints: membridge | membridged | membridge-mcp)
# packages/membridge-lite/pyproject.toml (version = 0.5.0, entrypoint: membridge-lite, 초안)
home_dir: "~/.membridge"
ipc:
  transport: "auto"                         # auto | unix | tcp
embedding:
  provider: "none"                          # none | ollama | openai | gemini
  model_id: "default"
  dim: 1024
  base_url: "http://127.0.0.1:11434"
  api_key_env: ""
  timeout_seconds: 15
profile:
  total_token_budget: 1200
  global_pinned_budget: 250
  project_pinned_budget: 400
  snapshot_budget: 400
gc:
  project_active_limit: 1000
  global_active_limit: 500
  protect_importance_threshold: 0.8
  interval_seconds: 300
judge:
  daily_token_limit: 500000
  timeout_seconds: 30
  max_retries: 2
  wal_flush_interval_seconds: 60
git:
  auto_commit_on_session_end: false
```

패키지 분리 레이아웃(v0.9): 저장소 core/ 단일 소스 → 빌드 스크립트가 membridge-full/membridge-lite 두 패키지로 vendoring 복사(CI 해시 검증). membridge-full 진입점: membridge, membridged, membridge-mcp / membridge-lite 진입점: membridge-lite. 기본 홈은 둘 다 ~/.membridge(설치 시 한 모드 전제, --home/MEMBRIDGE_HOME 오버라이드).

## 5. Phase 1 검증 현황 (총 87개 단위 테스트 통과, 1 skip)

| 테스트 모듈 | 개수 | 검증 범위 |
|---|---|---|
| test_transactions.py | 4 | 멱등 ADD·한글 2-gram, revise 스코프/재시도 충돌, retire 아카이브/묘비, purge 시크릿 0바이트 |
| test_security_and_retrieval.py | 4 | Hex 키 vs Git SHA, 컨텍스트 태그 이스케이프, contradicts 계보/스코프 격리, 변조본 차단 |
| test_daemon_gate_mcp.py | 6 | _quarantine 무삭제 격리, verify 무덮어쓰기, taint/hard_hitl 승인, profile_version/GC, needs_revise, 토큰 가드 |
| test_ipc_and_recovery.py | 4 | 크로스플랫폼 TCP 인증 IPC, Unix UDS 0600·락(Unix 전용), rebuild-state(importance·profile_version), quarantine CLI |
| test_lite_cli.py | 2 | Lite E2E(마스킹·검색·충돌·정정·아카이브·핀/프로필·폐기·검증), 프로젝트 스코프 격리 |
| test_v03_regressions.py | 8 | WAL→커밋/NOOP 확인통계, 훅 미지원 batch_digest 및 ADD/PIN 승인, purge 후 archive 보존, 읽기 시점 변조 차단/접근통계, kind 접두사/depends_on 승계, fail-closed/init-token, config/slug 충돌 방지, EmbeddingProvider 4종 |
| test_v031_probe_fixes.py | 5 | 아카이브 한글 summary·AU 트리거·구버전 마이그레이션, 충돌 오탐 제거+force/flush, 단문 사실 보존, 서버 taint 전파·프로필 자동 렌더·CLI IPC 위임, quarantine 마스킹·profile_changes 버전 보존 |
| test_v032_fixes.py | 6 | 락 점유 시 고위험 CLI DAEMON_RUNNING·verify 위임, 락 패자 run 파일 보존, flush my_* 구분, rebuild config 임베딩·superseded 부활 방지, total_token_budget 캡, frontmatter derived_from |
| test_v033_audit_fixes.py | 12 | revise/retire 마스킹·pending payload 스크럽·purge 무잔존, 오염 비훅 hard_hitl, recall taint, Lite 락/토큰, purge 실패 후 재연결·재개, 손상 이벤트 skip, 멀티라인 충돌, 중복 remember NOOP, removed_pinned_ids, approve 페이로드 검증, unknown purge/만료 recall 제외 |
| test_v04_phase11.py | 8 | tombstone 사이드카(이벤트 유실 복원·purge 삭제), 이벤트 체크섬 변조 감지, 스냅샷/로테이션 복구(pin·archived), 임계 로테이션, MCP edges 검증/마스킹/승인/NOOP 부착/rebuild 복원, GC over_limit_protected |
| test_v07_audit_fixes.py | 6 | 스냅샷→사이드카 순서(부활 방지), 손상 스냅샷 아카이브 이벤트 폴백, purge 후 스냅샷 갱신·dangling edge 정리, 커밋 시점 엣지 재검증, 오염 NOOP EDGE_ADD 승인 대기, vault/_edges.jsonl 원장 복원 |
| test_v08_ai_review_fixes.py | 10 | 부팅 락 선획득·--once 락(락 패자 무쓰기), list_pending 스코프 필터, flush 응답 스코프 필터, admin IPC 무중단 pin/approve/purge·CLI 위임, pinned hookless hard_hitl·비활성 거부, profile_version ack, MCP remember scope, 스냅샷 access/synthesis 필드, 사이드카 실패 warnings, 체크섬 다운그레이드 차단 |
| test_v09_post_review_fixes.py | 8 | 손상 pending payload list_pending 안전, 엣지 스코프 ingress/commit 통일, approve warnings 전파, IPC 세션 상한·stdio 재바인딩, profile_changes 상한, purge/부팅 아카이브 미생성, CLI 위임 인증오류 보고, 스냅샷 체크섬 능동검증·폴백 |
| test_v09_post_review_fixes.py (확장) | 1 | 스냅샷 schema_version 1 다운그레이드(체크섬 제거)는 LEGACY_UNVERIFIED_SCHEMA로 거부·아카이브 이벤트 폴백 검증 |
| test_v11_judge_and_reindex.py | 6 | 임베딩 지문 불일치 감지·reindex dry-run/성공 지문 갱신/실패 보존, host Judge 큐 스코프 격리·제출·NOOP, LLM Judge JSON 파싱·시크릿 마스킹·재시도·예산 폴백·깨진 응답 폴백 |

## 6. 알려진 잔여 과제 및 Phase 2+ 로드맵

LLM Judge: heuristic(기본)·host(에이전트가 list_judge_queue/submit_judgments로 판정)·openai_compatible(호환 API·일일 토큰 예산·재시도·휴리스틱 폴백)까지 구현 완료. 선택 과제: 프롬프트 커스터마이즈, Judge 감사 로그 영속화.

실측 에이전트 스파이크 테스트: Windows·macOS/Linux에서 Hermes, Claude Code, Codex 대상으로 G1~G5 게이트 실측 및 on_turn_end 훅 연동 검증을 수행한다.

reindex 운영 자동화: `membridge reindex [--dry-run]`(임베딩 지문 불일치 감지·블루-그린 재색인) 구현 완료. 선택 과제: 데몬 상주 중 admin RPC reindex, 임베딩 설정 변경 시 자동 재색인 옵션.

로컬 승인 웹 UI & Git 자동 커밋: admin.token CLI 외 로컬 경량 승인 대시보드 및 git.auto_commit_on_session_end 실행기 연결.

Phase 2+ 지능 계층: Synthesis 자동 재합성 워커, SKILL.md 절차 기억 활성화 거버넌스, MOC 20개 페이지네이션 API, Dream 재귀개선 루프, 1음절 한글/다국어 토크나이저 보강.

알려진 한계: state_events.jsonl은 state.db 커밋 이후 fsync되므로 커밋 직후 크래시 시 해당 기억의 importance/trust_level이 기본값(0.5/user_direct)으로 복원될 수 있다. supersedes 체인이 purge로 끊긴 이전 리비전은 이벤트 로그 없이 Vault만으로 복구하면 active로 되살아날 수 있다(정상 supersedes 대상은 스캔 순서와 무관하게 superseded로 확정하도록 보강).

모드 전제: Lite 모드는 Full과 달리 파일 락을 잡지 않는 1인·단일 에이전트 전용 모드이며, Full/Lite는 홈 디렉터리를 혼용하지 않는 설치 선택형 구조다. Lite에서 python-ulid가 없으면 ID는 26자 UUID hex 폴백으로 생성된다(ULID 아님).

구현 상태(v0.14): Full은 Judge 3모드(host/openai_compatible 포함), 임베딩 지문 기반 reindex, 스냅샷·복구 무결성, 관리자 RPC, 스코프 격리, wheel/CI/Release 패키징까지 갖췄다(버전 0.5.0, 테스트 87개). Lite(--edge, reconcile, quarantine)와 git 자동커밋 실행기는 남아 있다.

보안/검색 알려진 한계: Pre-WAL 마스킹은 알려진 패턴·고엔트로피 규칙 기반이라 'password=abc12345'·'비밀번호는 hunter2' 같은 짧은 평문 시크릿은 탐지하지 못한다. 같은 OS 사용자는 admin.token/membridged.token 파일을 읽을 수 있어 토큰 게이트는 사고·우회 방지용이며 적대적 OS 경계는 아니다. 토크나이저는 영문 부분어(postgres≠postgresql)와 1음절 한글을 매칭하지 못한다. agent 스코프 핀은 프로젝트별 CORE_PROFILE.md에 노출되지 않는다.

동시성/GC 알려진 한계: Lite는 Full 홈에서도 데몬이 중지 상태면 일반 읽기/쓰기가 가능하다(고위험 purge/pin만 토큰 게이트). GC 상한은 pinned·importance 보호 항목이 있으면 초과될 수 있는 소프트 상한이다. state_events.jsonl은 커밋 후 fsync되는 비원자 로그이며 무결성 체크섬이 없다.

버전 문자열 정합성: monorepo의 packages/membridge-full, packages/membridge-lite, core/membridge/__init__.py 모두 0.5.0을 사용한다(현재 구현 버전 0.5.0, 릴리스 번호는 사용자 결정).
