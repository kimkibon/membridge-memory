# membridge-lite — MemBridge Lite Mode (draft, v0.5.0)

Full 모드와 완전히 분리된 **별도 배포 패키지**입니다.
현재는 기존 Lite 구현을 vendored core와 함께 초안으로만 보관하며, **재설계·개발은 Full 모드 완료 후** 진행합니다.

- 진입점: `membridge-lite` (의존성 없음)
- 예정: `--edge '<relation>:<id>[:<reason>]'`, `membridge-lite reconcile`, `membridge-lite quarantine {list|import|discard}`, Full 코어 기반 재설계(스냅샷·tombstone·체크섬 활용)
- 테스트: `cd packages/membridge-lite && PYTHONPATH=src python -m unittest discover -s tests -v`
- 같은 import 패키지(`membridge`)를 사용하므로 `membridge-full`과 같은 가상환경에 동시 설치하지 마세요.

공용 코어는 `core/membridge/`가 단일 소스이며 `python scripts/sync_core.py`로 동기화합니다.
라이선스: MIT
