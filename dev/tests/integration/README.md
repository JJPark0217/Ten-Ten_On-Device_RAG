# 통합 시험 (dev/tests/integration)

단위 시험(`dev/tests/device`, `dev/tests/server` 등)은 클래스 하나를 가짜 부품과 함께 시험한다. 여기에는 **실제 부품 여럿을 엮어** 함께 돌리는 시험을 둔다. 팀 방향(11-10)대로 11-15 이후 통합 시험에 쓴다.

```bash
python -m pytest dev/tests/integration -q
```

## 지금 있는 것

| 파일 | 내용 |
|---|---|
| `test_device_link_integration.py` | 단말기 연결 확인(ISS-008). 실제 단말기 DB(schema.sql)·`DeviceSettingsView`·`DeviceIdentityStore`·`ServerApiClient`·`ConnectionMonitor`를 D-40 조립(`device/main.py`)과 같은 방식으로 잇는다. 등록 → 승인 → 토큰 수령 → heartbeat, 재시작, 서버 끊김, 사용 중지와 전체 삭제 지시, 토큰 재설정 뒤 복구, 토큰 분실, 같은 비밀값 재등록, 서버 DB 초기화 뒤 재등록, 오래된 DB 경고 기간 저장을 확인한다 |
| `real_device_server.py` | 실제 서버: 운영과 같은 조립(`server.main.create_app`)에 서버 DB·I-02~I-04 라우트·S-21~S-28 서비스가 붙은 앱. `httpx.MockTransport`로 단말기 `ServerApiClient`에 붙인다(소켓 없음). 관리 API가 아직 없어 관리자 동작(승인·사용 중지·토큰 재설정)은 `DeviceRegistryService`를 직접 부르고, 서버 꺼짐은 전달 계층이 흉내 낸다. 서버는 토큰 원문이 아니라 해시만 저장하므로 시험은 `hash_credential`로 견준다 |
| `test_crash_recovery_e4.py` | E-13(무결성, 강제 종료 복구) 시험 자리. 아직 비어 있다 |

- 서버는 가짜가 아니라 실제 라우트·서비스·DB다. 서버 조립(S-40)이 채울 질의 파이프라인·chunk 저장소는 넣지 않는다(등록·수령·heartbeat에는 필요 없다).
- 아직 없는 동작은 `xfail(strict=True)`로 남긴다. 구현되면 시험이 XPASS로 실패하므로 표시를 지우면 된다(ISS-130 경고 기간 저장은 구현해 표시를 지웠다).
- 확인 스레드 대신 `ConnectionMonitor._check_once()`를 한 번씩 불러 시간에 기대지 않는다.

## 다음에 더할 자동 통합 시험 (후보)

| 대상 | 엮을 부품 | 필요한 것 |
|---|---|---|
| 내부망 질의 왕복 | 단말기 `DeviceQueryCoordinator`(D-18) ↔ 실제 서버 질의 라우트(`/api/v1/queries`, S-29~S-31·I-05~I-07)와 `QueryJobBoard`·S-28 인증기 | FastAPI(시험 환경), 가짜 파이프라인. 지금 main에 양쪽이 다 있다 |
| 처리 중 오프라인 전환 | 위 + 서버 꺼짐·429·5xx·401 → 단말기 처리, `offline_history`·D-39 요약 줄 | 위와 같음 |
| 동기화 | `DeviceSyncAgent`(D-21~D-23) ↔ 서버 동기화 라우트(I-08~I-11)와 S-27·S-34 등 | 서버 동기화 라우트 |
| 강제 종료 복구(E-13) | 등록·삭제·동기화 도중 종료 → 재시작 정리 | `test_crash_recovery_e4.py` |

## 직접 돌려 보는 통합 확인 (시연 준비)

서비스 전체를 띄워 보는 확인은 PR이 아니라 결과를 기록으로 남긴다. 아래가 갖춰져야 할 수 있다.

- 서버 조립(S-40): `create_app`에 질의 파이프라인·S-28 인증기(`PerRequestDeviceTokenVerifier`)·규칙 배포·chunk 저장소를 넣어 띄우기(ISS-145)
- 공통 코어 파이프라인(C-20, PR #31)과 단말기 조립의 파이프라인 연결(D-40, ISS-153 I3)
- 실제 모델 파일(임베딩·sLLM·위험도 분류기)

갖춰지면 확인할 순서:

1. 서버를 켜고, 단말기 App(`python -m ondevice_rag.device.main`)을 켠다. 등록 요청 → 관리 화면에서 승인 → 단말기 화면이 '사용 중'으로 바뀌는지
2. 내부망 질문 → 서버 답변, 진행 표시, 단말기 로그의 D-39 요약 줄
3. 서버를 끄거나 망을 끊고 질문 → 단말기 처리로 전환, 전환 안내, 오프라인 이력
4. 관리 화면에서 사용 중지 → 단말기 전체 삭제, 질문 막힘
5. 문서 등록 → 동기화 → 단말기 검색에 반영
