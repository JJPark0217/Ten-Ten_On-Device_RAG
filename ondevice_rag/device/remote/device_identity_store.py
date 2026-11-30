"""단말기 신원 보관소 (상세설계서 5.5절·7.3절·8.1절, 체크리스트 D-15·D-16, FR-05).

단말기가 서버에 "나는 누구다"를 증명하는 데 쓰는 값을 만들고 보관한다.

    device_id    단말기 고유 번호(UUID). 처음 실행할 때 한 번 만든다.
    reg_secret   32바이트 등록 비밀값. 토큰을 받을 때 본인 확인용으로 쓴다. 서버에는 해시만 저장된다.
    token        관리자가 승인한 뒤 서버가 1회만 내려주는 인증 토큰. 이후 모든 요청의 Bearer 헤더에 붙는다.

보관 위치 (7.3절): 단말기 SQLite의 device_settings 테이블. 비밀값과 토큰은 이 테이블에만 둔다.

    device_id, reg_secret, device_name, device_token   위 값들(device_name은 등록 때 서버에 알려 준 이름)
    registered                                          등록 요청을 서버에 이미 보냈는지('1'/'0')

    SQLite 파일(db/device.sqlite3)의 권한을 600으로 두는 일은 DB 파일을 만드는 쪽(초기화 코드)의 몫이다.

등록부터 토큰 수령까지의 순서 (5.5절):
    1. ensure_identity()로 device_id와 reg_secret을 만들어 둔다 (D-15).
    2. 등록 요청(POST /devices/register)을 보내면 서버가 PENDING 레코드를 만든다.
    3. 관리자가 승인하면 ACTIVE가 되지만 토큰은 이때 만들지 않는다.
    4. try_pickup_credential()이 reg_secret으로 토큰 수령을 요청한다 (D-16).
       승인 전이면 PENDING 응답이 오고, 승인 뒤 첫 요청에서만 토큰 원문이 내려온다.
    5. 받은 토큰을 보관한다. ServerApiClient는 token_provider로 이 값을 요청마다 읽는다.

다른 구성요소와의 관계:
    - 서버로 요청을 보내는 일은 직접 하지 않고 ServerApiClient(register_device, pickup_credential)에 맡긴다.
    - ConnectionMonitor가 확인 주기(5초)마다 try_pickup_credential()을 부른다. 토큰이 이미 있으면 서버에 묻지
      않고 True를 준다(저장하지 못한 토큰은 이때 다시 저장한다).
    - 가진 토큰을 서버가 거절하면(heartbeat 401 TOKEN_INVALID) ConnectionMonitor가 recover_credential()을 부른다.
      관리자가 토큰을 재설정했다면 서버가 새 토큰을 한 번 내려주고, 아니면 상태만 준다.
    - DB 접근은 DeviceSettingsRepository로 한다. 이 클래스는 요청마다 DB를 읽지 않도록 값을 메모리에 두고,
      바뀔 때만 DB에 쓴다(token은 요청마다 읽히므로).

연결 방법 (ServerApiClient가 토큰을 읽고, 이 객체가 ServerApiClient를 쓰므로 서로 참조한다):
    store = None
    api = ServerApiClient(server_url, token_provider=lambda: store.token)
    store = DeviceIdentityStore(lambda: database_connection(db_path), api)
"""
from __future__ import annotations

import logging
import secrets
import socket
import sqlite3
import threading
import uuid
from collections.abc import Callable
from contextlib import AbstractContextManager

from ondevice_rag.device.remote.server_api_client import ServerApiClient
from ondevice_rag.device.storage.device_settings_repository import DeviceSettingsRepository, parse_bool
from ondevice_rag.device.models import ServerApiError
from ondevice_rag.ragcore.domain.api_schemas import CredentialResponse
from ondevice_rag.ragcore.domain.enums import DeviceStatus, ErrorCode

logger = logging.getLogger(__name__)

# 토큰 복구 요청의 제한 시간(초). 서버가 토큰을 저장한 뒤 단말기가 먼저 끊으면 단말기는 그 토큰을 잃어
# token_rejected가 이어진다(PR #32 검토 2번). 그래서 서버의 DB 쓰기 잠금 대기보다 제한 시간이 길어야 한다.
# 서버의 대기는 라우트마다 다르다: 토큰 수령(/credential, I-03)은 0.5초(device_routes.CREDENTIAL_DB_WAIT_S)라
# 이 제한 시간보다 한참 짧고, 등록(/register)은 server/main.py의 connect_database 기본 10초다. 아래 값은
# 가장 긴 10초 기준을 그대로 둔 여유 있는 값이다(일반 수령의 제한 시간은 ServerApiClient.TIMEOUT_DEFAULT 10초).
# 토큰 읽기(token)는 잠금을 쓰지 않아 질문 처리는 막히지 않는다. 토큰 수령·복구 요청이 걸려 있으면
# ConnectionMonitor.stop()이 그 응답을 CREDENTIAL_STOP_WAIT_S(13초)까지 더 기다린다(ISS-154 ⑥).
SERVER_DB_LOCK_WAIT_S = 10.0
RECOVERY_TIMEOUT_S = SERVER_DB_LOCK_WAIT_S + 2.0

# device_settings의 key
KEY_DEVICE_ID = "device_id"
KEY_REG_SECRET = "reg_secret"
KEY_DEVICE_NAME = "device_name"
KEY_DEVICE_TOKEN = "device_token"
KEY_REGISTERED = "registered"
KEY_SYNC_FAIL_COUNT = "sync_fail_count"
# 서버에 이 단말기가 없어(404) 다시 등록했을 때 다음 동기화를 전체 재동기화로 만드는 값(ISS-226). 서버 DB를 새로
# 만들었으면(새 Pod 등) 단말기가 가진 doc_id·DB 버전이 새 서버의 것과 우연히 같아 바뀐 것만 받는 동기화가 틀릴 수
# 있다. DeviceSyncAgent는 sync_fail_count가 FAIL_COUNT_FOR_FULL_RESYNC(3) 이상이면 계획 요청에 catalog_damaged를
# 실어 전체 재동기화를 받고, 전환이 성공하면 0으로 돌린다. 순환 import를 피하려고 값을 둔다(시험이 같은지 본다).
FULL_RESYNC_FAIL_COUNT = 3

ConnectFn = Callable[[], AbstractContextManager[sqlite3.Connection]]


def _is_not_found(error: ServerApiError) -> bool:
    """서버에 이 단말기가 없다는 응답(404 NOT_FOUND)인가. 본문에 code가 없는 404(경로 오류 등)는 해당하지 않는다."""
    return error.status == 404 and error.code is ErrorCode.NOT_FOUND


class DeviceIdentityStore:
    """단말기의 device_id·등록 비밀값·토큰을 만들고 보관한다.

    connect      DB 연결을 여는 함수. `with connect() as conn:`으로 쓰며, 블록이 정상 종료되면 commit,
                 예외면 rollback하고 닫는 컨텍스트 매니저를 돌려줘야 한다(ragcore.database_connection).
    api          등록 요청과 토큰 수령 요청을 보낼 ServerApiClient.
    device_name  등록 요청 때 서버에 알려 줄 이름. 비우면 컴퓨터 이름. 승인 때 관리자가 바꿀 수 있다.
    settings     device_settings 접근 객체. 테스트에서 바꿔 끼울 수 있다.
    """

    def __init__(
        self,
        connect: ConnectFn,
        api: ServerApiClient,
        device_name: str | None = None,
        settings: DeviceSettingsRepository | None = None,
    ) -> None:
        self._connect = connect
        self._api = api
        self._settings = settings or DeviceSettingsRepository()
        self._device_name = device_name or socket.gethostname()
        # 연결 모니터 스레드(try_pickup_credential)와 요청 스레드(token 읽기)가 같이 쓴다.
        self._lock = threading.RLock()
        self._device_id: str | None = None
        self._reg_secret: str | None = None
        self._registered = False
        self._token: str | None = None
        # 서버에서 받은 토큰을 DB에 저장하지 못했으면 True. 다음 try_pickup_credential() 때 다시 저장한다.
        self._token_unsaved = False
        # 마지막 토큰 수령 요청에서 서버가 토큰 없이 알려 준 상태. 토큰을 받았거나 이미 갖고 있으면 None.
        # 쓰고 읽는 쪽은 모두 연결 확인 스레드다(ConnectionMonitor가 False 반환 직후 읽는다).
        self._last_pickup_status: DeviceStatus | None = None

    @property
    def last_pickup_status(self) -> DeviceStatus | None:
        """try_pickup_credential()이 False를 돌려준 직후, 서버가 토큰 없이 알려 준 상태(PENDING·SUSPENDED·ACTIVE).
        ACTIVE면 서버는 이미 토큰을 내줬는데 단말기에 없다는 뜻이다(관리자 토큰 재설정이 필요)."""
        return self._last_pickup_status

    @property
    def device_id(self) -> str | None:
        """ensure_identity() 전에는 None."""
        return self._device_id

    @property
    def token(self) -> str | None:
        """현재 토큰. 아직 받지 못했으면 None. ServerApiClient의 token_provider로 쓴다."""
        return self._token

    # (D-15)
    def ensure_identity(self) -> None:
        """처음 실행이면 device_id(UUID)와 32바이트 reg_secret을 만들어 device_settings에 저장하고,
        이미 있으면 아무것도 바꾸지 않는다.

        몇 번 불러도 같은 값이 유지돼야 한다(멱등).
        프로그램이 두 번 동시에 떠서 함께 처음 실행이 되어도 device_id는 하나로 정해진다:
        "없을 때만 넣기"로 쓰고 DB에서 다시 읽으므로, 먼저 저장한 쪽의 값을 양쪽이 같이 쓴다."""
        with self._lock:
            if self._device_id is not None:
                return
            if self._load():
                return
            device_id = str(uuid.uuid4())
            # 네 값은 한 트랜잭션으로 쓴다. 일부만 저장된 채 끊기면 다음 실행이 '깨짐'으로 판단하기 때문이다.
            with self._connect() as conn:
                self._settings.set_if_absent(conn, {
                    KEY_DEVICE_ID: device_id,
                    KEY_REG_SECRET: secrets.token_hex(32),  # 32바이트 (16진수 64자)
                    KEY_DEVICE_NAME: self._device_name,
                    KEY_REGISTERED: False,
                })
            if not self._load():
                raise RuntimeError("단말기 신원을 저장했지만 다시 읽지 못했습니다")
            if self._device_id == device_id:
                logger.info("단말기 신원을 새로 만들었습니다 (device_id=%s)", self._device_id)
            else:
                logger.warning("동시에 실행된 다른 프로세스가 만든 단말기 신원을 씁니다 (device_id=%s)", self._device_id)

    # (D-16)
    def try_pickup_credential(self, *, should_stop: Callable[[], bool] | None = None) -> bool:
        """서버에 등록 요청과 토큰 수령 요청을 보내고, 받은 토큰을 보관한다.
        토큰을 보관했거나 이미 갖고 있으면 True, 서버에 닿았지만 토큰을 받지 못했으면 False를 돌려준다.
        False는 두 경우다: 서버가 아직 승인 전이라고 답했을 때, 그리고 이미 토큰을 수령한 뒤 단말기가 토큰을
        잃었을 때(서버는 토큰을 한 번만 내려주므로 응답 상태가 ACTIVE여도 토큰은 없다. 관리자가 토큰을 재설정하면
        다음 호출에서 받는다). 이 둘은 반환값만으로 구분되지 않는다(응답의 상태가 호출 측에 전달되지 않는 설계 공백).
        토큰을 가진 채 서버가 거절한 경우는 이 메서드가 아니라 recover_credential()이 다룬다.

        서버에 연결하지 못하면(ServerUnreachable, ServerTimeout) 예외를 그대로 올린다. False로 바꾸면
        호출 측(ConnectionMonitor)이 "서버에 닿았고 승인 전"으로 읽어, 서버가 꺼져 있어도 연결됨으로
        보이고 연속 실패 횟수도 세지 못한다. 호출 측은 다음 주기에 다시 부르면 되고, 등록 요청이 아직
        나가지 않았으면 등록부터 이어서 보낸다.

        서버가 오류 응답을 보낸 경우(ServerApiError)는 그대로 올린다. 재시도로 해결되지 않을 수 있어
        호출 측이 원인을 보고 판단해야 한다.

        서버 요청이 성공한 뒤의 저장 실패(등록 표시, 토큰)는 예외로 올리지 않고 로그만 남긴다. sqlite3.Error만이
        아니라 연결 함수가 내는 다른 예외(폴더 만들기 OSError 등)도 같다(ISS-081). 메모리 값은 유지되므로 이 실행
        동안은 정상 동작한다. 토큰은 저장하지 못한 채 True를 돌려주며, 이후 이 메서드를 부를 때마다 서버에 묻지
        않고 저장만 다시 시도한다. ConnectionMonitor는 저장 여부와 상관없이 메모리 토큰(token)으로 바로 heartbeat를
        보낸다. 신원을 처음 읽거나 만드는 단계(ensure_identity)의 DB 오류(sqlite3.Error)와 저장된 신원이 깨진
        경우(ValueError)는 그대로 올린다.

        should_stop이 참을 주면(호출 측이 멈추는 중) 다음 서버 요청(등록, 토큰 수령, 404 뒤 다시 등록과 다시 수령)을
        보내지 않고 False를 돌려준다. 한 번 부를 때 요청이 최대 4개 이어지므로, 멈추는 중에는 이미 나간 요청 하나만
        끝나게 한다(ISS-154 ⑥). 이때 False는 '승인 전'이라는 뜻이 아니며 호출 측은 결과를 반영하지 않는다."""
        stopping = should_stop if should_stop is not None else (lambda: False)
        with self._lock:
            self.ensure_identity()  # 재시작 직후에는 DB에 저장된 토큰을 먼저 읽어와야 한다
            if self._token is not None:
                self._last_pickup_status = None
                if self._token_unsaved:
                    self._retry_save_token()
                return True
            assert self._device_id is not None and self._reg_secret is not None

            if not self._registered:
                if stopping():
                    return False
                self._api.register_device(self._device_id, self._device_name, self._reg_secret)
                self._registered = True
                # 등록을 마쳤다는 표시. 다음부터 등록 요청을 다시 보내지 않는다.
                # 저장에 실패해도 서버에는 이미 등록됐으므로 토큰 수령을 이어 간다.
                try:
                    self._write({KEY_REGISTERED: True})
                except Exception as error:   # noqa: BLE001 - sqlite3.Error 밖의 연결 실패(OSError 등)도 같다(ISS-081)
                    logger.warning("등록 표시를 DB에 저장하지 못했습니다 (%s). 재시작하면 등록 요청을 다시 보냅니다.", error)
            if stopping():
                return False
            try:
                reply = self._api.pickup_credential(self._device_id, self._reg_secret)
            except ServerApiError as error:
                if not _is_not_found(error):
                    raise
                if stopping():
                    return False
                # 서버에 이 단말기가 없다(서버 DB 초기화 등). 같은 device_id·비밀값으로 다시 등록하고 한 번만 다시 묻는다.
                # 두 번째 오류는 그대로 올린다. registered 표시는 이미 참이고, 서버의 등록은 멱등이라 저장하지 않는다.
                logger.warning("서버에 이 단말기가 없어 다시 등록합니다 (device_id=%s)", self._device_id)
                registered = self._api.register_device(self._device_id, self._device_name, self._reg_secret)
                if registered.status is DeviceStatus.PENDING:
                    self._mark_full_resync(None)
                if stopping():
                    return False
                reply = self._api.pickup_credential(self._device_id, self._reg_secret)

            if reply.device_token is None:
                # 승인 전(PENDING)이거나, 이미 수령했는데 단말기가 토큰을 잃은 경우(ACTIVE), 사용 중지(SUSPENDED).
                logger.debug("토큰 아직 없음 (서버 상태: %s)", reply.status)
                self._last_pickup_status = DeviceStatus(reply.status)
                return False

            # 서버는 원문을 한 번만 보내므로 저장보다 먼저 메모리에 둔다.
            self._last_pickup_status = None
            self._token = reply.device_token
            try:
                self._write({KEY_DEVICE_TOKEN: self._token})
            except Exception as error:   # noqa: BLE001 - 어떤 저장 실패든 '저장 안 됨'을 남겨 다시 저장한다(ISS-081)
                self._token_unsaved = True
                logger.error(
                    "토큰을 DB에 저장하지 못했습니다 (%s). 다음 확인 때 다시 저장합니다. "
                    "그 전에 프로그램이 꺼지면 토큰을 잃으니 관리자 확인이 필요합니다.", error,
                )
            return True

    def recover_credential(
        self, rejected: str, *, should_stop: Callable[[], bool] | None = None,
    ) -> CredentialResponse | None:
        """서버가 거절한 토큰(rejected) 대신 새 토큰을 받아 온다. 연결 확인 스레드에서만 부른다.

        관리자가 토큰을 재설정하면 서버는 옛 토큰을 무효로 하고 새 토큰을 한 번 내려준다(서버 reset_credential).
        rejected는 거절당한 요청에 실제로 붙인 토큰이다. 지금 토큰이 그것과 다르면(이미 바뀜) 서버에 묻지 않고
        None을 돌려준다. 토큰이 없을 때도 None이다(그 경우는 try_pickup_credential()이 다룬다).

        그 밖에는 등록 비밀값으로 토큰 수령을 요청하고(제한 시간 RECOVERY_TIMEOUT_S) 서버 응답을 돌려준다.
        - 새 토큰이 왔으면 메모리 토큰을 바꾸고 저장한다. 저장에 실패해도 예외 없이 응답을 돌려주며,
          try_pickup_credential()처럼 다음 호출 때 다시 저장한다.
        - 토큰이 없으면(이미 수령한 ACTIVE, SUSPENDED, PENDING) 옛 토큰을 지우지 않는다. 지우면 승인 대기로
          잘못 보이고, 서버 쪽 일시 이상으로 온 거절에 토큰을 영구히 잃는다. 응답의 상태는 호출 측이 쓴다.
        서버에 이 단말기가 없다는 404 NOT_FOUND(서버 DB 초기화 등)이면 같은 device_id·비밀값으로 다시 등록한다.
        새 승인 대기(PENDING)가 되면 옛 토큰을 지우고 그 상태를 돌려준다(관리자가 다시 승인하면 try_pickup_credential이
        새 토큰을 받는다). 그 밖의 ServerUnreachable·ServerTimeout·ServerApiError(401 비밀값 불일치 등)는 그대로
        올리고 옛 토큰은 그대로 둔다.

        should_stop이 참을 주면(호출 측이 멈추는 중) 404 뒤의 다시 등록 요청을 보내지 않고 None을 돌려준다. 수령
        요청과 다시 등록이 이어지면 둘이 합쳐 RECOVERY_TIMEOUT_S의 두 배까지 걸리므로 두 번째 요청을 막는다(ISS-154 ⑥).
        이미 나간 요청(RECOVERY_TIMEOUT_S까지)은 ConnectionMonitor.stop()이 응답을 기다린다. 다시 등록을 건너뛰면 옛 토큰은
        그대로 두므로 다음 실행의 heartbeat가 다시 거절되어 복구를 처음부터 한다.
        """
        with self._lock:
            if self._token is None or self._token != rejected:
                return None
            assert self._device_id is not None and self._reg_secret is not None
            try:
                reply = self._api.pickup_credential(
                    self._device_id, self._reg_secret, timeout=RECOVERY_TIMEOUT_S,
                )
            except ServerApiError as error:
                if not _is_not_found(error):
                    raise
                if should_stop is not None and should_stop():
                    logger.info("멈추는 중이라 서버에 다시 등록하지 않습니다. 다음 실행에서 다시 복구합니다")
                    return None
                return self._reregister_after_not_found()
            if reply.device_token is None:
                logger.debug("토큰 복구: 새 토큰 없음 (서버 상태: %s)", reply.status)
                return reply

            # 서버는 원문을 한 번만 보내므로 저장보다 먼저 메모리에 둔다.
            self._token = reply.device_token
            try:
                self._write({KEY_DEVICE_TOKEN: self._token})
            except Exception as error:   # noqa: BLE001 - ISS-081
                self._token_unsaved = True
                logger.error(
                    "새로 받은 토큰을 DB에 저장하지 못했습니다 (%s). 다음 확인 때 다시 저장합니다. "
                    "그 전에 프로그램이 꺼지면 거절된 옛 토큰이 남아 관리자 토큰 재설정이 다시 필요합니다.", error,
                )
            else:
                self._token_unsaved = False
                logger.info("서버가 거절한 토큰을 새 토큰으로 바꿨습니다")
            return reply

    def _reregister_after_not_found(self) -> CredentialResponse:
        """서버에 이 단말기가 없다(404 NOT_FOUND, 서버 DB 초기화 등)고 해서 같은 device_id·비밀값으로 다시 등록한다.
        _lock 안에서 부른다. 등록 요청 오류는 그대로 올린다.

        서버가 새 승인 대기(PENDING) 레코드를 만들었으면 가진 토큰은 이제 어느 레코드의 것도 아니므로 지운다.
        그러면 일반 승인 대기 흐름(try_pickup_credential)이 되어, 관리자가 다시 승인한 뒤 새 토큰을 받는다.
        지우지 못해도(DB 오류) 메모리에서는 지워 둔다. 재시작하면 옛 토큰이 돌아오지만 서버가 401로 거절하고
        복구가 다시 등록 응답을 받으므로 같은 상태로 돌아온다. 응답의 상태를 호출 측에 돌려준다."""
        assert self._device_id is not None and self._reg_secret is not None
        logger.warning("서버에 이 단말기가 없어 다시 등록합니다 (device_id=%s)", self._device_id)
        registered = self._api.register_device(
            self._device_id, self._device_name, self._reg_secret, timeout=RECOVERY_TIMEOUT_S,
        )
        reply = CredentialResponse(status=registered.status)
        if reply.status is DeviceStatus.PENDING:
            self._token = None
            self._token_unsaved = False
            self._mark_full_resync([KEY_DEVICE_TOKEN])
        return reply

    def _mark_full_resync(self, delete_keys: list[str] | None) -> None:
        """서버가 이 단말기를 새 승인 대기(PENDING) 레코드로 다시 만들었다(서버 DB가 새로 생겼을 수 있음, ISS-226).
        delete_keys(옛 토큰)를 지우고, 같은 트랜잭션에서 다음 동기화가 전체 재동기화가 되게 sync_fail_count를
        FULL_RESYNC_FAIL_COUNT 이상으로 둔다(이미 크면 그대로). 실패해도 예외를 올리지 않고 경고만 남긴다."""
        try:
            with self._connect() as conn:
                if delete_keys:
                    self._settings.delete_many(conn, delete_keys)
                try:
                    current = self._settings.get_int(conn, KEY_SYNC_FAIL_COUNT) or 0
                except ValueError:
                    current = 0
                if current < FULL_RESYNC_FAIL_COUNT:
                    self._settings.set(conn, KEY_SYNC_FAIL_COUNT, FULL_RESYNC_FAIL_COUNT)
            logger.warning("서버에 새로 등록됐으므로 승인 뒤 첫 동기화는 전체 재동기화로 합니다 (ISS-226)")
        except Exception as error:   # noqa: BLE001 - ISS-081
            if delete_keys:
                logger.warning("서버가 거절한 옛 토큰을 DB에서 지우지 못했습니다(전체 재동기화 표시도 함께 못 씀) (%s)", error)
            else:
                logger.warning("전체 재동기화 표시를 DB에 쓰지 못했습니다 (%s)", error)

    def _retry_save_token(self) -> None:
        """저장하지 못한 토큰을 다시 저장한다. 실패해도 예외를 올리지 않고 다음 호출 때 다시 시도한다.

        첫 실패는 try_pickup_credential()이 ERROR로 남겼으므로, 재시도 실패는 DEBUG로만 남겨
        DB가 계속 안 열릴 때 확인 주기(5초)마다 같은 로그가 쌓이지 않게 한다."""
        try:
            self._write({KEY_DEVICE_TOKEN: self._token})
        except Exception as error:   # noqa: BLE001 - ISS-081
            logger.debug("토큰 저장을 다시 시도했지만 실패했습니다: %s", error)
            return
        self._token_unsaved = False
        logger.info("이전에 저장하지 못한 토큰을 DB에 저장했습니다")

    # DB 입출력

    def _load(self) -> bool:
        """저장된 값을 메모리로 읽는다. 저장된 신원이 있으면 True, 하나도 없으면(처음 실행) False.

        device_id·reg_secret 중 하나만 있으면 ValueError.
        다시 만들면 device_id가 바뀌어 서버에서 다른 단말기가 되므로 덮어쓰지 않는다.

        registered가 bool로 읽히지 않으면 신원을 거부하지 않고 '아직 등록 요청 전'(False)으로 보고 key와 값을
        WARNING으로 남긴다(ISS-082). 토큰이 있으면 registered는 쓰이지 않고, 없으면 등록 요청을 한 번 더 보낼 뿐이다
        (서버의 등록은 같은 device_id·비밀값에 멱등이고 상태를 바꾸지 않는다). 토큰이 없으면 등록에 성공한 뒤 올바른
        값으로 다시 쓴다. 토큰이 있으면 등록을 보내지 않으므로 값은 고쳐지지 않고, 시작할 때마다 이 경고가 남는다.

        모든 값을 검증한 뒤에 한꺼번에 메모리에 넣는다. 도중에 예외가 나면 아무것도 넣지 않으므로
        다음 호출이 처음부터 다시 읽고 같은 오류를 낸다. 일부만 넣은 채 남으면 ensure_identity()가
        "이미 읽음"으로 보고 통과해, 토큰을 모르는 채 등록 요청을 다시 보내게 된다."""
        with self._connect() as conn:
            saved = self._settings.get_many(
                conn, [KEY_DEVICE_ID, KEY_REG_SECRET, KEY_REGISTERED, KEY_DEVICE_TOKEN]
            )
        device_id = saved.get(KEY_DEVICE_ID)
        reg_secret = saved.get(KEY_REG_SECRET)
        if device_id is None and reg_secret is None:
            return False
        if not device_id or not reg_secret:
            raise ValueError("단말기 신원 설정이 불완전합니다 (device_id와 reg_secret 중 하나만 있음)")
        raw_registered = saved.get(KEY_REGISTERED, "0")
        try:
            registered = parse_bool(raw_registered)
        except ValueError:   # BLOB(bytes)도 parse_bool에서 ValueError다
            logger.warning(
                "device_settings[%r]=%r는 bool이 아닙니다. 등록 요청 전으로 보고 다음 확인 때 등록 요청을 다시 보냅니다.",
                KEY_REGISTERED, raw_registered,
            )
            registered = False
        token = saved.get(KEY_DEVICE_TOKEN) or None

        self._device_id = device_id
        self._reg_secret = reg_secret
        self._registered = registered
        self._token = token
        self._token_unsaved = False
        return True

    def _write(self, values: dict[str, str | bool]) -> None:
        with self._connect() as conn:
            self._settings.set_many(conn, values)
