# membridge-full — MemBridge Full Mode (v0.5.0)

에이전트 비종속 로컬 장기기억 프레임워크의 **Full 모드** 배포 패키지입니다.
단일 작성자 로컬 데몬(`membridged`), MCP stdio 브리지(`membridge-mcp`), 관리자 CLI(`membridge`)를 제공합니다.
(Lite 모드는 Full과 완전히 분리된 `membridge-lite` 패키지이며, 현재 초안 상태입니다.)

## 진입점

| 명령 | 설명 |
|---|---|
| `membridged` | 단일 작성자 로컬 데몬 (UDS/TCP JSON-RPC, WAL 소비, GC, 프로필 자동 갱신, 무삭제 복구) |
| `membridge-mcp` | MCP(stdio) 브리지 — 10종 도구: `recall_index`, `get_memory`, `remember`, `revise_memory`, `retire_memory`, `finalize_turn`, `list_pending`, `search_archive`, `list_judge_queue`, `submit_judgments` |
| `membridge` | 관리자 CLI (`init-token`, `verify`, `reconcile`, `flush-wal`, `gc`, `reindex`, `rebuild-state`, `pin`, `unpin`, `purge`, `approve`, `quarantine`) |

## 핵심 기능

- **3분리 스토리지**: `vault/`(읽기 전용 감사 뷰) + `state.db`(런타임 상태) + `index.db`(FTS5 + 선택적 sqlite-vec).
- **단일 작성자·복구**: 부팅 시 writer 락 선획득(`--once` 포함), `state_events.jsonl` 줄별 SHA-256, `state_snapshot.json` schema 2 체크섬(손상·schema 1 다운그레이드 거부, 아카이브 폴백), tombstone 사이드카, 블루-그린 인덱스 재구축.
- **보안 게이트**: Pre-WAL 시크릿 마스킹, 오염(taint) 전파, pinned·오염 세션의 `hard_hitl` 격리, 세션 스코프 격리(`list_pending`·`flush=True` 배열 필터), admin 토큰 IPC 관리자 RPC로 데몬 상주 중 무중단 `pin/unpin/purge/approve`.
- **그래프 엣지**: `remember`/`revise_memory`의 `edges=[{target_id, relation, reason?}]`(`contradicts`, `derived_from`, `depends_on`, 최대 20, `supersedes` 거부), 커밋 시점 스코프 재검증, `vault/_edges.jsonl` 원장.
- **검색**: 한국어+영문 2-gram FTS5, RRF, `contradicts` 동반 반환, 선택형 임베딩(`ollama`/`openai`/`gemini`), `reindex` 명령과 임베딩 지문 불일치 감지(`reindex_required`).
- **Judge 모드**: `heuristic`(기본) / `host`(에이전트가 `list_judge_queue`·`submit_judgments`로 판정) / `openai_compatible`(호환 API, 일일 토큰 예산·타임아웃·재시도·휴리스틱 폴백).
- **GC 소프트 상한**: 초과분 중 보호 항목은 pending ARCHIVE로 이관하고 `over_limit_protected`로 보고.

## 설치

```bash
pip install membridge-full
# 또는 소스에서
cd packages/membridge-full && pip install -e .
```

## 설정 (`~/.membridge/config.yaml`)

기본값은 `src/membridge/default.yaml`입니다. 주요 항목:

```yaml
embedding:
  provider: "none"            # none | ollama | openai | gemini
  model_id: "default"
  dim: 1024
judge:
  mode: "heuristic"           # heuristic | host | openai_compatible
  daily_token_limit: 500000
  timeout_seconds: 30
  max_retries: 2
  wal_flush_interval_seconds: 60
  base_url: "http://127.0.0.1:11434/v1"
  model_id: ""
  api_key_env: "OPENAI_API_KEY"
```

`judge.mode: openai_compatible`는 OpenAI 호환 `/chat/completions`(로컬 Ollama의 `/v1` 포함)를 호출하며, 실패·예산 초과 시 휴리스틱으로 폴백합니다. `host` 모드는 API 키 없이 에이전트가 직접 판정합니다. 자세한 내용은 루트 `README.md`를 참고하세요.

## 개발 레이아웃

공용 코어는 `core/membridge/`가 단일 소스이며 `scripts/sync_core.py`로 vendoring합니다:

```bash
python scripts/sync_core.py          # core/ -> packages/*/src/membridge 복사
python scripts/sync_core.py --check  # 드리프트/고아 파일 검증 (CI용)
```

## 테스트

```bash
cd packages/membridge-full
PYTHONPATH=src python -m unittest discover -s tests -v
```

## 보안/알려진 한계

- Pre-WAL 마스킹은 알려진 패턴·고엔트로피 규칙 기반이며 짧은 평문 시크릿은 탐지하지 못합니다.
- `git.auto_commit_on_session_end`는 아직 미연결 설정입니다.
- 이벤트 아카이브(`state_events.<epoch>.jsonl`)는 무기한 보존됩니다(수동 정리).
- 같은 OS 사용자는 `admin.token`·`membridged.token`을 읽을 수 있어 토큰 게이트는 사고/우회 방지용입니다.
- agent 스코프 핀은 프로젝트별 `CORE_PROFILE.md`에 노출되지 않습니다.

## 라이선스

MIT
