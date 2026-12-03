# 통합 시험 (dev/tests/integration)

단위 시험(`dev/tests/device`, `dev/tests/server` 등)은 클래스 하나를 가짜 부품과 함께 시험한다. 여기에는 **실제 부품 여럿을 엮어** 함께 돌리는 시험을 둔다. 팀 방향(11-10)대로 11-15 이후 통합 시험에 쓴다.

```bash
python -m pytest dev/tests/integration -q
```

## 지금 있는 것

| 파일 | 내용 |
|---|---|
| `test_device_link_integration.py` | 단말기 연결 확인(ISS-008). 실제 단말기 DB(schema.sql)·`DeviceSettingsView`·`DeviceIdentityStore`·`ServerApiClient`·`ConnectionMonitor`를 D-40 조립(`device/main.py`)과 같은 방식으로 잇는다. 등록 → 승인 → 토큰 수령 → heartbeat, 재시작, 서버 끊김, 사용 중지와 전체 삭제 지시, 토큰 재설정 뒤 복구, 토큰 분실, 같은 비밀값 재등록, 서버 DB 초기화 뒤 재등록, 오래된 DB 경고 기간 저장을 확인한다 |
| `real_device_server.py` | 실제 서버: 운영과 같은 조립(`server.main.create_app`)에 서버 DB·I-02~I-04 라우트·S-21~S-28 서비스가 붙은 앱. 응답 크기(`sizes`: chunk 전송량 M10)를 기록한다. 선택 인자 `data_root`·`vector_store`·`embedder`·`pdf_extractor`를 주면 문서 등록과 동기화 라우트(I-08·I-09)까지 실제로 돈다(`embedder`가 있으면 S-40 대신 `server_settings.embedding_model_id`를 채운다). TestClient가 이미 푼 gzip 본문에 압축 머리글을 붙여 넘기지 않는다(chunk 페이지). `httpx.MockTransport`로 단말기 `ServerApiClient`에 붙인다(소켓 없음). 관리 API가 아직 없어 관리자 동작(승인·사용 중지·토큰 재설정)은 `DeviceRegistryService`를 직접 부르고, 서버 꺼짐은 전달 계층이 흉내 낸다. 서버는 토큰 원문이 아니라 해시만 저장하므로 시험은 `hash_credential`로 견준다 |
| `device_harness.py` | 단말기 하네스. `Device`(연결 확인 부품)와 `DeviceQueryStack`(질의 부품: `AdaptiveRuntimeController`·`LocalIndexSwitcher`·`RuleAwarePipeline`→`QueryPipeline`·오프라인 이력·요약 로그·`DeviceQueryCoordinator`), 가짜 모델(`FakeEmbedder`·`FakeStore`·`GatedEngine`: `block()`하면 생성이 `release()`까지 멈춘다), 서버·단말기 한 쌍을 만드는 `World` |
| `conftest.py` | `make_world` fixture. 시험이 끝나면 막힌 가짜 sLLM을 모두 풀고 단말기·서버를 닫는다(풀지 않으면 작업판 스레드가 남아 pytest가 끝나지 않는다) |
| `test_query_roundtrip_integration.py` | 내부망 질의 왕복(FR-20): 서버 답변·이력 없음, 진행 단계, 권한 경계(M5: 등급 밖 chunk가 결과·출처에 없고 `dropped_by_permission`이 로그에 남음), 보류, 승인 전·사용 중지(403), 같은 `client_query_id` 재제출과 새 질문의 이전 작업 취소, 사용자 취소 |
| `test_query_switch_integration.py` | 처리 중 오프라인 전환(NFR-15, M11): 서버 꺼짐·질의 기능 미조립 503·429·조회 중 404·토큰 거절 401·제한 시간 초과(서버 작업 취소)는 같은 질문을 단말기가 답하고 처리 로그에 `OFFLINE`·`switched_to_offline=true`, `offline_history` PENDING, 전환 안내가 남는다. 서버가 답한 4xx는 전환하지 않고, 오프라인 고정·끊김 판정 뒤는 처음부터 오프라인이라 `switched_to_offline=false`다. 서버 작업이 처리 실패(ERROR)로 끝나도 단말기가 답하고(S10), 하향 반영 대기 단말기는 그 실패를 그대로 보인다(S11, ISS-147 ③) |
| `test_crash_recovery_e4.py` | E-13(E4 무결성, NFR-11·NFR-13): 등록·삭제·동기화 도중 프로세스를 **실제로 죽인 뒤** 재시작하면 M9(저장소 불일치)가 0건인지. 서버 7시점(5.4절 복구 표: 원본 저장 후, chunk 저장 도중, 실패 정리 도중 2, 삭제 도중 3)과 단말기 5시점(6.5절 복구 표: 일반·전체 재동기화의 커밋 전, 커밋 후 정리 전, 완료 보고 전). 재시작 뒤 엄격 검사(E-07 스크립트)와 함께 문서 목록·DB 버전 기록 횟수·복구 보고를 보고, 단말기는 다시 동기화해 서버 목표로 수렴하는지도 본다. 기본은 시점마다 1회(약 2분), `E4_REPEAT=10`이면 설계서대로 10회(약 20분) |
| `e4_child.py` | E4 자식 프로세스(crash·restart·resync). 제품 코드는 그대로 두고 이 프로세스 안에서만 메서드를 감싸 지점에서 멈추면, 부모가 밖에서 프로세스 트리를 죽인다. 같은 프로세스 안에서 객체만 새로 만들면 chromadb가 디스크에서 다시 읽지 않아(같은 경로의 클라이언트를 공유) 자식 프로세스를 쓴다 |

| `e5_world.py` | E5(E-14) 하네스: 서버 한 대(실제 앱·ChromaDB·질의 라우트)와 동기화하는 단말기 여러 대(`SyncedDevice`: 실제 동기화·로컬 색인·`DeviceQueryCoordinator`). 모델만 가짜(`e4_child`의 글자 기반 임베더라 같은 글이면 유사도 1). `sync()`가 요청 수·전송량·시간을 남기고, `ask()`(내부망)·`ask_offline()`(오프라인 고정, 단말기 로컬 색인)·`chunk_levels()`(Vector DB 전수 등급 검사)·`m9()`를 준다 |
| `test_e5_permission_integration.py` | E-14의 M5: 등급 1·2·3 단말기가 등급 이하 문서만 받고(Vector DB 전수), 검색 결과·출처에 권한 밖 문서가 없다(내부망·오프라인 질문). 권한 하향: 서버는 바로 새 등급으로 처리하고 단말기는 동기화 전까지 옛 등급(설계서가 인정한 창), 동기화하면 권한 밖 문서가 정리된다. 상향도 확인 |
| `test_e5_sync_cost_integration.py` | E-14의 M10: 문서 10건 변경 뒤 증분은 새 문서만(요청 5건), 전체 재동기화는 목표 전부(30건)를 받는다. chunk 전송량(gzip, 서버가 보낸 길이)·시간을 `E5_RECORD_DIR`에 JSON으로 남긴다. 시간은 기록만 하고 단언하지 않는다 |
| `test_e5_server_cut_integration.py` | E-14의 M11: 서버가 처리하는 도중 연결이 끊긴 20문항(답변 14·보류 6)이 모두 단말기에서 끝난다(M11 = 100%). M11 정의 중 "처리 중 끊김"만 센다. 429·5xx·조회 중 404·401은 `test_query_switch_integration.py`(S1~S9)가 사건마다 본다 |

- 서버는 가짜가 아니라 실제 라우트·서비스·DB다. 연결 확인 시험은 S-40이 채울 질의 파이프라인·chunk 저장소 없이 돈다. 질의 시험은 `create_app(query_pipeline=…)`에 실제 `QueryPipeline`(가짜 모델)을 넣는다. 모델이 가짜라서 "답이 맞다"가 아니라 경로·상태·로그가 맞다만 증명한다(정확도는 E1·E2).
- 서버가 5xx로 답하면 `RealDeviceServer.close()`가 실패시킨다(예외가 응답으로 삼켜진 것). 5xx를 일부러 보는 시험(질의 기능 미조립 503)만 `allow_5xx`를 켠다.
- 실제 서버가 만들 수 없는 사건(429, 조회 중 404, 4xx)만 `RealDeviceServer.fault(...)`로 응답을 주입한다. 나머지(서버 꺼짐, 503, 401, 제한 시간 초과)는 실제 동작으로 만든다.
- 서버 처리를 멈춰야 하는 시험은 이벤트(`GatedEngine.block()`/`release()`)로 멈추고 푼다. `sleep`으로 시간을 맞추지 않는다.
- 아직 없는 동작은 `xfail(strict=True)`로 남긴다. 구현되면 시험이 XPASS로 실패하므로 표시를 지우면 된다(ISS-130 경고 기간 저장은 구현해 표시를 지웠다).
- 확인 스레드 대신 `ConnectionMonitor._check_once()`를 한 번씩 불러 시간에 기대지 않는다.

## 다음에 더할 자동 통합 시험 (후보)

| 대상 | 엮을 부품 | 필요한 것 |
|---|---|---|
| 동기화 | `DeviceSyncAgent`(D-21~D-23) ↔ 서버 동기화 라우트(I-08~I-11)와 S-27·S-34 등. E4가 실제 서버(문서 등록·chunk 내려받기·완료 보고)로 동기화를 돌리므로 하네스는 갖춰졌다. 권한 하향·오프라인 고정 등 동기화 자체의 경로를 따로 본다 | `RealDeviceServer(vector_store=…, embedder=…)` |

## 직접 돌려 보는 통합 확인 (시연 준비)

서비스 전체를 띄워 보는 확인은 PR이 아니라 결과를 기록으로 남긴다. 아래가 갖춰져야 할 수 있다.

- 서버 조립(S-40): `create_app`에 질의 파이프라인·S-28 인증기(`PerRequestDeviceTokenVerifier`)·규칙 배포·chunk 저장소를 넣어 띄우기(ISS-145)
- 공통 코어 파이프라인(C-20, PR #31)과 단말기 조립의 파이프라인 연결(D-40, ISS-153 I3)
- 실제 모델 파일(임베딩·sLLM·위험도 분류기)

갖춰지면 확인할 순서:

1. 서버를 켜고, 단말기 App(`python -m ondevice_rag.device.main`)을 켠다. 등록 요청 → 관리 화면에서 승인 → 단말기 화면이 '사용 중'으로 바뀌는지
2. 내부망 질문 → 서버 답변, 진행 표시, 단말기 로그의 D-39 요약 줄
3. 서버를 끄거나 망을 끊고 질문 → 단말기 처리로 전환, 전환 안내, 오프라인 이력(자동 시험은 `test_query_switch_integration.py`가 가짜 모델로 확인한다. 여기서는 실제 모델로 본다)
4. 관리 화면에서 사용 중지 → 단말기 전체 삭제, 질문 막힘
5. 문서 등록 → 동기화 → 단말기 검색에 반영
