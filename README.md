# MemBridge

[![CI](https://github.com/kimkibon/membridge-memory/actions/workflows/ci.yml/badge.svg)](https://github.com/kimkibon/membridge-memory/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-3776AB.svg)

**에이전트 비종속 로컬 장기기억 프레임워크** — AI 에이전트(Claude Code, Hermes 등)가 프로젝트·사용자 기억을 내 PC에서 안전하게 검색·저장·개정·폐기할 수 있게 해주는 MCP 서버 + 단일 작성자 데몬입니다.

배포는 단일 패키지 **`membridge`** 입니다. 초기 초안이던 `membridge-lite`(daemon-less CLI)는 폐기했고, 공용 코어 벤더링(`core/` → `packages/`)도 제거해 `src/membridge`가 유일한 소스입니다.
모든 기억은 로컬에 저장되며, 외부 API는 선택적으로만 사용합니다(임베딩/Judge를 켤 때만).

## 목적과 로드맵

MemBridge는 **비서형 AI**가 사용자를 이해하도록 만드는 장기기억 기반입니다. 우선순위는 "질문에 답하는 검색기"보다 "사용자를 기억하는 비서"입니다.

1. **기억을 쌓는다** — 대화·결정·선호·프로젝트 사실을 에이전트가 안전하게 저장·개정·폐기한다. (현재 구현의 중심)
2. **결정을 분석한다** — 왜 그 선택을 했는지, 어떤 대안을 버렸는지(`contradicts`/`supersedes` 계보, 근거 엣지)를 추적한다.
3. **사용자를 파악한다** — 반복되는 선호·판단 패턴을 요약(`pinned`/`CORE_PROFILE.md`, synthesis)해 사용자 모델을 만든다.
4. **AI를 사용자의 분신처럼 쓴다** — 사용자의 맥락·판단 기준을 공유하는 대리 에이전트로 동작한다.

현재 단계(1~2)에서 신뢰 경계(`trust_level`·taint·승인 티어)와 복구 가능한 단일 작성자 스토리지가 우선이며, 3~4단계 기능(synthesis 워커, 결정 분석/프로필 합성)은 이 기반 위에 올라갑니다.

## 주요 특징

- **3분리 스토리지**: 사람이 읽는 `vault/`(관리 마크다운, frontmatter에 거버넌스 메타 스냅샷) + 런타임 상태 `state.db`(SQLite) + 검색 인덱스 `index.db`(FTS5 + 선택적 sqlite-vec).
- **단일 작성자 데몬**: `membridged`가 writer 락을 선획득하고 WAL을 직렬 소비. 파일 락·관리자 RPC·`--once`까지 동일 락으로 보호합니다. IPC 연결은 연결당 스레드 + 30초 유휴 타임아웃.
- **MCP 도구 11종**: `recall_index`, `get_memory`, `remember`, `revise_memory`, `retire_memory`, `finalize_turn`, `reset_session`, `list_pending`, `search_archive`, `list_judge_queue`, `submit_judgments`. `revise_memory`는 `decision` 부분 갱신(chosen/alternatives/rationale/revisit_if 등, 기존 decision과 병합)을 지원하고, `reset_session`은 새 대화 시작 시 세션 오염(taint) 표시를 초기화합니다.
- **검색**: 한국어+영문 2-gram FTS5, RRF, `contradicts` 계보 동반 반환, 스코프 사전 필터, 선택형 임베딩(`ollama`/`openai`/`gemini`). 질의는 불용어 제거 후 FTS5 OR 질의로 완화해 질문형 문장도 회수되며, `scripts/eval_retrieval.py`로 recall@k를 측정합니다(CI 게이트).
- **결정 기억(`kind="decision"`)**: 상황·선택·버린 대안·근거·재검토 조건을 1급 `decision` kind로 저장합니다(state schema v5 `decision_json` + vault frontmatter, 구버전 DB 자동 마이그레이션). 구조화 필드가 검색 인덱스에 포함되어 "왜 이렇게 정했지 / 무엇을 버렸지" 질의가 선택·대안·재검토 조건을 함께 회수하고, `recall_index(kinds=["decision"])`로 필터링합니다. `scripts/eval_decisions.py`(결정 10 + 원자 4, 질의 16)로 recall과 필드 회수율을 CI 게이트합니다.
- **복구·무결성**: `state_events.jsonl` 줄별 SHA-256, `state_snapshot.json` schema 2 체크섬(손상/다운그레이드 시 아카이브 폴백), tombstone 사이드카, `rebuild-state` 오프라인 복구. 손상된 WAL 줄은 `stm_queue.corrupt.jsonl`로 격리하고, purge 시 해당 기억을 만든 WAL 원문 줄과 `judge_queue` 레코드까지 제거하며, 소비 완료된 WAL은 1 MiB(`judge.wal_rotate_bytes`)에서 회전합니다. 부팅 reconcile이 active·archive 색인을 모두 대사합니다.
- **보안**: Pre-WAL 시크릿 마스킹, 오염(taint) 전파, pinned 대상·오염 세션의 `hard_hitl` 승인 격리, 세션 스코프 격리, admin 토큰 기반 관리자 RPC. `remember`는 기본 `role="agent"`(`agent_generated`, 휴리스틱 모드에서 승인 대기)이며 사용자 발화를 옮길 때만 `role="user"`(`user_direct`)를 명시합니다. `recall_index`·`search_archive`·`remember` 충돌 감지·`CORE_PROFILE.md`는 기본적으로 `external_untrusted`/tainted 기억을 제외하며, 사용자가 외부 출처 확인을 명시적으로 요청한 경우에만 `include_untrusted=True`로 열람합니다(열람 시 세션 오염 전파). 프로젝트 세션에서 에이전트(`role="agent"`)가 `global/user`로 기억을 승격·작성하면 자율 커밋하지 않고 `GLOBAL_SCOPE_APPROVAL_REQUIRED`와 `hard_hitl` ADD 승인 대기로 보냅니다. 명시적 사용자 발화(`role="user"`)만 직접 커밋 경로를 허용합니다.
- **Judge 3모드**: `heuristic`(기본) / `host`(에이전트가 직접 판단해 제출) / `openai_compatible`(OpenAI 호환 API, `provider: openai_compatible|ollama|openai|gemini`, 관련 기억 top-5 컨텍스트 동봉, 일일 토큰 예산·타임아웃·지수 백오프 재시도). **실패 정책(DEFER)**: 예산 초과·호출 실패·깨진 출력은 저품질 `heuristic` 요약을 커밋하지 않고 원문을 `deferred_judge` 대기열에 보존하며(state schema v6, WAL 회전과 무관), `membridge flush-wal --retry-deferred [--limit N]`로 재판정합니다. `meta.judge_deferred_count`로 노출됩니다.
- **판단 기준 합성 (`kind="synthesis"`, 3단계)**: 스코프의 활성 결정(비오염·비외부)에서 반복 판단 기준을 합성합니다(`membridge synthesize --scope ... [--dry-run]`). heuristic은 결정들에 2건 이상 반복 등장하는 기준어를 결정론적으로 추출하고, LLM 모드(`judge.mode=openai_compatible`)는 같은 provider·토큰 예산을 재사용하며 실패 시 heuristic 폴백 없이 `deferred`를 반환합니다. 결과는 `kind='synthesis'` 승인 대기(`batch_digest`)로만 저장되고, 승인 시 `synthesis_sources`(소스 결정+빌드 시 해시)·`derived_from` 엣지·Vault frontmatter(`derived_from`)가 남아 근거 추적이 가능합니다. heuristic 모드는 보조용(오프라인·저비용)이며 실사용 판단 기준 품질은 LLM 모드(`judge.mode=openai_compatible`)를 권장합니다. 소스가 개정/폐기/삭제되면 합성은 `is_stale`로 표시되며 프로필 `CORE_PROFILE.md`의 "Judgment Criteria (synthesis)" 섹션에 반영됩니다. `scripts/eval_synthesis.py`로 CI 게이트합니다.
- **비서 모드 (`--mode assistant`, cycle 4)**: `membridge-mcp --mode assistant [--domains work,finance,...]` 로 바인딩하면 허용 스코프가 `global/user`, `agent/<id>`, 지정한 `domain/<area>`(기본 6종: work/finance/health/relationships/learning/daily)로 제한됩니다. 기본 `remember` 스코프는 `global/user`이며, `project/*` 등 비허용 스코프는 `FORBIDDEN_SCOPE`(403)로 차단됩니다. 데몬이 재시작되어 IPC 포트가 바뀌어도 MCP 어댑터가 `run/`을 다시 읽어 자동 재연결합니다.
- **임베딩 모델 변경 감지**: 인덱스에 모델/차원 지문을 저장하고 불일치 시 `reindex_required`로 알리며, `membridge reindex`로 블루-그린 재색인합니다.

## 요구 사항

- Python 3.11 이상 (3.14.9에서 테스트)
- Windows / macOS / Linux (Unix 소켓이 없으면 Windows는 127.0.0.1 TCP + 토큰)
- Docker 불필요 — 로컬 에이전트와 같은 PC에서 실행하는 것을 전제로 합니다.

## 설치

### 소스에서 설치 (현재 main, 개발)

```bash
git clone https://github.com/kimkibon/membridge-memory.git
cd membridge-memory
pip install -e .
# 하이브리드(임베딩) 검색도 쓸 때만: pip install -e ".[vec]"
```

### GitHub Releases의 wheel 사용 (v0.6.0)

```bash
pip install https://github.com/kimkibon/membridge-memory/releases/download/v0.6.0/membridge-0.6.0-py3-none-any.whl
# 하이브리드(임베딩) 검색 extra 포함:
# pip install "membridge[vec] @ https://github.com/kimkibon/membridge-memory/releases/download/v0.6.0/membridge-0.6.0-py3-none-any.whl"
```

새 버전은 [Releases](https://github.com/kimkibon/membridge-memory/releases) 페이지에서 파일명을 확인하세요.

> 기본 FTS 검색은 `sqlite-vec` 없이 동작합니다. 임베딩(`ollama`/`openai`/`gemini`)을 켤 때만 `vec` extra를 설치하세요.

### 설치 직후 선택할 것 (로컬 / 클라우드 / 사용 안 함)

MemBridge는 **아무 선택 없이도 FTS 키워드 검색 + heuristic 판정**으로 바로 동작합니다. 외부 API 키나 Ollama가 꼭 필요한 것은 아닙니다. 아래 두 영역은 설치 시 사용자가 직접 고르는 값이며, `membridge setup` 마법사(대화형) 또는 플래그(비대화형)로 명시적으로 선택합니다.

| 영역 | 선택지 | `setup` 값 | 동작·주의 |
|---|---|---|---|
| 임베딩(하이브리드 검색) | 사용 안 함 | `--embedding none` (기본) | FTS 키워드 검색만, 외부 전송 없음 |
| | 로컬 Ollama | `--embedding ollama` | 기본 `qwen3-embedding:0.6b` (`dim 1024`; 4b/8b·`bge-m3` 선택 가능), 데이터 로컬 유지 |
| | 클라우드 OpenAI | `--embedding openai` | 기본 `text-embedding-3-large` (`dim 3072`; `--embedding-dim 1536` 축소 가능), 검색어·기억 텍스트를 OpenAI로 전송 |
| | 클라우드 Gemini | `--embedding gemini` | 기본 `gemini-embedding-2` (`dim 3072`; 768/1536 축소 가능), 검색어·기억 텍스트를 Google로 전송 |
| Judge(기억 추출/합성) | heuristic | `--judge heuristic` (기본) | 로컬 규칙, 외부 호출 없음 |
| | host (에이전트가 판정) | `--judge host` | MemBridge API 키 불필요, 에이전트가 `list_judge_queue`/`submit_judgments` 처리 |
| | 로컬 Ollama LLM | `--judge ollama` | 기본 `qwen3.5:4b` (`qwen3.5:9b`·`qwen3:8b` 선택 가능), 데이터 로컬 유지 |
| | 클라우드 OpenAI | `--judge openai` | 기본 `gpt-6.2-sol` (플래그십 `gpt-6.3-astra` 선택 가능), 마스킹된 기억 텍스트를 OpenAI로 전송 |
| | 클라우드 Gemini | `--judge gemini` | 기본 `gemini-4-neon` (`gemini-4-carbon`·`gemini-helium` 선택 가능), 마스킹된 기억 텍스트를 Google로 전송 |

**기본 모델은 고정이 아닙니다 — 항상 직접 지정할 수 있습니다.** 대화형 `membridge setup`은 각 provider 선택 후 추천 모델 목록과 함께 모델 ID를 직접 입력받고(Enter=기본값), 비대화형은 아래 플래그로 임의의 모델 ID/차원을 지정합니다. 프리셋 기본값은 2026년 12월 기준 최신 계열로 맞춰 두었지만, 공급자에 새 모델이 올라오면 `--embedding-model`, `--embedding-dim`, `--judge-model`로 즉시 바꿀 수 있습니다.

```bash
# 대화형 마법사 (터미널): provider + 모델 ID 직접 입력
membridge --home ~/.membridge setup

# 비대화형 예시 (에이전트가 사용자 선택을 받은 뒤 실행)
membridge --home ~/.membridge setup --embedding none --judge heuristic
membridge --home ~/.membridge setup --embedding ollama --judge ollama
membridge --home ~/.membridge setup --embedding openai --judge openai
membridge --home ~/.membridge setup --embedding gemini --judge gemini
membridge --home ~/.membridge setup --embedding openai --judge host --dry-run

# 최신/원하는 기본 모델 직접 지정 (임베딩 모델·차원, Judge 모델)
membridge --home ~/.membridge setup --embedding openai --embedding-model text-embedding-3-large --embedding-dim 1536 \
  --judge gemini --judge-model gemini-4-carbon
membridge --home ~/.membridge setup --embedding ollama --embedding-model qwen3-embedding:4b --embedding-dim 2560 \
  --judge ollama --judge-model qwen3.5:9b --daily-token-limit 200000
```

- 모델/차원/base_url 변경: `--embedding-model`, `--embedding-dim`, `--embedding-base-url`, `--judge-model`, `--judge-base-url`, `--daily-token-limit`.
- 클라우드 API 키는 **값이 아니라 환경변수 이름만** 저장합니다(`--embedding-api-key-env OPENAI_API_KEY`, `--judge-api-key-env GEMINI_API_KEY` 등). 키 값을 채팅·config·로그에 입력하지 말고, 본인 셸/시크릿 저장소에 환경변수로 두세요. 미설정 시 `warnings`에 변수 이름만 알려줍니다.
- 기존 `config.yaml`이 있으면 무단으로 덮어쓰지 않고 `--force` 시 타임스탬프 백업(`config.yaml.bak.<시각>`)을 남깁니다. `--dry-run`은 파일을 쓰지 않고 선택 결과와 미리보기만 출력합니다.
- `setup`은 홈/설정만 준비합니다. 이어서 `verify → reconcile → init-token --quiet → (임베딩 켠 경우) reindex → membridged` 순으로 진행하세요. `init-token --quiet`는 토큰 값을 출력하지 않고 `admin.token` 파일에만 저장합니다.

## 빠른 시작

```bash
# 0) 검색/임베딩/Judge 선택 (기본: --embedding none --judge heuristic)
membridge --home ~/.membridge setup --embedding none --judge heuristic

# 1) 홈 초기화 및 관리자 토큰 (--quiet는 값을 출력하지 않음)
membridge --home ~/.membridge verify
membridge --home ~/.membridge reconcile
membridge --home ~/.membridge init-token --quiet

# 2) 데몬 실행 (별도 터미널 또는 백그라운드)
membridged --home ~/.membridge

# 3) 에이전트 MCP 설정 예시 (.mcp.json)
{
  "mcpServers": {
    "membridge": {
      "command": "membridge-mcp",
      "args": ["--home", "~/.membridge", "--project", "my-project"],
      "env": {}
    }
  }
}
```

에이전트에게는 `skills/membridge/SKILL.md`를 스킬로 제공하세요(wheel에는 `membridge/skills/membridge/SKILL.md`로 포함됨). 비서형 사용에서는 사용자가 직접 말한 사실·선호를 `remember(role="user")`로, 에이전트가 추론·요약한 내용을 기본값(`role="agent"`)으로 저장하는 것이 기본 정책입니다.

## MCP 도구

| 도구 | 용도 |
|---|---|
| `recall_index(query, kinds?, limit?)` | 1단계 요약 검색(RRF, `conflict_with`/`contradicts` 동반) |
| `get_memory(ids)` | 2단계 본문 로드(읽기 시점 SHA-256 검증, 변조본 차단) |
| `remember(content, ..., force, flush, edges, scope, role, kind, decision)` | 신규 기억 큐잉(WAL) 또는 즉시 반영, 충돌 시 `needs_revise`. `role="agent"`(기본) 또는 `"user"`. `kind="decision"`이면 `decision={chosen, context?, alternatives?: [{option, why_not}], rationale?, revisit_if?}` 필수 |
| `revise_memory(request_id, target_id, new_summary, new_body, reason, edges?, decision?)` | 기존 기억 개정(훅 지원 시 staged, 미지원 시 승인 대기). `decision`으로 구조화 결정 필드 부분 병합 갱신 |
| `retire_memory(request_id, target_id, reason, target_status)` | 기억 보관/폐기 |
| `finalize_turn(tainted?, user_utterance?, user_event_id?)` | 턴 종료 훅: staged 개정 확정 |
| `reset_session()` | 새 대화 시작 시 서버 측 세션 오염(taint) 표시 초기화(기억 불변) |
| `list_pending(tier?, limit?)` | 세션 스코프로 필터된 승인 대기 목록 |
| `search_archive(query, include_superseded?, limit?)` | 보관/대체 이력 검색 |
| `list_judge_queue(limit?)` | host Judge 모드: 판정 대기 WAL 레코드 조회 |
| `submit_judgments(items)` | host Judge 모드: ADD/NOOP/DEFER 후보 제출 |

- 모든 MCP 도구에는 `ToolAnnotations`(`readOnlyHint`/`destructiveHint`/`idempotentHint`/`openWorldHint`)가 부착됩니다. 읽기 도구(`recall_index`, `get_memory`, `list_pending`, `list_judge_queue`, `search_archive`)는 `readOnlyHint=true`, `revise_memory`/`retire_memory`는 `destructiveHint=true`로 호스트가 자동 승인/주의 도구를 구분할 수 있습니다.

## 관리자 CLI

```text
membridge init-token [--quiet] | setup | verify | reconcile | flush-wal | gc | reindex [--dry-run]
          rebuild-state | purge <id> | pin <id> | unpin <id>
          status | review (TTY) | ingest --source-ref <ref> [--file|--text]
          service {install,status,uninstall} [--dry-run] [--windows-method startup|schtasks]
          approve <revision_id> --scope <scope> | quarantine {list|import|discard}
          synthesize --scope <scope> [--dry-run] | eval <dataset.json> [--source active|archive|both]
```

- `verify`, `flush-wal`, `gc`, `pin`, `unpin`, `purge`, `approve`, `synthesize`, `eval`는 데몬 실행 중이면 IPC로 무중단 위임됩니다(`pin/unpin/purge/approve/synthesize/eval`은 `--approve-token` 필요; `eval`은 서브커맨드 뒤 `--approve-token`도 허용).
- `rebuild-state`, `reindex`, `quarantine import`는 데몬을 중지한 뒤 실행합니다(실행 중이면 `DAEMON_RUNNING`, exit 5).
- `status`: 데몬 실행 여부(transport/port·socket), active/archived/pending 건수, embedding/judge provider, 최근 스냅샷·무결성 상태를 JSON으로 출력.
- `review`: TTY 전용 대화형 승인 CLI. 번호로 항목을 고르고 `[a]pprove / [r]eject / [s]kip` 처리하며, 사용자가 a/r을 직접 입력한 시점에만 `~/.membridge/admin.token`을 자동 로드해 데몬 IPC(`admin_approve`/`admin_reject`)로 반영합니다. 비대화형 `approve`의 `--approve-token` fail-closed 계약은 그대로입니다.
- `ingest`: 로컬 노트/메일 원문을 `--source-ref` 멱등키로 중복 방지 적재(Pre-WAL 마스킹). `--author self`는 `user_direct`, `--author external`은 `external_untrusted`+taint로 분류됩니다.
- `taint.idle_ttl_seconds` 기본값은 `0`(비활성)이며 새 대화 시작 시 `reset_session`이 표준 경로입니다.

### 로컬 커넥터·자동 기동

- `connectors/watch_notes.py`: 로컬 마크다운/텍스트 폴더(Obsidian vault 등) 신규·변경 파일을 SHA-256 `source_ref` 중복 방지와 마스킹 적재로 `membridge ingest`에 연결(`connectors/README.md`).
- `membridge service install|status|uninstall [--dry-run]`: Windows 시작프로그램/작업 스케줄러, macOS launchd, Linux systemd --user 로그인 자동 기동 설정(표준 라이브러리만 사용; `scripts/service_setup.py`와 동일 로직).

- `init-token --quiet`: `admin.token`만 생성하고 토큰 원문은 stdout에 출력하지 않습니다.
- `setup`: 첫 실행/재설정 마법사. 임베딩(`none|ollama|openai|gemini`)과 Judge(`heuristic|host|ollama|openai|gemini`)를 선택해 `config.yaml`을 생성합니다. 플래그 없이 TTY에서 실행하면 대화형으로 묻고, 에이전트/스크립트에서는 `--embedding ... --judge ...`로 비대화형 실행합니다(`--dry-run`, `--force` 지원).

### 클라우드 임베딩/Judge 설정 예시

```yaml
# 둘 다 클라우드(OpenAI/Gemini) 조합 가능 — 위 setup --embedding openai --judge gemini로도 생성됩니다.
embedding:
  provider: "openai"          # none | ollama | openai | gemini
  model_id: "text-embedding-3-large"
  dim: 3072                    # 1536 등으로 축소 가능 (--embedding-dim)
  base_url: "https://api.openai.com/v1"
  api_key_env: "OPENAI_API_KEY"   # 값이 아니라 환경변수 '이름'
  timeout_seconds: 30
judge:
  mode: "openai_compatible"   # heuristic | host | openai_compatible (mode 별칭 ollama/openai/gemini 허용)
  provider: "gemini"          # openai_compatible | ollama | openai | gemini
  model_id: "gemini-4-neon"   # 더 높은 품질: gemini-4-carbon
  base_url: "https://generativelanguage.googleapis.com/v1beta/openai"
  api_key_env: "GEMINI_API_KEY"   # 값이 아닌 환경변수 이름
  daily_token_limit: 200000
  timeout_seconds: 60
  max_retries: 2
  wal_flush_interval_seconds: 15
taint:
  idle_ttl_seconds: 0
```

클라우드 모드에서는 검색어/마스킹된 기억 텍스트가 선택한 공급자로 전송됩니다. API 키는 `OPENAI_API_KEY`/`GEMINI_API_KEY` 같은 환경변수로 셸/시크릿 저장소에 두고, `config.yaml`·대화·로그에는 변수 이름만 남기세요.

### 100% 로컬 Ollama 설정 예시

```yaml
embedding:
  provider: "ollama"
  model_id: "qwen3-embedding:0.6b"   # dim 1024; 8b는 4096 (--embedding-model/--embedding-dim)
  dim: 1024
  base_url: "http://127.0.0.1:11434"   # /api/embed 자동 사용
judge:
  mode: "ollama"            # openai_compatible 경로 활성화 (mode 필수)
  provider: "ollama"
  model_id: "qwen3.5:4b"    # 최신 로컬 LLM; 9b 등으로 변경 가능
  base_url: "http://127.0.0.1:11434"   # /v1/chat/completions 로 자동 정규화
  daily_token_limit: 200000
  timeout_seconds: 60
  max_retries: 2
  wal_flush_interval_seconds: 15
taint:
  idle_ttl_seconds: 0       # 유휴 taint 자동 해제 비활성
```

### 검색 품질 평가 (`membridge eval`)

`recall_index`(활성)와 `search_archive`(보관)의 Hit@1 / Hit@5 / MRR을 JSON/JSONL 데이터셋으로 정량 평가합니다(외부 의존성 없음):

```bash
membridge --home ~/.membridge eval dataset.json --source both --verbose
membridge --home ~/.membridge eval dataset.json --min-hit5 0.9 --min-mrr 0.8   # 회귀 시 exit 1
```

```json
[{"query": "왜 PostgreSQL로 정했지?", "expected_ids": ["dec_..."], "scope": "project/my-project"},
 {"query": "주말 업무 원칙", "expected_keywords": ["주말", "워라밸"]}]
```

각 항목은 `query`와 `expected_ids` 또는 `expected_keywords`가 필요하며, `scope`를 생략하면 로컬 홈 전체 스코프를 평가합니다(운영자 CLI 전용, MCP 미노출). dataset 오류는 exit 2로 종료합니다.
`evals/stage1_realistic.json`처럼 `memories`(50건 이상 코퍼스) + `queries`(20건 이상)를 함께 가진 **내장 코퍼스 평가셋**은 격리된 임시 홈에 시드한 뒤 현재 `config.yaml`의 임베딩 provider로 평가하므로, `embedding.provider`를 `none`↔`ollama` 등으로 바꿔 FTS 단독 vs 하이브리드 품질을 같은 데이터셋으로 비교할 수 있습니다. `--include-untrusted`를 주면 untrusted/tainted 기억도 평가에 포함합니다.

### 호스트 훅 예시 (`hooks/`)

코어 변경 없이 호스트가 선택적으로 붙일 수 있는 경량 예시 2종이 `hooks/`에 있습니다(표준 라이브러리만 사용):
- `hooks/prompt_recall_hook.py`: 사용자 입력의 회상 단서("예전에", "원칙", "결정", "기억해" 등) 감지 시 `recall_index` 상위 3건 **요약만** 자동 주입(본문/오염 기억 제외). 데몬 미실행 시 조용히 빈 출력.
- `hooks/pre_compact_hook.py`: 컨텍스트 압축 직전 미저장 핵심 사실/결정 문장을 감지해 `remember`/`revise_memory` 체크리스트를 리마인드(기억을 직접 쓰지 않음).
사용법·입출력 계약은 `hooks/README.md` 참고.

## 설정 (`~/.membridge/config.yaml`)

기본값은 `src/membridge/default.yaml`이며 홈의 `config.yaml`과 병합됩니다.

```yaml
embedding:
  provider: "none"          # none | ollama | openai | gemini
  model_id: "default"
  dim: 1024
  base_url: "http://127.0.0.1:11434"
  api_key_env: ""
judge:
  mode: "heuristic"         # heuristic | host | openai_compatible (ollama|openai|gemini 별칭 허용)
  provider: "openai_compatible"   # openai_compatible | ollama | openai | gemini
  daily_token_limit: 500000
  timeout_seconds: 30
  max_retries: 2
  wal_flush_interval_seconds: 60
  wal_rotate_bytes: 1048576   # 소비 완료된 WAL 회전 임계(0=비활성)
  base_url: "http://127.0.0.1:11434/v1"
  model_id: ""
  api_key_env: "OPENAI_API_KEY"
gc:
  project_active_limit: 1000
  global_active_limit: 500
  protect_importance_threshold: 0.8
  protect_kinds: ["decision", "synthesis"]
```

## Judge 모드

- **`heuristic` (기본)**: 외부 호출 없이 결정론적 규칙으로 WAL 레코드를 기억 후보로 변환합니다.
- **`host` (에이전트 위임, 권장)**: 데몬은 휴리스틱 판정을 하지 않고 원문 레코드를 `judge_queue`에 쌓습니다. 에이전트는 `meta.judge_mode == "host"`와 `meta.judge_pending_count > 0`을 보고 `list_judge_queue` → (자기 모델로 판단) → `submit_judgments`를 호출합니다. MemBridge에는 API 키가 필요 없고, 판정 결과는 원래 신뢰/오염 정책(`hard_hitl` 등)을 그대로 따릅니다.
- **`openai_compatible`**: OpenAI 호환 `/chat/completions`를 호출합니다. `judge.provider`로 기본 엔드포인트와 API 키 환경변수를 고릅니다: `openai_compatible`은 설정값 그대로, `ollama`는 `http://127.0.0.1:11434/v1`(키 없음), `openai`는 `https://api.openai.com/v1`(`OPENAI_API_KEY`), `gemini`는 `https://generativelanguage.googleapis.com/v1beta/openai`(`GEMINI_API_KEY`). `mode`에 `ollama|openai|gemini`를 직접 적어도 같은 경로로 동작합니다. 판정 프롬프트에는 같은 스코프(+`global/user`)의 관련 활성 기억 top-5(마스킹)가 `related` 컨텍스트로 함께 전송되고, 외부 전송 전 시크릿을 다시 마스킹합니다.
- **실패 정책(DEFER, cycle 2)**: 일일 토큰 예산 초과, 타임아웃/HTTP 실패(`max_retries` 지수 백오프 재시도 후), 깨진 JSON·검증 실패한 결정 후보는 `heuristic` 폴백으로 커밋하지 않고 `JudgeDeferError`를 올려 원문을 `state.db`의 `deferred_judge` 대기열에 보존합니다(WAL 회전 후에도 원문 유지, `judge_queue`에 넣지 않음). 이 상태는 `meta.judge_deferred_count`, `verify`/`reconcile`의 `deferred_judge_count`로 보입니다. 엔드포인트·예산이 복구되면 재판정합니다:

```bash
membridge --home ~/.membridge flush-wal --retry-deferred --limit 50
```

성공한 재판정은 대기열 행과 `DEFER` 원장 마커를 지우고, 실패는 `attempts`/`last_error`만 갱신합니다. `host` 모드에서 에이전트가 `DEFER`로 제출한 레코드도 같은 대기열에 보존되며, 재판정 시 `judge_queue`로 다시 올라갑니다.

## 판단 기준 합성 (`synthesize`, 3단계)

스코프의 결정 기억들에서 반복되는 판단 기준(선택·근거·재검토 조건)을 합성해 `kind="synthesis"` 기억으로 승격합니다.

```bash
membridge --home ~/.membridge synthesize --scope project/my-project --dry-run   # 미리보기
membridge --home ~/.membridge synthesize --scope project/my-project             # 승인 대기(batch_digest)
membridge --home ~/.membridge approve <revision_id> --scope project/my-project  # 사람 승인 후 커밋
```

- **소스**: 같은 스코프의 활성 `decision` 중 `external_untrusted`·오염(taint) 기억은 제외, 최대 12건(오래된 것보다 중요도·최신순).
- **생성**: `heuristic` 모드(기본)는 보조용 오프라인 폴백으로, 2건 이상 결정에 반복 등장하는 기준어(범용 업무어·서술 어미 제외)를 추출하고 각 결정 id와 최신 `decision.chosen`을 본문에 인용합니다. 실사용 판단 기준 품질은 LLM 모드(`judge.mode=openai_compatible`)를 권장합니다. `openai_compatible` 모드는 Judge의 provider·토큰 예산·재시도를 재사용하며, 실패·깨진 출력은 heuristic으로 대체하지 않고 `status: deferred`를 반환합니다.
- **중복 방지**: 같은 소스 집합으로 이미 활성 합성이 있으면 `skipped/UP_TO_DATE`로 건너뜁니다.
- **승인**: 합성은 `pending_revisions`(tier `batch_digest`)에만 저장됩니다. 승인 시 `synthesis_sources`(소스 id+빌드 시 해시), `derived_from` 엣지, Vault frontmatter `synthesis_sources`가 기록되고, 소스가 바뀌면 승인 시 `STALE_REVISION`으로 만료됩니다.
- **추적·갱신**: 소스 결정을 `revise`/`retire`/`purge`하면 합성에 `is_stale=1`이 전파되고 프로필에 `(stale)`으로 표시됩니다. 승인된 합성은 `CORE_PROFILE.md`의 `## Judgment Criteria (synthesis)` 섹션에 렌더링됩니다(토큰 예산 초과 시 절단).
- CLI `synthesize`/`approve`는 `--approve-token`(admin token)이 필요하며, 실행 중 데몬이 있으면 admin RPC(`admin_synthesize`)로 위임됩니다.

## 임베딩과 `reindex`

`embedding.provider`를 바꾸거나 `model_id`/`dim`을 바꾸면 기존 `index.db` 벡터와 맞지 않을 수 있습니다. MemBridge는 인덱스에 임베딩 지문(`model_id`, `dim`, `provider`)을 저장하고, 현재 설정과 다르면 모든 MCP 응답의 `meta.reindex_required = true`, `verify`/부팅 리포트의 `reindex_required = true`로 알립니다.

```bash
# 데몬 중지 후:
membridge --home ~/.membridge reindex --dry-run
membridge --home ~/.membridge reindex
```

재색인은 active/archive 인덱스를 새 임시 DB에 블루-그린으로 구축해 원자적으로 교체합니다. 임베딩 호출이 하나라도 실패하면 기존 인덱스를 유지하고 오류를 반환합니다. `embedding.provider: none`이면 `skipped`를 반환합니다.
에이전트 스킬은 `meta.reindex_required`가 참일 때 사용자에게 `membridge reindex`를 안내하도록 지시합니다.

## 보안 모델과 알려진 한계

- Pre-WAL 마스킹은 알려진 패턴·고엔트로피 규칙 기반이며 짧은 평문 시크릿은 탐지하지 못합니다.
- `admin.token`/`membridged.token`은 같은 OS 사용자가 읽을 수 있으므로 사고·우회 방지용 방어층입니다(OS 계정 격리 수준의 보안은 아님).
- `embedding.provider: openai|gemini`인 클라우드 임베딩은 검색어와 마스킹된 기억 텍스트를 해당 공급자로 전송합니다.
- `openai_compatible` Judge는 선택한 서버로 마스킹된 기억 텍스트와 관련 기억 top-5(마스킹)를 전송합니다. 외부 전송을 원하지 않으면 `heuristic`, `host`, 또는 로컬 `ollama`를 사용하세요.
- `remember` 기본값은 `agent_generated`이며 휴리스틱 Judge에서는 `batch_digest` 승인 대기로 남습니다. 자동 커밋이 필요하면 사용자 발화에 한해 `role="user"`를 명시하거나 host Judge에서 신뢰도를 판정하세요.
- 거버넌스 메타(Vault frontmatter의 `trust_level`/`importance`/`taint_flags`)는 작성 시점 스냅샷입니다. 이후 바뀌는 `pinned`/`status`는 state events·스냅샷·tombstone 사이드카가 원천이므로, 이벤트 아카이브까지 모두 삭제하면 핀 상태는 복원되지 않습니다.
- `git.auto_commit_on_session_end`는 아직 실행기가 연결되지 않은 예약 설정입니다.
- 이벤트 아카이브(`state_events.<epoch>.jsonl`)는 자동 삭제되지 않습니다(수동 정리).
- agent 스코프 핀은 프로젝트별 `CORE_PROFILE.md`에 노출되지 않습니다(의도).

## 설계 문서

최신 설계 문서(Master **v0.14**, Ch.1~5 **v0.11**)를 GitHub에서 바로 읽을 수 있는 Markdown과 원본 DOCX로 함께 제공합니다. 설계 문서는 듀얼 배포 시절에 작성된 이력 문서이며, 현재 구현 구조는 [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)를 기준으로 합니다.
- [docs/design/README.md](docs/design/README.md) — 문서 목록 및 버전
- [docs/design/MemBridge_Design_v0.14.md](docs/design/MemBridge_Design_v0.14.md) — 마스터 설계서
- `docs/design/MemBridge_Ch1~Ch5_*_v0.11.md` — 스토리지/데몬/보안/검색·GC/에이전트 통합 상세
- [docs/design/decision-log_v0.14.md](docs/design/decision-log_v0.14.md) — 설계 보완 결정 기록

## 저장소 구조

```text
src/membridge/                 # 단일 패키지 소스 (storage, retrieval, security, daemon, mcp, cli)
skills/membridge/SKILL.md      # 에이전트용 사용 프로토콜 (wheel에 포함)
tests/                         # 단위/회귀 테스트 (unittest, stdlib-only 경로 지원)
scripts/eval_retrieval.py      # 검색 품질 평가 하네스 (scripts/eval/ 골든셋)
scripts/eval_decisions.py      # 결정 kind 회수·필드 회수율 평가 하네스
scripts/eval_judge.py          # LLM Judge 추출 파이프라인 평가(스크립트 mock LLM)
scripts/eval_synthesis.py      # 3단계 합성 파이프라인 평가(heuristic + 스크립트 mock LLM)
docs/ARCHITECTURE.md           # 영문 아키텍처 요약
docs/design/                   # 최신 설계 문서 (Markdown + DOCX 원본)
.github/workflows/             # CI 및 릴리스 워크플로
pyproject.toml                 # hatchling 빌드, membridge/membridged/membridge-mcp 진입점
```

## 개발과 테스트

```bash
pip install -e ".[dev]"          # 개발 의존성 포함
python -m unittest discover -s tests -v
python -m pytest tests -q
python scripts/eval_retrieval.py --min-recall5 0.9
python scripts/eval_decisions.py --min-recall5 0.9 --min-field 0.9
python scripts/eval_judge.py --min-accuracy 0.9 --min-field 0.9
python scripts/eval_synthesis.py --min-accuracy 0.9 --min-criteria 0.9 --min-citations 0.9
```

로컬 배포 빌드:

```bash
python -m build --outdir dist
```

## 라이선스

MIT — [LICENSE](LICENSE)
