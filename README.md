# MemBridge

[![CI](https://github.com/kimkibon/membridge-memory/actions/workflows/ci.yml/badge.svg)](https://github.com/kimkibon/membridge-memory/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-3776AB.svg)

**에이전트 비종속 로컬 장기기억 프레임워크** — AI 에이전트(Claude Code, Hermes 등)가 프로젝트·사용자 기억을 내 PC에서 안전하게 검색·저장·개정·폐기할 수 있게 해주는 MCP 서버 + 단일 작성자 데몬입니다.

현재 **Full 모드**가 구현 기준이며, `membridge-lite`는 daemon-less CLI 초안으로만 보관합니다(재설계 예정).
모든 기억은 로컬에 저장되며, 외부 API는 선택적으로만 사용합니다(임베딩/Judge를 켤 때만).

## 주요 특징

- **3분리 스토리지**: 사람이 읽는 `vault/`(읽기 전용 감사 뷰, 관리 마크다운) + 런타임 상태 `state.db`(SQLite) + 검색 인덱스 `index.db`(FTS5 + 선택적 sqlite-vec).
- **단일 작성자 데몬**: `membridged`가 writer 락을 선획득하고 WAL을 직렬 소비. 파일 락·관리자 RPC·`--once`까지 동일 락으로 보호합니다.
- **MCP 도구 10종**: `recall_index`, `get_memory`, `remember`, `revise_memory`, `retire_memory`, `finalize_turn`, `list_pending`, `search_archive`, `list_judge_queue`, `submit_judgments`.
- **검색**: 한국어+영문 2-gram FTS5, RRF, `contradicts` 계보 동반 반환, 스코프 사전 필터, 선택형 임베딩(`ollama`/`openai`/`gemini`). 질의는 불용어 제거 후 FTS5 OR 질의로 완화해 질문형 문장도 회수되며, `scripts/eval_retrieval.py`로 recall@k를 측정합니다.
- **복구·무결성**: `state_events.jsonl` 줄별 SHA-256, `state_snapshot.json` schema 2 체크섬(손상/다운그레이드 시 아카이브 폴백), tombstone 사이드카, `rebuild-state` 오프라인 복구. 손상된 WAL 줄은 `stm_queue.corrupt.jsonl`로 격리하고, purge 시 해당 기억을 만든 WAL 원문 줄과 `judge_queue` 레코드까지 제거하며, 소비 완료된 WAL은 1 MiB에서 회전합니다.
- **보안**: Pre-WAL 시크릿 마스킹, 오염(taint) 전파, pinned 대상·오염 세션의 `hard_hitl` 승인 격리, 세션 스코프 격리, admin 토큰 기반 관리자 RPC.
- **Judge 3모드**: `heuristic`(기본) / `host`(에이전트가 직접 판단해 제출) / `openai_compatible`(로컬 Ollama 등 호환 API, 일일 토큰 예산·재시도·폴백).
- **임베딩 모델 변경 감지**: 인덱스에 모델/차원 지문을 저장하고 불일치 시 `reindex_required`로 알리며, `membridge reindex`로 블루-그린 재색인합니다.

## 요구 사항

- Python 3.11 이상 (3.14.9에서 테스트)
- Windows / macOS / Linux (Unix 소켓이 없으면 Windows는 127.0.0.1 TCP + 토큰)
- Docker 불필요 — 로컬 에이전트와 같은 PC에서 실행하는 것을 전제로 합니다.

## 설치

### GitHub Releases의 wheel 사용

```bash
pip install https://github.com/kimkibon/membridge-memory/releases/latest/download/membridge_full-0.5.0-py3-none-any.whl
```

### 소스에서 설치 (개발)

```bash
git clone https://github.com/kimkibon/membridge-memory.git
cd membridge-memory
python scripts/sync_core.py --check
pip install -e packages/membridge-full
```

> **주의**: `membridge-full`과 `membridge-lite`는 같은 import 패키지(`membridge`)를 사용합니다. 같은 가상환경에 동시 설치하지 마세요.

## 빠른 시작

```bash
# 1) 홈 초기화 및 관리자 토큰
membridge --home ~/.membridge verify
membridge --home ~/.membridge reconcile
membridge --home ~/.membridge init-token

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

에이전트에게는 `packages/membridge-full/skills/membridge-full/SKILL.md`를 스킬로 제공하세요(wheel에는 `membridge/skills/membridge-full/SKILL.md`로 포함됨).

## MCP 도구

| 도구 | 용도 |
|---|---|
| `recall_index(query, kinds?, limit?)` | 1단계 요약 검색(RRF, `conflict_with`/`contradicts` 동반) |
| `get_memory(ids)` | 2단계 본문 로드(읽기 시점 SHA-256 검증, 변조본 차단) |
| `remember(content, ..., force, flush, edges, scope)` | 신규 기억 큐잉(WAL) 또는 즉시 반영, 충돌 시 `needs_revise` |
| `revise_memory(request_id, target_id, new_summary, new_body, reason, edges?)` | 기존 기억 개정(훅 지원 시 staged, 미지원 시 승인 대기) |
| `retire_memory(request_id, target_id, reason, target_status)` | 기억 보관/폐기 |
| `finalize_turn(tainted?, user_utterance?, user_event_id?)` | 턴 종료 훅: staged 개정 확정 |
| `list_pending(tier?, limit?)` | 세션 스코프로 필터된 승인 대기 목록 |
| `search_archive(query, include_superseded?, limit?)` | 보관/대체 이력 검색 |
| `list_judge_queue(limit?)` | host Judge 모드: 판정 대기 WAL 레코드 조회 |
| `submit_judgments(items)` | host Judge 모드: ADD/NOOP/DEFER 후보 제출 |

## 관리자 CLI

```text
membridge init-token | verify | reconcile | flush-wal | gc | reindex [--dry-run]
          rebuild-state | purge <id> | pin <id> | unpin <id>
          approve <revision_id> --scope <scope> | quarantine {list|import|discard}
```

- `verify`, `flush-wal`, `gc`, `pin`, `unpin`, `purge`, `approve`는 데몬 실행 중이면 IPC로 무중단 위임됩니다(`pin/unpin/purge/approve`는 `--approve-token` 필요).
- `rebuild-state`, `reindex`, `quarantine import`는 데몬을 중지한 뒤 실행합니다(실행 중이면 `DAEMON_RUNNING`, exit 5).

## 설정 (`~/.membridge/config.yaml`)

기본값은 `core/membridge/default.yaml`이며 홈의 `config.yaml`과 병합됩니다.

```yaml
embedding:
  provider: "none"          # none | ollama | openai | gemini
  model_id: "default"
  dim: 1024
  base_url: "http://127.0.0.1:11434"
  api_key_env: ""
judge:
  mode: "heuristic"         # heuristic | host | openai_compatible
  daily_token_limit: 500000
  timeout_seconds: 30
  max_retries: 2
  wal_flush_interval_seconds: 60
  base_url: "http://127.0.0.1:11434/v1"
  model_id: ""
  api_key_env: "OPENAI_API_KEY"
gc:
  project_active_limit: 1000
  global_active_limit: 500
  protect_importance_threshold: 0.8
```

## Judge 모드

- **`heuristic` (기본)**: 외부 호출 없이 결정론적 규칙으로 WAL 레코드를 기억 후보로 변환합니다.
- **`host` (에이전트 위임, 권장)**: 데몬은 휴리스틱 판정을 하지 않고 원문 레코드를 `judge_queue`에 쌓습니다. 에이전트는 `meta.judge_mode == "host"`와 `meta.judge_pending_count > 0`을 보고 `list_judge_queue` → (자기 모델로 판단) → `submit_judgments`를 호출합니다. MemBridge에는 API 키가 필요 없고, 판정 결과는 원래 신뢰/오염 정책(`hard_hitl` 등)을 그대로 따릅니다.
- **`openai_compatible`**: `base_url`의 `/chat/completions`를 호출합니다(로컬 Ollama의 `/v1`, vLLM, OpenAI 호환 서버 등). `daily_token_limit`을 날짜별로 누적하고, 타임아웃·재시도·파싱 실패·예산 초과 시 `heuristic`으로 폴백합니다. 외부 전송 전 시크릿을 다시 마스킹합니다.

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
- `openai_compatible` Judge는 선택한 서버로 마스킹된 기억 텍스트를 전송합니다. 외부 전송을 원하지 않으면 `heuristic` 또는 `host`를 사용하세요.
- `git.auto_commit_on_session_end`는 아직 실행기가 연결되지 않은 예약 설정입니다.
- 이벤트 아카이브(`state_events.<epoch>.jsonl`)는 자동 삭제되지 않습니다(수동 정리).
- `membridge-lite`는 초안이며 Full의 일부 보호 기능이 아직 없습니다.
- agent 스코프 핀은 프로젝트별 `CORE_PROFILE.md`에 노출되지 않습니다(의도).

## 설계 문서

최신 설계 문서(Master **v0.14**, Ch.1~5 **v0.11**)를 GitHub에서 바로 읽을 수 있는 Markdown과 원본 DOCX로 함께 제공합니다:
- [docs/design/README.md](docs/design/README.md) — 문서 목록 및 버전
- [docs/design/MemBridge_Design_v0.14.md](docs/design/MemBridge_Design_v0.14.md) — 마스터 설계서
- `docs/design/MemBridge_Ch1~Ch5_*_v0.11.md` — 스토리지/데몬/보안/검색·GC/에이전트 통합 상세
- [docs/design/decision-log_v0.14.md](docs/design/decision-log_v0.14.md) — 설계 보완 결정 기록

## 저장소 구조

```text
core/membridge/                # 공용 코어 단일 소스 (storage, retrieval, security, daemon 코어, 설정)
packages/membridge-full/       # Full 배포: membridge, membridged, membridge-mcp + MCP 어댑터 + 관리 CLI + 테스트
packages/membridge-lite/       # Lite 초안 배포: membridge-lite 전용
scripts/sync_core.py           # core/ → packages vendoring 복사 / --check 검증 (manifest 기반 고아 검출)
docs/ARCHITECTURE.md           # 영문 아키텍처 요약
docs/design/                   # 최신 설계 문서 (Markdown + DOCX 원본)
.github/workflows/             # CI 및 릴리스 워크플로
```

공용 모듈은 반드시 `core/membridge/`에서 수정한 뒤 `python scripts/sync_core.py`로 반영합니다.

## 개발과 테스트

```bash
python scripts/sync_core.py --check
cd packages/membridge-full && PYTHONPATH=src python -m unittest discover -s tests -v
cd packages/membridge-lite && PYTHONPATH=src python -m unittest discover -s tests -v
```

로컬 wheel 빌드:

```bash
python -m build --outdir dist packages/membridge-full
python -m build --outdir dist packages/membridge-lite
```

## 라이선스

MIT — [LICENSE](LICENSE)
