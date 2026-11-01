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
- 구현 체크리스트(v6) T-25~T-28: `config.local.example.yaml`에 내용 있으니 각자 개발 환경에서 `config.local.yaml`을 새로 만들어 복붙해 쓰기
- 