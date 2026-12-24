# MemBridge 설계 문서 (v0.14 / Ch.1~5 v0.11)

이 디렉터리는 MemBridge의 최종 설계 문서를 GitHub에서 바로 읽을 수 있도록 Markdown으로 제공합니다.
원본 `.docx` 파일은 [`docx/`](docx/)에 함께 보관되어 있습니다.

| 문서 | Markdown | 원본 DOCX |
|---|---|---|
| Master 설계서 v0.14 | [MemBridge_Design_v0.14.md](MemBridge_Design_v0.14.md) | [docx/MemBridge_Design_Doc_v0.14.docx](docx/MemBridge_Design_Doc_v0.14.docx) |
| Ch.1 Storage & Schema v0.11 | [MemBridge_Ch1_Storage_and_Schema_v0.11.md](MemBridge_Ch1_Storage_and_Schema_v0.11.md) | [docx](docx/MemBridge_Ch1_Storage_and_Schema_v0.11.docx) |
| Ch.2 Daemon, Transactions & Integrity v0.11 | [MemBridge_Ch2_Daemon_Transactions_and_Integrity_v0.11.md](MemBridge_Ch2_Daemon_Transactions_and_Integrity_v0.11.md) | [docx](docx/MemBridge_Ch2_Daemon_Transactions_and_Integrity_v0.11.docx) |
| Ch.3 Security Gate & Mutations v0.11 | [MemBridge_Ch3_Security_Gate_and_Mutations_v0.11.md](MemBridge_Ch3_Security_Gate_and_Mutations_v0.11.md) | [docx](docx/MemBridge_Ch3_Security_Gate_and_Mutations_v0.11.docx) |
| Ch.4 Retrieval, Embeddings, Graph & GC v0.11 | [MemBridge_Ch4_Retrieval_Embeddings_Graph_and_GC_v0.11.md](MemBridge_Ch4_Retrieval_Embeddings_Graph_and_GC_v0.11.md) | [docx](docx/MemBridge_Ch4_Retrieval_Embeddings_Graph_and_GC_v0.11.docx) |
| Ch.5 Agent Integration, Dual Mode & Skills v0.11 | [MemBridge_Ch5_Agent_Integration_Dual_Mode_and_Skills_v0.11.md](MemBridge_Ch5_Agent_Integration_Dual_Mode_and_Skills_v0.11.md) | [docx](docx/MemBridge_Ch5_Agent_Integration_Dual_Mode_and_Skills_v0.11.docx) |
| 설계 보완 결정 기록 v0.14 | [decision-log_v0.14.md](decision-log_v0.14.md) | [docx/설계보완_결정기록_v0.14.md](docx/설계보완_결정기록_v0.14.md) |

## 문서 버전 이력

- 코드 버전 **0.5.0**, Master **v0.14**, 챕터 **Ch.1~5 v0.11**이 최신입니다.
- v0.14에는 Judge 3모드(heuristic/host/openai_compatible), 임베딩 지문 기반 `reindex`, 스냅샷 schema 2 무결성, 관리자 RPC, 범위 제한 세션, wheel/CI/Release 패키징이 반영되어 있습니다.
- 초기 v0.3/v0.6 문서와 중간 개정판(v0.7~v0.13)은 저장소에 포함하지 않았습니다(로컬 아카이브에 보관).
- 구현 개요는 [../ARCHITECTURE.md](../ARCHITECTURE.md)를 참고하세요.

> Markdown 파일은 `.docx`에서 자동 변환된 열람용 사본입니다. 표·코드 블록의 원래 서식은 `docx/` 원본을 기준으로 합니다.
>
> **참고(2026-12)**: 이 문서들은 당시 듀얼 배포(`membridge-full` / `membridge-lite`)와 `core/` → `packages/` vendoring을 전제로 작성되었습니다. 현재 코드는 `membridge-lite`를 폐기하고 단일 `membridge` 패키지(`src/membridge`)로 통합되었습니다. 현행 구조는 [../ARCHITECTURE.md](../ARCHITECTURE.md)와 루트 [README.md](../../README.md)를 기준으로 합니다.
