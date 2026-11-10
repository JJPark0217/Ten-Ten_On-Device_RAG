# Ten-Ten_On-Device_RAG
2026 캡스톤 프로젝트
## 변경 내역
2026.10.30 01:25
- 디렉토리 및 빈 파일 생성 완료.
- `.gitkeep` 파일은 github 내 디렉토리를 유지하기 위해 생성된 아무 기능이 없는 빈 파일.

2026.10.30 02:45 
- 예정 완성 결과물에 맞추어 1차 디렉토리 구조 개편
- 설계서 검토 결과에 따라 디렉토리가 재편성 될 수 있음.

2026.10.30 16:42 
- 설계서에 이름만 있고 경로가 누락된 항목의 경로 확정. 그에 맞게 `.gitignore` 수정.

2026.11.01 10:30
- 설계서 4.3절 데이터 객체 및 열거형 구현
- 설계서 4.2절 포트(Protocol) 구현
- 구현 체크리스트(v6) R-17: pyproject.toml에 경로 설정 -> 루트에서 pytest만 입력해도 dev/tests를 찾아 실행
- 구현 체크리스트(v6) T-29: `config.local.yaml`에 사용할 키(paths.data_root, models.*_path, tls.*_path, server.https_port, device.ui_port) 값을 `config.local.example.yaml`에 추가
- 구현 체크리스트(v6) T-25~27: `config.local.example.yaml`에 내용 있으니 각자 개발 환경에서 `config.local.yaml`을 새로 만들어 복붙해 쓰기
- 구현 체크리스트(v6) I-01~11: /ondevice_rag/ragcore/domain

2026.11.02
- API·상태값에 필요한 열거형 (8장, 5.5절, 5.8절): /ondevice_rag/ragcore/domain/enums.py에 정의. DeviceStatus의 경우 체크리스트 D-41에서는 device/models.py에 정의하라고 했지만, 서버와 단말기가 같은 DeviceStatus 값을 주고받으므로 enums.py에 정의.
- 서버·단말기 API 경로 (상세설계서 8.2절, 8.3절, 8.4절): /ondevice_rag/ragcore/domain/api_paths.py에 상수로 정의
- 서버·단말기 API 요청·응답 스키마 (상세설계서 8장): /ondevice_rag/ragcore/domain/api_schemas.py에 정의(아직 미완..ㅎㅎ). 외부 라이브러리 의존이 없어야 하는 것이 원칙이나, 해당 파일의 클래스만 pydantic을 사용(fastapi 때문!)
- API 스키마 계약 테스트: /dev/tests/ragcore/test_api_schemas.py에 테스트 코드 정의. 상세설계서 8.2절 예시 JSON이 모델로 읽히고 다시 같은 값으로 나가는지 확인하는 내용의 테스트. 테스트 9개 통과 + 설계서 8.2절 예시 JSON(질의 결과, SyncPlan)이 모델로 읽히는 것도 확인!

2026.11.06
- 단말기 예외 5종 (체크리스트 D-41 중 예외): /ondevice_rag/device/models.py에 정의. `ServerUnreachable`, `ServerTimeout`, `DeviceRejected`, `DeviceNotActive`, `EmptyLocalIndex`. 이 예외들은 서버가 던지는 것이 아니라 단말기의 `ServerApiClient`가 서버 응답을 변환해 던지는 것이므로, `ragcore/domain`이 아니라 단말기 쪽에 둠. D-41의 나머지 데이터 객체는 같은 파일에 추가.
- 서버 통신 예외 계층: 연결 실패·시간 초과(`ServerUnreachable`, `ServerTimeout`)와 서버의 거절(`ServerApiError(status, code, message)`)을 나눔. 앞의 것은 오프라인으로 전환하고 뒤의 것은 전환하면 안 되기 때문. `DeviceRejected`(403 DEVICE_SUSPENDED)는 `ServerApiError`의 하위 클래스.
- `ServerApiClient` 공통 요청 처리 (D-10): /ondevice_rag/device/remote/server_api_client.py. 토큰 헤더, 요청별 제한 시간(heartbeat 2초·일반 10초·chunk 30초), 연결 오류·시간 초과·오류 응답의 예외 변환, 응답 본문 검증. `with` 문으로 쓸 수 있도록 `close()`와 `__enter__`/`__exit__` 제공.
    - 아직 비워 둔 것: 설정 파일의 `device.server_url` 읽기(A-01), 인증서 고정(A-05, `verify` 인자 자리만 있음), 재시도(A-07, 정책 A-06 미정)
- `ServerApiClient` 서버 API 메서드 (D-11~D-14): `register_device`, `pickup_credential`, `heartbeat`, `submit_query`, `poll_query`, `cancel_query`, `request_sync_plan`, `download_chunk_page`, `download_rule_bundle`, `report_sync_complete`. 모두 경로를 채워 공통 요청 처리를 한 번 부르는 형태. `upload_offline_records`, `fetch_verification_results`(P-02)는 담당이 달라 제외.
- `ServerApiClient` 테스트: /dev/tests/device/test_server_api_client.py. `httpx.MockTransport`로 서버 없이 확인(전체 pytest 36개 통과). 가짜 응답으로 확인한 것이라 서버와 실제로 맞는지는 서버 라우터가 구현된 뒤 `TestClient`로 붙여 봐야 함.
- 의존성: 단말기 배포·개발 requirements에 `httpx` 추가
