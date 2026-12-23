<!-- Generated from MemBridge_Ch3_Security_Gate_and_Mutations_v0.11.docx (Ch.3 v0.11). Do not edit by hand; edit the docx source and re-export. -->

# MemBridge Ch.3 — 보안 게이트, Pre-WAL, WAL 소비 및 컨펌 티어링 (v0.11)

문서 버전: Ch.3 v0.11 (host Judge 제출 검증)

상위 문서: MemBridge_Design_Doc_v0.14

작성일: 2026-12-23

관련 모듈: src/membridge/security/{pre_wal.py, gate.py}, src/membridge/daemon/consolidator.py, src/membridge/cli/main.py

## 1. 위협 모델 및 Pre-WAL 방어 파이프라인 (pre_wal.py)

에이전트와 사용자가 동일 OS 계정을 공유하는 로컬 개발 환경에서는 셸 실행 권한만으로 신원을 분리할 수 없으며, 외부 웹/문서 도구 출력이 프롬프트 주입 경로가 된다. 따라서 모든 입력은 WAL(stm_queue.jsonl)에 기록되기 전에 정제·마스킹을 통과해야 한다.

### 1.1 주입 컨텍스트 태그 이스케이프 및 제거

렌더링 시(escape_context_tags): 본문 내부에 포함된 [membridge_context 및 [/membridge_context] 리터럴을 백슬래시로 이스케이프한다. 악의적인 기억 본문이 닫힘 태그를 조기 주입해 스트립 정규식을 우회하는 공격을 원천 차단한다.

적재 전(strip_context_blocks): 비이스케이프 최외곽 [membridge_context ...]...[/membridge_context] 블록을 제거하여, 에이전트가 과거 기억을 되읽은 컨텍스트가 신규 발화로 재적재되는 자기강화 루프를 막는다.

### 1.2 시크릿 마스킹 규칙 (mask_secrets)

| 탐지 분류 | 매칭 조건 | 치환 토큰 / 오탐 방지 설계 |
|---|---|---|
| 알려진 패턴 6종 | PEM 개인키, OpenAI/Anthropic 키(sk-...), AWS Access Key(AKIA...), GitHub PAT(ghp_/github_pat_), JWT(eyJ...), DB URI 비밀번호 | [REDACTED:<LABEL>] (DB URI는 사용자명 유지, 비밀번호만 치환) |
| Hex 전용 규칙 | 32자 이상 hex 문자열 AND 동일 문장/줄(\n, ;, . 분리) 좌우 40자 이내 민감 키워드(key, secret, token, password, auth, bearer, credential, api) | [REDACTED:HEX_SECRET] (일반 Git 커밋 SHA-1 해시 오탐 방지) |
| 고엔트로피 규칙 | 길이 24자 이상 영숫자/Base64 토큰(순수 hex 제외) AND Shannon 엔트로피 >= 4.3 bits/char | [REDACTED:HIGH_ENTROPY] |

## 2. WAL 소비 파이프라인 (WALConsolidator, v0.3 신규 연결)

remember()가 wal/stm_queue.jsonl에 기록한 이벤트는 WALConsolidator.flush()가 wal_offsets.last_byte_offset 기반으로 증분 소비한다(데몬 주기 루프, membridge flush-wal CLI, MCP remember(flush=True) 즉시 소비). 파일 크기가 오프셋보다 작아지면 로테이션/트렁케이트로 간주해 0부터 재스캔한다.

```text
stm_queue.jsonl (from wal_offsets.last_byte_offset)
  -> [1차 결정론 필터] is_trivial_utterance(길이 < 2 또는 "안녕/네/ok/thanks" 등 정확 일치 인사) -> drop
  -> [2차 판정기] judge_fn(record)
       - 예외 발생 시: wal_commits(action='DEFER') 적재 후 다음 이벤트 진행
       - 기본 폴백: default_heuristic_judge (첫 줄 요약 최대 160자, user=0.9 / 기타=0.75)
  -> [정확 NOOP 검사] check_exact_noop(정규화 해시 완전 일치)
       - wal_commits(NOOP)를 먼저 INSERT OR IGNORE하고 실제 삽입(rowcount==1) && role=='user'일 때만 confirm_count+1, last_confirmed_at 갱신 (동시 flush 이중 증가 차단)
       - role!='user'는 통계 갱신 금지(에이전트 자기확인 차단)
  -> [신뢰등급 산정] tainted -> external_untrusted / user -> user_direct / 기타 -> agent_generated
  -> [컨펌 티어링] decide_tier()
       - auto & ADD  -> tx.commit_add() (idempotency_key = event_id:hash16)
       - batch_digest / hard_hitl -> enqueue_pending_revision() (candidate_payload에 source_event_id 포함)
       - drop -> 폐기
  -> wal_offsets 갱신
```

MCP ingress 보강(v0.5): remember의 충돌 게이트는 정규화 텍스트가 기존 요약과 완전히 동일한 후보를 충돌에서 제외해 WAL NOOP 경로로 보내 confirm_count/last_confirmed_at를 증가시킨다(중복 원자 생성 방지).

## 3. 세션 오염(Taint) 추적 및 턴 종료 보류 커밋

외부 웹·문서·도구 출력이 유입된 세션은 종료 시까지 session_tainted = True를 유지한다. 서버 측 자동 전파(v0.4~v0.5): get_memory가 trust_level='external_untrusted' 또는 taint_flags가 있는 기억을 반환하면 어댑터가 세션을 즉시 오염 표시하고, recall_index 결과 요약에 오염 기억이 포함돼도 세션을 오염 표시한다(meta.session_tainted). 오염 세션의 비훅 revise_memory/retire_memory는 tier='hard_hitl'로 대기열에 적재된다(status=queued_hard_hitl). 턴 종료 훅(finalize_turn)이 tainted=True를 전달해도 세션이 오염 처리된다. 에이전트별 훅 지원 여부에 따라 revise_memory / retire_memory의 경로를 분기한다.

훅 미지원 세션 (기본값, supports_turn_hooks=False): staged_mutations 5분 만료로 수정이 조용히 유실되는 문제를 막기 위해 즉시 pending_revisions(tier='batch_digest') 대기열에 적재하고 queued_batch_digest를 반환한다.

훅 지원 세션 (--supports-turn-hooks): 턴 중간 호출은 staged_mutations(5분 TTL)에 보류한다. 턴 종료 훅이 finalize_turn(tainted, user_utterance, user_event_id)을 호출하면 다음 규칙으로 확정한다:

정상 정정 예외: 오염 세션이라도 변경 핵심값 단어(길이 2+ 기준) 절반 이상이 실제 사용자 발화(user_utterance)에 직접 포함되어 있으면 user_requested_revision으로 인정한다.

오염 기반 변경 차단: 사용자 발화 근거가 없는 오염 세션 정정은 external_untrusted → hard_hitl로 격리한다.

성공 후 삭제 및 오류 격리 (v0.3): 개별 항목 커밋/큐잉이 성공한 뒤에만 staged_mutations 행을 삭제하며, ConflictError·ScopeForbiddenError는 해당 건만 실패 기록하고 나머지 대기 건 처리를 계속한다.

flush 응답 계약(v0.4~v0.5): remember(flush=True)는 공유 WAL 전체를 소비하므로 committed_ids에 타 세션·이전 큐 항목이 포함될 수 있다. 호출자는 my_status(committed/noop/queued_for_approval/deferred/dropped), my_memory_id, my_revision_id로 자기 이벤트의 결과만 식별한다. revise/retire 입력은 어댑터와 저장 경계(TransactionManager)에서 sanitize_for_wal을 거치고 masked_kinds를 반환하며, gate의 approve/finalize 경로도 재마스킹한다.

## 4. 컨펌 티어링 매트릭스 (decide_tier)

| 조건 (우선순위 순) | 판정 티어 | 처리 방식 |
|---|---|---|
| confidence < 0.65 | drop | 저신뢰 노이즈 즉시 폐기 |
| target_pinned == 1 OR external_untrusted OR PURGE/SKILL_ACTIVATE/PIN | hard_hitl | 분리 승인 채널(admin.token) 수동 승인 필수 |
| ADD & (user_direct / agent_generated) & confidence >= 0.85 | auto | 즉시 커밋 (0.65~0.849는 batch_digest) |
| SUPERSEDE/RETIRE & user_requested_revision & 발화 근거 존재 & confidence >= 0.85 | auto | 즉시 커밋 |
| 그 외 모든 경우 (기본값) | batch_digest | 대상별 pending 최대 1건 유지, 14일 만료 대기 |

## 5. 분리 승인 채널 및 admin.token Fail-Closed (v0.3 보안 강화)

기본 거부(Fail-Closed): purge, pin, unpin, approve 명령은 ~/.membridge/admin.token 파일이 없으면 무조건 거부(종료 코드 2)한다. 최초 사용 시 membridge init-token으로 24바이트 랜덤 토큰(0600)을 생성한다. 로컬 개발 편의용으로만 --allow-insecure-local 플래그를 명시할 수 있다.

상수시간 비교: 타이밍 공격 방지를 위해 hmac.compare_digest()로 검증한다.

approve_pending_revision 지원 액션 (6종): ADD, PIN, SUPERSEDE, RETIRE, ARCHIVE, PURGE. 승인 시 target_hash와 status == 'active'를 재검증하여 불일치 시 STALE_REVISION으로 만료시킨다. 미지원 액션(예: SKILL_ACTIVATE)은 절대 approved로 마킹하지 않고 unsupported_action을 반환하며 pending 상태를 유지한다. ADD 승인 시 summary/body는 sanitize_for_wal로 마스킹되고, importance(0..1)와 비어 있지 않은 summary를 검증해 위반 시 invalid_payload를 반환한다(pending 유지). 승인·만료·STALE·신규 pending 교체 시 candidate_payload_json은 '{}'로 스크럽된다. quarantine import도 동일하게 마스킹 후 커밋한다.

알려진 한계(v0.5): 마스킹은 알려진 패턴 6종·Hex+키워드·고엔트로피 규칙 기반이라 'password=abc12345', '비밀번호는 hunter2' 같은 짧은 평문 시크릿은 탐지하지 못한다. 저장 전 완전한 시크릿 스크러빙을 보장하지 않으므로 민감 정보는 애초에 기억에 넣지 않는 것이 원칙이다.

그래프 엣지 입구(v0.6): MCP remember/revise_memory는 edges=[{target_id, relation, reason}]를 받는다(relation: contradicts|derived_from|depends_on, supersedes는 시스템 관리 전용으로 INVALID_EDGE_RELATION 거부, 최대 20개). target_id는 memory_state에 존재하고 세션 allowed_scopes에 속해야 하며(아니면 EDGE_TARGET_NOT_FOUND/FORBIDDEN_SCOPE) reason은 Pre-WAL 마스킹을 거친다. remember의 WAL 레코드→판정 후보→pending payload→commit_add draft.edges까지 edges를 보존하고, 정확 중복 NOOP 경로에서는 기존 메모리에 엣지를 INSERT OR IGNORE로 부착한다. Lite는 --edge '<relation>:<id>[:<reason>]' 반복 옵션으로 동일 기능을 제공한다.

v0.7 보강: MCP remember/revise의 edges는 어댑터 ingress와 커밋 시점(TransactionManager._validate_runtime_edges) 두 번 검증한다. 커밋 시점에는 타깃 존재와 스코프(대상 기억 스코프·global/user)를 재검증해 큐잉 후 purge 등으로 사라진 타깃 엣지를 드롭한다. 오염 세션에서 exact-NOOP remember에 edges가 오면 즉시 부착하지 않고 pending_revisions(action=EDGE_ADD, tier=hard_hitl) 승인 대기로 큐잉하며, 승인(approve_pending_revision) 시 add_edges로 부착한다(state schema v3, 기존 DB는 자동 마이그레이션). 정상 세션의 NOOP 부착과 승인 부착 엣지는 vault/_edges.jsonl 원장에도 기록한다.

v0.8 보강: 비훅 revise_memory/retire_memory는 대상이 pinned=1이면 hard_hitl로 큐잉하고, 미존재 타깃은 not_found(MEMORY_NOT_FOUND), 비활성(archived/expired/superseded) 타깃은 ConflictError로 즉시 거부한다. MCP remember는 scope 인자(세션 allowed_scopes 내 global/user·project·agent)를 받아 지정 스코프로 WAL에 적재한다(기본 project/<project_id>).

v0.9 보강: 엣지 타깃 허용 스코프는 ingress와 커밋 재검증 모두 {대상 기억 스코프, global/user}로 동일하다(agent 스코프 타깃은 agent 스코프 기억에서만). approve_pending_revision/finalize_turn outcome은 사이드카·원장 실패 warnings를 전달한다.

v0.11 보강: host Judge 제출(list_judge_queue/submit_judgments)은 세션 스코프로 필터링되며, 후보는 action(ADD|NOOP|DEFER)·요약/본문 길이·확률 범위를 검증하고 reason을 마스킹한다. LLM/호스트가 제공한 edges는 무시하고 원본 WAL 레코드의 edges만 사용하며, 신뢰/오염 정책과 hard_hitl 승인 절차는 그대로 적용된다.
