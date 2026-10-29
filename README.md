# Ten-Ten_On-Device_RAG
2026 캡스톤 프로젝트

### 의존 방향 규칙
server와 device는 ragcore만 import하고, 서로는 import하지 않습니다. 
- 서버와 단말기가 따로 배포되기 때문입니다(R-07).

ragcore는 server나 device를 import하지 않습니다.
