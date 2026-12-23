<!-- Generated from MemBridge_Ch2_Daemon_Transactions_and_Integrity_v0.11.docx (Ch.2 v0.11). Do not edit by hand; edit the docx source and re-export. -->

# MemBridge Ch.2 — 단일 작성자 데몬, 크로스플랫폼 IPC 및 트랜잭션·무결성 (v0.11)

문서 버전: Ch.2 v0.11 (Judge 3모드, reindex CLI, state schema v4)

상위 문서: MemBridge_Design_Doc_v0.14

작성일: 2026-12-23

관련 모듈: src/membridge/daemon/{server.py, ipc.py, transactions.py}

## 1. 단일 작성자 데몬(membridged) 및 크로스플랫폼 IPC

다중 에이전트(Hermes, Claude Code, Cursor 등)가 동일 로컬 PC에서 동시에 실행될 때 DB 잠금 충돌이나 파일 훼손을 방지하기 위해 모든 쓰기를 단일 데몬(membridged)의 _write_lock으로 직렬화한다. 외부 인터넷 포트는 일절 열지 않으며, 운영체제에 따라 최적의 로컬 전송 계층을 자동 선택(transport = "auto")한다.

| 항목 | Unix / macOS (transport = "unix") | Windows / TCP 폴백 (transport = "tcp") |
|---|---|---|
| 배타적 파일 락 | fcntl.flock(LOCK_EX \| LOCK_NB) | msvcrt.locking(LK_NBLCK, 1) |
| 엔드포인트 | run/membridged.sock (AF_UNIX, 0600) | 127.0.0.1:<ephemeral> + run/membridged.port |
| 클라이언트 인증 | 소켓 파일 소유자 권한(0600) | 32바이트 랜덤 run/membridged.token + hmac.compare_digest |
| 클라이언트 자동 탐색 | MemBridgeIPCClient.from_run_dir(run_dir)가 OS·파일 존재 여부로 자동 연결 및 지수 백오프 재시도(50ms → 400ms, 최대 3초) |  |

### 1.1 기동 시퀀스 및 백그라운드 유지보수 루프

배타적 락 획득: run/membridged.lock 점유 실패 시 DaemonLockError를 발생시킨다. 락 경합 패자 membridged 프로세스는 승자의 run/ 런타임 파일을 삭제하지 않고 DAEMON_ALREADY_RUNNING(JSON, 종료 코드 1)으로 명확히 종료하며, 클라이언트 역할은 membridge-mcp(BoundSession)와 IPC 클라이언트가 수행한다.

잔여 엔드포인트 정리 및 바인딩: Unix는 SIGKILL 잔여 소켓을 unlink()한 뒤 0600 권한으로 bind()한다. TCP는 127.0.0.1:0 바인딩 후 포트·토큰 파일을 기록한다.

부팅 점검: reconcile_on_startup() → flush_wal() → run_gc_all_scopes() → render_core_profile(default, total_token_budget 포함). --once 옵션 시 1회 실행 후 종료한다.

주기 루프(_maintenance_loop): 5초 간격 체크로 judge.wal_flush_interval_seconds(기본 60초)마다 WAL 소비, gc.interval_seconds(기본 300초)마다 전체 스코프 GC 및 만료 pending 정리를 _write_lock 하에 수행한다.

### 1.2 JSON-RPC 2.0 메서드 및 에러 코드 매핑

관리/시스템: ping, verify, flush_wal, run_gc, bind_session

세션 바인딩 필수(session_id): recall_index, get_memory, remember, revise_memory, retire_memory, finalize_turn, list_pending, search_archive

에러 코드 복원: 401 → PermissionError (TCP 토큰 불일치), 403 → ScopeForbiddenError (타 스코프 접근), 409 → ConflictError (상태 경합), 500 → RuntimeError

CLI 동시성 규약 (v0.4~v0.8): membridge verify | flush-wal | gc는 데몬 실행 중이면 IPC로 직렬 위임한다(호출 timeout 최대 30초). pin | unpin | purge | approve도 v0.8부터 admin token을 실은 IPC 관리자 RPC(admin_pin/admin_unpin/admin_purge/admin_approve)로 무중단 위임된다. 파일 락을 직접 잡는 rebuild-state | quarantine import는 데몬이 락을 보유한 동안 DAEMON_RUNNING(종료 코드 5)으로 거부하며, 데몬 미실행 시에는 CLI가 동일한 run/membridged.lock을 획득한 뒤 실행하고 종료 시 해제한다. membridge-lite도 모든 명령에서 동일한 writer 락을 획득(최대 5초 대기, 실패 시 JSON DAEMON_RUNNING exit 5)하며, Full 홈(admin.token 존재)에서는 purge/pin에 --approve-token을 요구한다(없으면 exit 2). sqlite3.OperationalError는 JSON DB_BUSY(exit 6)로 반환한다.

## 2. 트랜잭션 엔진 (TransactionManager) 4종 연산

모든 쓰기는 Vault 원자적 쓰기 → state.db BEGIN IMMEDIATE 트랜잭션 → state_events.jsonl fsync 기록 → index.db 반영 순서로 진행한다.

이벤트 로그 순서: state_events.jsonl은 state.db 커밋 이후 fsync 기록되므로(Ch.1 §5) 커밋 직후 크래시 구간에서는 importance/trust_level이 기본값으로 복원될 수 있다는 비원자성 창이 존재한다.

| 연산 | 핵심 가드 및 멱등성 | 부수 효과 및 색인 갱신 |
|---|---|---|
| commit_add | wal_commits.idempotency_key 중복 조회 시 기존 memory_id 반환(idempotent_replay=True) | kind 접두사 ID 생성, memory_moc/edges 삽입, CREATE 이벤트(importance·trust·taint 포함), 임베딩 계산 후 active_memories 업서트 |
| revise_memory | request_id 재시도 보호, allowed_scopes 검증, UPDATE ... WHERE id=? AND status='active'(rowcount != 1 시 ConflictError 롤백) | 원본 kind 접두사·pinned·importance·taint_flags·valid_from·moc_refs·나가는 엣지(supersedes 제외)·들어오는 depends_on 엣지 승계, synthesis stale 전파, pinned일 때 profile_version 증가, 구 원자는 순수 본문만 archive로 이동 |
| retire_memory | target_status in (archived, expired), request_id 멱등성, allowed_scopes, 단일 행 active 조건 | tombstones(reason='retired') 삽입, synthesis stale 전파, pinned일 때 profile_version 증가, 순수 본문만 archive 색인 이동 |
| purge_memory | purge_jobs 단계 기록으로 중단 후 부팅 시 자동 재개 가능 | 하단 §4 연쇄 완전 삭제 참조 (active + archive 모두 재색인, 시크릿 바이트 0잔존) |

## 3. 부팅 무삭제 복구 (reconcile_on_startup)

백업 복원이나 다른 기기에서의 git pull로 DB에 없는 파일이 생겼을 때, 데몬은 절대 파일을 자동 삭제하지 않는다.

.staging/*.tmp 정리: 크래시로 남은 임시 파일을 삭제한다.

미완료 purge 재개: purge_jobs WHERE stage != 'done' 작업을 이어서 완수한다.

미등록 파일 격리: memory_state.source_path 및 tombstones.id에 없는 .md 파일을 vault/_quarantine/로 이동해 사용자가 membridge quarantine import/discard로 직접 결정하게 한다.

부팅 해시 검증 (v0.3 통합): verify_vault()를 자동 호출해 변조·누락 파일을 즉시 색인에서 제거한다. 상태가 바뀐 스코프의 CORE_PROFILE.md도 함께 재렌더된다.

index.db 양방향 동기화: DB에는 없지만 색인에 남은 행을 제거하고, 누락되거나 updated_at이 뒤처진 active 행을 순수 본문 기준으로 업서트한다.

만료 대기열 정리: 14일 TTL을 초과한 pending_revisions를 expired로 전이한다.

## 4. 연쇄 완전 삭제 (purge_memory) 및 아카이브 보존 패치 (v0.3~v0.4)

시크릿이 실수로 저장되었을 때 SQLite DELETE만으로는 프리리스트나 FTS5 세그먼트, WAL 파일에 평문 바이트가 잔존한다. 이를 차단하기 위해 4단계 물리 삭제를 수행한다.

```text
1. purge_jobs(stage='queued') + tombstones(reason='purged') 선커밋
2. Vault 원본 .md 파일 unlink()
3. state.db 고아 정리(memory_edges, synthesis_sources, pending_revisions,
   staged_mutations, wal_commits.result_memory_id=NULL, memory_state)
   -> secure_delete=ON + VACUUM + PRAGMA wal_checkpoint(TRUNCATE)
4. index.db 블루-그린 재생성 (index.new.db 생성 -> sidecar unlink -> os.replace)
   - status='active' AND integrity_status='ok'  -> active_memories (+ active_vec)
   - status IN ('superseded','expired','archived') -> archive_docs (+ archive_fts)  [v0.3 패치]
5. purge_jobs(stage='done') + state_events.jsonl PURGE 기록 + Git/백업 한계 경고 반환
```

외부 잔존 고지: Git 커밋 이력, 원격 저장소, 기존 일일 백업 스냅샷은 자동 삭제되지 않으므로 유출된 API 키/비밀번호는 반드시 즉시 폐기(Revoke)해야 한다.

v0.5 보강: 존재하지 않는 ID에 대한 수동 purge는 not_found(무부작용)로 종료하고, 재개 중인 job(job_id 지정)은 행이 없어도 계속 진행한다. purge는 target의 pending 행을 삭제하고 비대기 pending payload까지 '{}'로 스크럽한다. 블루-그린 재색인은 Windows 파일 공유 위반 시 백오프(5회) 재시도 후 finally에서 반드시 index 연결을 재수립해, replace가 실패해도 실행 중 데몬이 계속 동작한다(purge_jobs는 state_cleaned로 재개 대기). 승인·만료·재시도 실패·신규 pending 교체 시에도 candidate_payload_json을 스크럽한다.

v0.6 보강: purge는 대상 ID의 vault/_tombstones/<id>.json 사이드카도 함께 삭제한다. reconcile_on_startup은 마지막 단계에서 이벤트 스냅샷/로테이션(1000줄 초과 시)을 수행하고, rebuild-state는 Ch.1 §5의 사이드카·스냅샷 적용 순서를 따른다. Lite의 membridge-lite reconcile도 동일 공용 재조정 루틴을 호출한다.

v0.7 보강: purge_memory는 완료 후 스냅샷을 갱신(compact_events force)하고 vault/_edges.jsonl에서 대상 참조를 제거하며 snapshot_refreshed를 반환한다. rebuild-state는 이벤트 재생 후 존재하지 않는 id를 가리키는 dangling edge를 정리한다. Lite reconcile·quarantine은 Full 코어를 기반으로 Lite 단계에서 구현한다.

v0.8 보강: membridged main은 MemBridgeDaemon 생성 전에 writer 락을 획득하고 --once도 동일 락을 사용한다(락 패자는 상태 파일을 만들지 않고 종료). IPC 서버는 사전 획득 락을 공유한다. IPC admin_pin/admin_unpin/admin_purge/admin_approve가 admin.token 상수시간 비교(fail-closed)로 무중단 관리자 명령을 처리하며, CLI는 데몬 상주 시 해당 명령을 IPC로 위임한다. purge/retire의 사이드카·원장 실패는 warnings 배열로 반환한다.

v0.9 보강: IPC 세션 레지스트리는 상한(기본 256, LRU 축출)을 가지며 stdio 어댑터는 Unbound session 오류 시 자동 재바인딩한다. CLI 관리자 위임은 데몬이 응답한 인증 오류를 DAEMON_RUNNING으로 숨기지 않고 ADMIN_TOKEN_REQUIRED(exit 2)로 보고한다. purge_memory는 rotate 없이 스냅샷만 갱신해 아카이브 파일을 만들지 않는다.

v0.11 보강: WALConsolidator는 judge_fn 주입 외에 host_deferred(host 모드, judge_queue 적재)와 openai_compatible LLM Judge를 지원한다. MembridgeDaemon은 judge.mode에 따라 heuristic|host|openai_compatible을 선택하고, `membridge reindex [--dry-run]`은 데몬 락을 잡은 오프라인 명령으로 블루-그린 재색인을 수행한다(실패 시 기존 인덱스 유지).

## 5. 무결성 감시 (verify_vault & 읽기 시점 검증)

원본 무수정 원칙: 사용자가 Vault 파일을 직접 고쳐 sha256 != verified_hash가 되어도 데몬은 절대 원본 파일을 덮어쓰지 않고 integrity_status = 'hash_mismatch'로만 마킹해 사용자 편집을 보존한다.

이중 차단 (v0.3): verify_vault() 배치 점검뿐만 아니라, get_memory() 읽기 시점에도 실시간 SHA-256 해시를 검증한다. 불일치 또는 파일 누락 감지 시 즉시 active_memories·active_vec에서 제거하고 INTEGRITY_BLOCKED 상태와 body: null을 반환한다.
