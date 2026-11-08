"""단말기 신원 보관소 (상세설계서 5.5절·8.1절, 체크리스트 D-15·D-16, FR-05).

단말기가 서버에 "나는 누구다"를 증명하는 데 쓰는 값을 만들고 보관한다.

    device_id    단말기 고유 번호(UUID). 처음 실행할 때 한 번 만든다.
    reg_secret   32바이트 등록 비밀값. 토큰을 받을 때 본인 확인용으로 쓴다. 서버에는 해시만 저장된다.
    token        관리자가 승인한 뒤 서버가 1회만 내려주는 인증 토큰. 이후 모든 요청의 Bearer 헤더에 붙는다.

등록부터 토큰 수령까지의 순서 (5.5절):
    1. ensure_identity()로 device_id와 reg_secret을 만들어 둔다 (D-15).
    2. 등록 요청(POST /devices/register)을 보내면 서버가 PENDING 레코드를 만든다.
    3. 관리자가 승인하면 ACTIVE가 되지만 토큰은 이때 만들지 않는다.
    4. try_pickup_credential()이 reg_secret으로 토큰 수령을 요청한다 (D-16).
       승인 전이면 PENDING 응답이 오고, 승인 뒤 첫 요청에서만 토큰 원문이 내려온다.
    5. 받은 토큰을 보관한다. ServerApiClient는 token_provider로 이 값을 요청마다 읽는다.

다른 구성요소와의 관계:
    - 서버로 요청을 보내는 일은 직접 하지 않고 ServerApiClient(register_device, pickup_credential)에 맡긴다.
    - ConnectionMonitor가 토큰이 없을 때 heartbeat 대신 try_pickup_credential()을 5초마다 부른다.

연결 방법 (ServerApiClient가 토큰을 읽고, 이 객체가 ServerApiClient를 쓰므로 서로 참조한다):
    store = None
    api = ServerApiClient(server_url, token_provider=lambda: store.token)
    store = DeviceIdentityStore(identity_path, api)
"""
from __future__ import annotations

import json
import logging
import os
import secrets
import socket
import threading
import uuid
from pathlib import Path

from ondevice_rag.device.models import ServerTimeout, ServerUnreachable
from ondevice_rag.device.remote.server_api_client import ServerApiClient

logger = logging.getLogger(__name__)


class DeviceIdentityStore:
    """단말기의 device_id·등록 비밀값·토큰을 만들고 보관한다.

    path         신원 파일 위치(JSON). 비밀값과 토큰이 들어 있으므로 커밋하지 않고 권한을 600으로 둔다.
    api          등록 요청과 토큰 수령 요청을 보낼 ServerApiClient.
    device_name  등록 요청 때 서버에 알려 줄 이름. 비우면 컴퓨터 이름. 승인 때 관리자가 바꿀 수 있다.
    """

    def __init__(self, path: Path | str, api: ServerApiClient, device_name: str | None = None) -> None:
        self._path = Path(path)
        self._api = api
        self._device_name = device_name or socket.gethostname()
        # 연결 모니터 스레드(try_pickup_credential)와 요청 스레드(token 읽기)가 같이 쓴다.
        self._lock = threading.RLock()
        self._device_id: str | None = None
        self._reg_secret: str | None = None
        self._registered = False
        self._token: str | None = None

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
        """처음 실행이면 device_id(UUID)와 32바이트 reg_secret을 만들어 파일로 저장하고,
        이미 있으면 아무것도 바꾸지 않는다.

        몇 번 불러도 같은 값이 유지돼야 한다(멱등).

        비밀값이 들어 있으므로 파일 권한은 소유자만 읽고 쓰게(600) 한다."""
        with self._lock:
            if self._device_id is not None:
                return
            if self._path.exists():
                self._load()
                return
            self._device_id = str(uuid.uuid4())
            self._reg_secret = secrets.token_hex(32)  # 32바이트 (16진수 64자)
            self._registered = False
            self._token = None
            self._save()
            logger.info("단말기 신원을 새로 만들었습니다 (device_id=%s)", self._device_id)

    # (D-16)
    def try_pickup_credential(self) -> bool:
        """서버에 등록 요청과 토큰 수령 요청을 보내고, 받은 토큰을 보관한다.
        토큰을 보관했거나 이미 갖고 있으면 True, 아직 받지 못했으면 False를 돌려준다.
        * False가 되는 경우: 승인 대기(PENDING) 중이거나, 서버에 연결하지 못했을 때.

        서버 연결 실패(ServerUnreachable, ServerTimeout)는 예외로 올리지 않고 False로 처리해
        호출 측(ConnectionMonitor)이 다음 주기에 다시 시도하게 한다.

        서버가 오류 응답을 보낸 경우(ServerApiError)는 그대로 올린다. 재시도로 해결되지 않을 수 있어
        호출 측이 원인을 보고 판단해야 한다."""
        with self._lock:
            self.ensure_identity()  # 재시작 직후에는 파일에서 저장된 토큰을 먼저 읽어와야 한다
            if self._token is not None:
                return True
            assert self._device_id is not None and self._reg_secret is not None

            try:
                if not self._registered:
                    self._api.register_device(self._device_id, self._device_name, self._reg_secret)
                    self._registered = True
                    self._save()  # 등록을 마쳤다는 표시. 다음부터 등록 요청을 다시 보내지 않는다.
                reply = self._api.pickup_credential(self._device_id, self._reg_secret)
            except (ServerUnreachable, ServerTimeout) as error:
                logger.debug("토큰 수령 실패, 다음 주기에 다시 시도합니다: %s", type(error).__name__)
                return False

            if reply.device_token is None:
                # 승인 전(PENDING)이거나, 이미 수령했는데 단말기가 토큰을 잃은 경우.
                logger.debug("토큰 아직 없음 (서버 상태: %s)", reply.status)
                return False

            # 서버는 원문을 한 번만 보내므로 저장보다 먼저 메모리에 둔다.
            self._token = reply.device_token
            try:
                self._save()
            except OSError:
                logger.error("토큰을 파일에 저장하지 못했습니다. 프로그램을 끄면 토큰을 잃으니 관리자 확인이 필요합니다.")
            return True

    # 파일 입출력

    def _load(self) -> None:
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
            self._device_id = data["device_id"]
            self._reg_secret = data["reg_secret"]
        except (OSError, ValueError, KeyError) as error:
            # 다시 만들면 device_id가 바뀌어 서버에서 다른 단말기가 되므로 덮어쓰지 않는다.
            raise ValueError(f"단말기 신원 파일을 읽을 수 없습니다: {self._path}") from error
        self._registered = bool(data.get("registered", False))
        self._token = data.get("token")

    def _save(self) -> None:
        data = {
            "device_id": self._device_id,
            "reg_secret": self._reg_secret,
            "registered": self._registered,
            "token": self._token,
        }
        self._path.parent.mkdir(parents=True, exist_ok=True)
        # 임시 파일에 쓴 뒤 바꿔치기: 쓰다 꺼져도 기존 파일이 깨지지 않는다.
        # 처음부터 600으로 만들어 잠깐이라도 다른 사용자가 읽을 수 있는 순간이 없게 한다.
        tmp = self._path.with_name(self._path.name + ".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f)
        os.replace(tmp, self._path)
