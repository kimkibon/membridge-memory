# AGENTS — MemBridge

## 목적
로컬 우선·에이전트 비종속 기억 엔진의 R&D 후보. 기본 Hermes 프로필에는 연결하지 않고 별도 파일럿·오프라인 평가만 수행한다.

## 개발 규칙
- 코드 작업은 `opencode` CLI를 기본 작업자로 사용한다. 작업 전 이 `AGENTS.md`와 README를 읽고, 작업 후 diff와 테스트를 검증한다.
- D5 상태: default 미연결, R&D challenger. 기본 프로필·기존 기억 정본을 건드리지 않는다.
- 작업 전 `README.md`와 최신 볼트 프로젝트 문서(`~/vaults/hermes/2-작업면/Projects/MemBridge/`)를 확인한다.
- 테스트: `PYTHONPATH=src python -m unittest discover -s tests -q` (196개 기준). 필요 시 `python -m pytest tests -q`.
- 파일럿·평가 산출물은 저장소에 커밋하지 않는다. 실험 결과는 `~/.membridge-pilot/experiments/`와 볼트 기록에 남긴다.
- 비교 평가는 같은 코퍼스·같은 질의·같은 라벨로만 한다. 코퍼스 크기가 다른 비교를 결론 근거로 쓰지 않는다.
- 비밀값은 `.env`·환경변수만 사용하고 출력·커밋하지 않는다.
- 사용자가 지정한 파일만 커밋하고, `pull --rebase`·push한다.
- `~/.membridge-pilot` 데이터/toy-vault를 평가 외 목적으로 삭제·덮어쓰지 않는다.
