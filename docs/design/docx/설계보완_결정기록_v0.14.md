# MemBridge 설계 보완 결정 기록 (v0.14 / Ch.1~5 v0.11)

- 일자: 2026-12-23
- 방법: grill-me 프론티어 라운드 인터뷰 3라운드(9개 결정) + 구현 감사 1~3차(AI 리뷰 교차검증) 반영
- 반영 문서: `MemBridge_Design_Doc_v0.13.docx`, `MemBridge_Ch1~Ch5_*_v0.10.docx`
- 현재 구현: Full-first monorepo `core/membridge` + `packages/membridge-full`(테스트 81개, 1 skip) + `packages/membridge-lite`(초안, 테스트 3개), 버전 0.4.0

## 확정 결정 (grill-me)

| # | 주제 | 결정 |
|---|---|---|
| 1 | 패키지 분리 | `membridge-full`(membridge, membridged, membridge-mcp)과 `membridge-lite`(membridge-lite) 2패키지 배포. 저장소 `core/` 단일 소스를 `scripts/sync_core.py`가 각 패키지로 vendoring(`.vendored_core_manifest.json`으로 고아 검출·`--check` 검증) |
| 2 | Lite 기본 홈 | 두 패키지 모두 `~/.membridge` 유지(설치 시 한 모드만 사용하는 전제, 동일 venv 동시 설치 금지) |
| 3 | 상태 부활 방지 | archived/expired 전이 시 `vault/_tombstones/<id>.json` 사이드카 기록(원자적 쓰기). purged는 sidecar 없음, purge 시 기존 sidecar·`vault/_edges.jsonl` 참조 삭제 |
| 4 | 이벤트 무결성·보존 | `state_events.jsonl` 각 줄 sha256 체크섬(스냅샷 존재 홈의 현재 파일에서 체크섬 제거 줄은 거부). `state_snapshot.json`은 schema 2 + sha256 체크섬(strict; schema 1은 `LEGACY_UNVERIFIED_SCHEMA`로 거부하고 아카이브 폴백). 아카이브 로테이션은 1000줄 임계 또는 rebuild에서만, 부팅·purge는 스냅샷만 갱신. `profile_changes`는 최근 1000행 상한 |
| 5 | rebuild 순서 | Vault 스캔 → `state_snapshot.json`(schema 2 체크섬 검증) → `vault/_tombstones/*.json`(retired_at ≥ updated_at) → `vault/_edges.jsonl` → 현재 이벤트 → 아카이브 이벤트(스냅샷 없거나 손상 시 시간순 폴백) |
| 6 | 그래프 엣지 노출 | MCP `remember`/`revise_memory`에 `edges=[{target_id, relation, reason}]`(contradicts/derived_from/depends_on, supersedes 거부, 최대 20, reason 마스킹). 허용 스코프는 ingress·커밋 모두 `{대상 기억 스코프, global/user}`. 원장 `vault/_edges.jsonl`. 오염 세션 NOOP edges는 `hard_hitl` `EDGE_ADD` 승인 대기(state schema v3) |
| 7 | Lite 복구 경로 | `membridge-lite reconcile` + `membridge-lite quarantine {list|import|discard}` (Full 완료 후 Lite 재설계 단계에서 구현) |
| 8 | GC 상한 | `active_limit`은 소프트 상한. pinned는 상한 계산 제외, importance≥0.8/depends_on 보호 항목은 pending ARCHIVE로 이관하되 overflow 미차감. 결과에 `over_limit_protected` 보고 |
| 9 | vendoring 동기화 | `core/` 단일 소스 + 동기화 스크립트 + manifest 해시 검증(CI 연결은 후속) |

## 구현 반영 이력

- **v0.7**: rebuild 순서 교정(스냅샷→사이드카), 아카이브 폴백, purge 후 스냅샷 갱신·dangling 정리, 오염 NOOP EDGE_ADD, `vault/_edges.jsonl`, state schema v3, 커밋 시점 엣지 재검증, IPC admin token, CLI 위임.
- **v0.8(AI 리뷰)**: 부팅 락 선획득·`--once` 락, `list_pending`·`flush` 세션 스코프 필터, 무중단 admin RPC(pin/unpin/purge/approve), hookless pinned `hard_hitl`·미존재/비활성 조기 거부, `profile_version` 1회 ack, MCP `remember(scope=)`, 체크섬 다운그레이드 차단, 스냅샷 `access_count`/`last_accessed_at`/`synthesis_sources`, 사이드카 실패 warnings, sync_core manifest.
- **v0.9(2차 전체 점검 R1~R8)**: `json_valid` 가드, 엣지 스코프 규칙 통일, warnings approve/finalize 전파, IPC 세션 LRU 상한(256)+stdio 자동 재바인딩, `profile_changes` 상한, purge/부팅 아카이브 미생성, CLI 관리자 위임 인증오류 보고, 스냅샷 schema 2 체크섬·`verify_snapshot` 능동 검증.
- **v0.10(3차 점검)**: 스냅샷 schema 1(체크섬 제거) 다운그레이드 거부·아카이브 폴백 강제, Master §4 패키지 구성·버전 문자열(0.4.0) 정합화, 결정기록 최신화, Ch.5 테스트 개수 81개 통일, 코드 zip 경로를 `membridge/` 상대 경로로 정리.
- **검증**: Full 81 tests OK(1 skip), Lite 초안 3 tests OK, `sync_core.py --check` OK.
- **남은 작업**: Lite 재설계(--edge, reconcile, quarantine), wheel 빌드/CI, 아카이브 정리 정책, 미연결 설정(judge 예산·git auto_commit_on_session_end), `reindex` CLI, 실제 LLM Judge 어댑터.


## v0.11 공개 릴리스·Judge·reindex 반영 (코드 0.5.0)
- Judge 3모드: `heuristic`(기본) / `host`(`list_judge_queue`·`submit_judgments`, state schema v4 `judge_queue`) / `openai_compatible`(호환 API, 일일 토큰 예산·타임아웃·재시도·휴리스틱 폴백, 마스킹 후 전송)
- 임베딩 지문(`index_meta`: model_id/dim/provider) 보존 + `reindex_required` 감지, `membridge reindex [--dry-run]` 블루-그린 재색인(실패 시 기존 인덱스 유지)
- MCP 도구 10종 및 운영 meta(`reindex_required`, `judge_mode`, `judge_pending_count`), SKILL.md에 host Judge·reindex 안내 추가
- 패키징: 버전 0.5.0, MIT LICENSE, hatchling wheel에 SKILL.md/LICENSE 포함, GitHub Actions CI(다중 OS/Python·vendoring·테스트·wheel 스모크 설치) + 태그 Release 워크플로
- 문서: README/ARCHITECTURE 전면 갱신, mcp>=2.x(MCPServer) 호환, 테스트 87개(1 skip, 의존성 설치 환경 포함 통과)
