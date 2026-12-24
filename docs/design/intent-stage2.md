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
2. LLM Judge 실패 정책: 기존 heuristic 폴백 유지 vs DEFER(재처리 명령 동반).
3. Judge가 제안하는 edges(contradicts/derived_from/depends_on) 허용 범위와 검증 규칙.
4. ingest 커넥터와 `domain/*`/assistant 모드는 2단계 범위인지 3단계인지(현재 후보 백로그).
5. 2단계 완료 기준의 정량 수치(골든셋 크기·recall 목표) 합의.

## 구현 현황

- cycle 1: `kind='decision'`이 1급 기억이 됨. 결정 필드(`chosen` 필수, `context`, `alternatives[{option, why_not}]`, `rationale`, `revisit_if[]`)는 Pre-WAL 마스킹·길이 제한(`src/membridge/decision.py`) 후 `memory_state.decision_json`과 Vault frontmatter에 저장되고 FTS 본문에 합쳐진다. `recall_index`/`get_memory`는 결정 항목에 `decision`을 함께 반환한다. 평가: `scripts/eval_decisions.py` recall@1/@5 100%, 필드 회수 25/25.

## Out of scope (2단계에서 하지 않음)

- 전용 Decision 테이블/Edit Diff 스키마.
- Gmail/Slack 등 실제 OAuth 커넥터 구현.
- 3단계 synthesis 성찰 워커, 4단계 분신 위임 실행.
