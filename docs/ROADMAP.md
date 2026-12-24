# MemBridge ROADMAP & Recursive Improvement Loop

> 로컬 전용·에이전트 비종속 장기 기억 금고 → 개인 비서형 AI → 디지털 분신
> ① 기억 축적 → ② 결정 분석 → ③ 사용자 파악 → ④ 분신 위임

## 현재 기준선 (2026-12-24, `feat/stage2-recursive-loop`)

| 항목 | 값 |
|---|---|
| 패키지 | 단일 `membridge` 0.6.0 (`src/membridge`) |
| 테스트 | `python -m unittest discover -s tests` → 196 tests, OK (2026-12-24, py3.14.9) |
| 검색 평가 | `scripts/eval_retrieval.py` recall@1/@5 100%, zero_hit 0% |
| 결정 평가 | `scripts/eval_decisions.py` recall@1/@5 100%, field_assertion_recall 100% (25/25), neg FP 0% |
| Judge 평가 | `scripts/eval_judge.py`(스크립트 mock LLM) accuracy 100% (committed 5/5, deferred 3/3), field 12/12 |
| 합성 평가 | `scripts/eval_synthesis.py` scenarios 5/5(heuristic 3 + LLM 2), criteria 8/8, citation 9/9, llm unmatched 0 |
| 1단계(축적) | 구현됨: WAL→Judge→승인 티어, 3-store, 복구, purge, 재색인, LLM Judge 실패 시 `deferred_judge` 보존 + `flush-wal --retry-deferred` 재판정 |
| 2단계(결정 분석) | `kind='decision'` 1급 kind(스키마 v5, 마이그레이션·복구·색인·승인·Judge 경로) + 결정/Judge 평가 하네스. 남음: 실제 LLM 대상 추출 품질 측정 |
| 3단계(사용자 파악) | cycle 3: `kind='synthesis'` 합성 워커(heuristic/LLM, 소스는 비오염·비외부 결정), 승인(batch_digest)+`synthesis_sources`/`derived_from`/frontmatter 추적성, 소스 변경 시 stale 전파, `CORE_PROFILE.md` "Judgment Criteria (synthesis)" 섹션, CLI/IPC + eval. 남음: 실제 LLM 품질 실측, 주기적 자동 합성 스케줄 |
| 4단계(분신) | 없음 |

## 단계별 목표 (Definition of Done 초안 — 게이트에서 확정)

1. **축적**: 대화·외부 소스의 기억이 손실/오염/중복 없이 축적되고, 질문형 검색이 회수한다. (현재 달성, 평가 게이트 CI)
2. **결정 분석**: 결정(상황·선택·버린 대안·근거·재검토 조건·출처)이 기록되고, "왜 이렇게 정했지?" 질의가 근거와 대안을 함께 회수한다.
3. **사용자 파악**: 반복되는 판단 기준·선호 패턴이 합성(synthesis)되어 프로필로 승격되고, 근거 추적이 가능하다.
4. **분신 위임**: 새 선택 앞에서 사용자 기준으로 추천·초안을 제시하고, 근거 결정을 인용하며, 위임 범위를 넘지 않는다.

## 재귀 개선 루프

1. **측정**: 현재 단계의 평가 하네스를 돌려 기준선을 기록한다(없으면 먼저 만든다 — "측정 없는 개선 금지").
2. **격차**: 평가 실패/부족 사례를 목록화하고 가장 큰 격차 1개를 고른다.
3. **가설**: 그 격차를 줄일 최소 변경을 가설로 적는다.
4. **구현**: 실패 테스트 먼저 → 구현 → 전체 테스트 + 평가 재실행.
5. **독립 검증**: 변경분을 별도 관점(서브에이전트/리뷰)으로 검토하고, 필요하면 되돌린다.
6. **기록**: 커밋(평가 수치 포함) + 아래 루프 로그에 한 줄 추가. 다음 사이클로.

### 사용자 게이트 (여기서만 멈추고 묻는다)

- 설계 포크: 두 접근이 모두 그럴듯하고 되돌리기 비용이 큰 결정(예: 결정 표현 스키마).
- 평가 정체: 두 사이클 연속 지표 개선이 없거나, 지표 자체가 잘못됐다고 판단될 때.
- 계약 변경: 보안 경계·신뢰 등급·저장 형식·공개 CLI/MCP 표면 변경.
- 릴리스/머지: PR 머지, 태그, 외부 공개.

그 외 구현·테스트·리팩터·문서·평가 확장은 자율 진행한다(서브에이전트·opencode 위임 허용).

## 백로그 (우선순위 순, 사이클마다 1개)

1. ~~승인 시 external_untrusted → user_direct 세탁 버그~~ (cycle 0에서 수정)
2. 의존 경계 테스트 (cycle 0에서 추가)
3. ~~결정 표현 결정(C: 1급 `kind='decision'`) → 결정 kind 구현 + `scripts/eval_decisions.py` 골든셋~~ (cycle 1 완료)
4. ~~**LLM Judge v2**: `provider` 매핑(ollama/openai/gemini), 관련 기억 top-5 컨텍스트, 실패 정책(DEFER+재처리), 결정 추출 파이프라인 평가(`eval_judge.py`)~~ (cycle 2 완료, LLM edges는 record-only 유지 결정). 남음: 실제 LLM(로컬 llava/ollama 등) 대상 추출 품질 실측
5. host Judge 모드의 결정 추출 지침(SKILL/README) — cycle 2에서 DEFER/deferred 지침 반영, cycle 3에서 프로필 합성 섹션 반영 완료
6. ~~3단계 synthesis 워커 착수(결정 → 판단 기준 패턴 합성)~~ (cycle 3 완료: heuristic/LLM 합성, 승인, 추적성, stale, 프로필, eval)
7. 후보(2단계 범위 미정): ~~`domain/*` + assistant 모드~~ (cycle 4에서 구현: `--mode assistant --domains`, 기본 6종, project/* 차단). 남음: `ingest` 커넥터 입구(외부 메일/캘린더 표준 입구)
8. 실제 LLM(ollama/openai/gemini) 대상 Judge·합성 추출 품질 실측 + 프롬프트 튜닝(현재 평가는 스크립트 mock)
9. 4단계(분신 위임) 착수 준비: 근거 결정 인용 추천 흐름(설계 포크 → 사용자 게이트)
10. 주기적 자동 합성 스케줄(데몬 틱에서 소스 변경 감지 시 `synthesize` 자동 큐잉) — cycle 3 MVP는 수동 CLI

## 루프 로그

| cycle | 날짜 | 변경 | 지표(전→후) | 비고 |
|---|---|---|---|---|
| 0 | 2026-12-24 | 승인 시 external_untrusted 보존(gate.py/consolidator.py), 의존 경계 테스트, intent/roadmap 문서 | tests 112→116 pass, 검색 eval 유지 100% | 결정 표현은 게이트 대기 |
| 1 | 2026-12-24 | 1급 `kind='decision'`(스키마 v5 `decision_json`+마이그레이션, vault frontmatter/path, FTS 필드 색인, recall/get 반환, Judge·승인·복구·purge·아카이브, `eval_decisions.py`+CI 게이트) | tests 116→129, 결정 eval recall@1/@5 100%, 필드 회수 25/25, 검색 eval 유지 100% | 사용자 게이트: C 선택 |
| 2 | 2026-12-24 | LLM Judge v2: provider 매핑(ollama/openai/gemini+엔드포인트/키 기본값), 관련 기억 top-5 컨텍스트, 실패 정책 DEFER(`JudgeDeferError`→스키마 v6 `deferred_judge` 보존), `flush-wal --retry-deferred` CLI/IPC, host `DEFER`도 보존, `eval_judge.py`+CI 게이트, docs/SKILL 갱신 | tests 129→139, judge eval accuracy 100%(5 committed+3 deferred), 필드 12/12, 검색/결정 eval 유지 100% | 사용자 게이트: A 선택 |
| 3 | 2026-12-24 | 3단계 합성 워커: `kind='synthesis'` 소스 수집(비오염·비외부 결정), heuristic 기준어 합성 + LLM synthesizer(Judge provider/budget, 실패 시 deferred), `synthesize` CLI/IPC(admin token), pending `batch_digest` 승인 + `synthesis_sources`/`derived_from`/frontmatter 추적성, stale 전파, `CORE_PROFILE.md` "Judgment Criteria (synthesis)" 섹션, `eval_synthesis.py`+CI 게이트 | tests 139→151, 합성 eval 5/5(heuristic 3+LLM 2), criteria 8/8, citation 9/9, 검색/결정/Judge eval 유지 100% | 자율 진행(GUESS 채택) |
| 4 | 2026-12-24 | 비서 모드 `--mode assistant --domains`(global/user+agent+domain/*, project/* 403), 기본 스코프 global/user, SKILL 스코프 지침, IPC 클라이언트 데몬 재시작 후 포트 재탐색 자동 재연결, domain/agent 스코프 프로필 fan-out 버그 수정, 6단계 가상 사용자 E2E 검증(하위 프로필 membridge-test) | tests 151→155, 전 단계 시나리오 통과(시크릿 미저장/grep 0, 인젝션 차단, revise 승인·아카이브, 스코프 차단) | 실전 테스트 피드백 반영 |
| 5 | 2026-12-24 | 실전 평가 결함 5건: ① 세션 오염 리셋(`reset_session` MCP/IPC, 유휴 TTL 기본 30분) + 승인 ADD/SUPERSEDE `user_direct`/`taint_flags=[]` 승격 ② `revise_memory` 선택적 `decision` 부분 병합(options/revisit_when 별칭) + Vault/스냅샷/복구 반영 ③ Pre-WAL 고엔트로피 마스킹에서 내부 ID(mem_/dec_/syn_/moc_/skl_/rev_/evt_) 제외 ④ 합성 derived_from 엣지/frontmatter 보강, 불용어 확대·최신 decision 인용, LLM 모드 권장 명시 ⑤ SKILL 시크릿 원문 미인용 규칙 | tests 155→166, 검색/결정/Judge/합성 eval 모두 100% 유지 | 실전 페르소나 평가 후속 |
| 6 | 2026-12-24 | 1단계 보강: MCP ToolAnnotations 11종, `membridge eval <dataset>`(Hit@1/Hit@5/MRR, active+archive, scope 필터, threshold exit, daemon IPC 위임), `hooks/` 경량 예시 2종(prompt_recall_hook/pre_compact_hook + README), SKILL 관계 기억 절제·프로필 1회 ack 문구 보강 | tests 166→175, 검색/결정/Judge/합성 eval 모두 100% 유지 | 참고 문서 P1/P2 반영 |
