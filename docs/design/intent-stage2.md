# 2단계 의도: 결정 분석 (working intent)

- 상태: **진행 중(working)** — 방향(비전)은 사용자 확정, 2단계 세부는 인터뷰/평가로 보강
- 작성 기준 커밋: `feat/stage2-recursive-loop` (base `f9291a7`)
- 관련: [ROADMAP.md](../ROADMAP.md), [MEMBRIDGE v0.5.0 전환 지시서](../design/README.md)는 **참고안(비구속)**

## 확정된 방향 (사용자 확인, 2026-12-24)

> MemBridge는 로컬 전용, 에이전트 비종속적 장기 기억 금고이며, 개인 비서형 AI → 디지털 분신
> (① 기억 축적 → ② 결정 분석 → ③ 사용자 파악 → ④ 분신 위임)을 목표로 합니다.

- 우선순위: "질문에 답하는 검색기"보다 **사용자를 기억하는 비서**, 최종은 **사용자 분신**.
- 저장은 로컬, 외부 API는 선택(임베딩/Judge) — 현재 계약 유지.
- 전용 Decision 테이블·Edit Diff 같은 별도 스키마 도입 여부는 **미확정**(지시서 참고안은 채택하지 않음).

## 2단계 가설 (인터뷰 Q1 GUESS, 사용자 "좋아" = 작업 가설로 채택)

2단계는 "이 결정이 왜 이렇게 났는지"를 분신이 재사용할 수 있는 형태로 남기는 것 —
결정마다 선택지·버린 대안·근거·뒤집는 조건이 함께 기록되어, 3단계(사용자 파악)에서 반복되는
판단 기준으로 뽑아낼 수 있는 재료가 되는 것.

첫 체감 장면: 사용자가 새 선택 앞에서 "예전 기준대로면 어느 쪽이야?"라고 물으면, 분신이 과거
결정의 근거·버린 대안을 들어 한쪽을 추천하고, 그 추천이 어떤 과거 결정에서 나왔는지 출처를
함께 대는 장면. (1단계의 기억 검색과 달리 "사용자의 판단 재현"이 보이는 지점.)

## 2단계 완료의 작업 가설 (DoD, 평가로 검증)

- 결정 질의(이유·대안·뒤집는 조건)에 대해 골든셋 기준 recall@5 ≥ 0.9, zero-hit 0%.
- 결정 1건에서 다음 필드가 회수 가능: 상황/문제, 선택(들), 버린 대안, 근거/트레이드오프, 재검토 조건, 출처(대화/커밋/문서).
- 기존 계약 무회귀: 단일 작성자·복구·taint/HITL·purge 0바이트·2단계 Pull·읽기 해시 검증.
- 1단계 검색 평가(`scripts/eval_retrieval.py`) recall@5 100% 유지.

## 열린 질문 (다음 게이트에서 확정)

1. ~~결정 표현~~ → **확정(2026-12-24, 사용자 선택 C)**: 1급 `kind='decision'` + `decision_json`(스키마 v5) + `decisions/` vault 경로. 구현은 cycle 1 참조.
2. ~~LLM Judge 실패 정책~~ → **확정(2026-12-24, 사용자 선택 A)**: 예산 초과·호출 실패·깨진 출력은 DEFER — 원문을 `deferred_judge`(스키마 v6)에 보존하고 `flush-wal --retry-deferred`로 재판정. heuristic 폴백은 `mode=heuristic`에서만. 구현은 cycle 2 참조.
3. Judge가 제안하는 edges(contradicts/derived_from/depends_on) 허용 범위와 검증 규칙 — cycle 2에서 **record-only 유지**로 결정(LLM 제안 edges는 계속 무시). 재검토 시 별도 사이클.
4. ingest 커넥터와 `domain/*`/assistant 모드는 2단계 범위인지 3단계인지(현재 후보 백로그).
5. 2단계 완료 기준의 정량 수치(골든셋 크기·recall 목표) 합의.
6. 3단계 합성 정책(cycle 3 GUESS 채택분 재검토): 소스 범위(결정만 vs pinned 포함), 승인 tier(`batch_digest`), 자동 주기 합성 여부, LLM 합성 품질 기준선.

## 구현 현황

- cycle 1: `kind='decision'`이 1급 기억이 됨. 결정 필드(`chosen` 필수, `context`, `alternatives[{option, why_not}]`, `rationale`, `revisit_if[]`)는 Pre-WAL 마스킹·길이 제한(`src/membridge/decision.py`) 후 `memory_state.decision_json`과 Vault frontmatter에 저장되고 FTS 본문에 합쳐진다. `recall_index`/`get_memory`는 결정 항목에 `decision`을 함께 반환한다. 평가: `scripts/eval_decisions.py` recall@1/@5 100%, 필드 회수 25/25.
- cycle 2: LLM Judge v2 — `provider`(openai_compatible/ollama/openai/gemini, `mode` 별칭 포함) 기본 엔드포인트·키 환경변수, 판정 프롬프트에 같은 스코프+`global/user` 관련 기억 top-5 마스킹 컨텍스트, 지수 백오프 재시도. 실패 정책 A: `JudgeDeferError` → `deferred_judge`(스키마 v6)에 원문 보존(WAL 회전 무관) → `membridge flush-wal --retry-deferred [--limit N]`(CLI/IPC) 재판정. host 모드 `DEFER` 제출도 같은 대기열 보존 후 재판정 시 `judge_queue`로 복귀. `meta.judge_deferred_count`·verify/reconcile 리포트에 노출. 평가: `scripts/eval_judge.py`(스크립트 mock LLM) accuracy 100%(committed 5/5, deferred 3/3), 필드 12/12.
- cycle 3: 3단계 합성 워커 — `kind='synthesis'` 소스는 같은 스코프 활성 결정 중 비오염·비외부(`external_untrusted` 제외), 최대 12건. heuristic은 2건 이상 결정에 반복 등장하는 기준어를 추출하고 각 소스 id를 본문에 인용. LLM 모드(Judge provider·토큰 예산·재시도 공유)는 실패 시 heuristic 폴백 없이 `deferred`. 결과는 `pending_revisions`(`batch_digest`) 승인 대기로만 저장되고 승인 시 `synthesis_sources`(source_id+빌드 시 해시)·`derived_from` 엣지·Vault frontmatter가 기록된다. 소스 변경(revise/retire/purge) 시 `is_stale` 전파 및 프로필 `(stale)` 표시, `CORE_PROFILE.md`에 `## Judgment Criteria (synthesis)` 섹션(토큰 예산 내). CLI `synthesize --scope ... [--dry-run] [--limit N]`/IPC `admin_synthesize`는 admin token 필요. 평가: `scripts/eval_synthesis.py` 5/5 시나리오, criteria 8/8, citation 9/9.

## Out of scope (2단계에서 하지 않음)

- 전용 Decision 테이블/Edit Diff 스키마.
- Gmail/Slack 등 실제 OAuth 커넥터 구현.
- 3단계 synthesis 성찰 워커, 4단계 분신 위임 실행.
