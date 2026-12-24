# MemBridge connectors

## watch_notes.py — 로컬 마크다운/텍스트 메모 자동 적재

외부 패키지 없이 로컬 노트 폴더(예: Obsidian vault)의 신규·변경 파일을 감지해
`membridge ingest --source note --author self --source-ref file:<sha256> ...`로 자동 적재합니다.

```bash
python connectors/watch_notes.py \
  --folder "C:/Users/me/Documents/ObsidianVault" \
  --home "C:/Users/me/.membridge" \
  --scope global/user
```

동작:
- `--extensions .md,.markdown,.txt` 확장자 파일만 재귀 스캔(숨김 폴더 `.obsidian` 등 제외)
- 파일 내용 SHA-256을 `source_ref = file:<hash>`로 사용
- 중복 방지 2중: 로컬 상태 파일(`<home>/connectors/watch_notes_state.json`)과 MemBridge `ingest_sources(source, source_ref)` + WAL idempotency key
- 신규/변경 파일만 `membridge ingest` 호출 (데몬 실행 중이면 IPC, 아니면 오프라인 락 경로)
- 시크릿/키는 Pre-WAL 마스킹을 거쳐 저장 (원문 저장 금지)
- `--author self`는 `user_direct`로 자동 적재, `--author external`은 `external_untrusted`로 분류되어 기본 검색에서 제외

주기 실행은 `--interval 60`(초)으로 반복하거나 OS 스케줄러/launchd/systemd timer에 등록해 사용합니다.
`--dry-run`으로 호출될 명령만 확인할 수 있습니다.
