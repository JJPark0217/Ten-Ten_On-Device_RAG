"""
ConnectionMonitor: 5초마다 서버 heartbeat로 연결 상태·단말기 상태·서버 DB 버전을 확인한다
(D-07, D-08, D-09, 설계서 6.1절·6.3절·9.2절).

토큰이 없으면 heartbeat 대신 토큰 수령 요청으로 서버 연결과 승인 여부를 확인한다(5.5절 5번).
heartbeat가 2회 연속 실패하면 '연결 끊김', 1회 성공하면 '연결됨'으로 바꾼다.

관련 클래스: ServerApiClient(D-10~D-12), DeviceIdentityStore(D-15, D-16), DeviceSettingsView(D-37),
연결 상태를 쓰는 AdaptiveRuntimeController(D-01)·DeviceSyncAgent(D-21)·단말기 화면
"""

from __future__ import annotations

import logging
import ssl
import threading
import time
from collections.abc import Callable
from dataclasses import replace
from typing import TYPE_CHECKING, TypeVar

from ondevice_rag.device.models import LinkStatus, ServerApiError, ServerTimeout, ServerUnreachable, TokenMissing
from ondevice_rag.device.storage.device_settings_repository import STALE_WARNING_DAYS_MAX
from ondevice_rag.ragcore.domain.enums import DeviceStatus, ErrorCode

if TYPE_CHECKING:
    from ondevice_rag.device.remote.device_identity_store import DeviceIdentityStore  # D-15, D-16
    from ondevice_rag.device.remote.server_api_client import ServerApiClient  # D-10~D-14
    from ondevice_rag.device.storage.device_settings_repository import (  # D-37
        DeviceSettingsView,
    )
    from ondevice_rag.ragcore.domain.api_schemas import HeartbeatReply

logger = logging.getLogger(__name__)

LinkListener = Callable[[LinkStatus, LinkStatus], None]  # (이전 상태, 새 상태)

# 토큰 수령·복구 요청이 걸려 있을 때 stop()이 더 기다리는 시간(초). 복구 요청 제한 시간(DeviceIdentityStore의
# RECOVERY_TIMEOUT_S, 12초)보다 길다. 서버가 토큰을 저장한 뒤 응답을 받기 전에 프로그램이 끝나면 단말기는 그 토큰을
# 잃어 관리자 토큰 재설정이 다시 필요하므로, 걸려 있는 토큰 요청만은 끝까지 기다린다(ISS-154 ⑥). 멈추는 중에는 신원
# 저장소가 다음 요청을 보내지 않으므로 기다리는 것은 이미 나간 요청 하나다. 종료 전체(동기화 워커 3초 + 3초 + 이 값 +
# 자원 모니터 2초)는 systemd TimeoutStopSec(30초) 안이다. 단 요청 1개 기준이고(httpx 제한 시간은 연결·읽기 단계마다라
# 요청 하나가 제한 시간을 넘을 수 있다), 화면 서버(uvicorn)가 끝나는 시간은 넣지 않았다. 순환 import를 피하려고 값을 둔다.
CREDENTIAL_STOP_WAIT_S = 13.0

_T = TypeVar("_T")
_UNKNOWN = object()  # 저장된 단말기 상태를 읽지 못했다는 표시(None은 "저장된 값 없음")

# 서버가 단말기 토큰을 거절했고 스스로 다시 받지도 못했을 때 남기는 문구(관리자 토큰 재설정 필요)
_TOKEN_REJECTED_NOTE = "서버가 단말기 토큰을 받지 않습니다. 관리자 확인이 필요합니다"
_TOKEN_MISSING_MESSAGE = "서버는 토큰을 이미 내줬다고 답했습니다"
_TOKEN_MISSING_NOTE = "단말기에 토큰이 없습니다. 관리자 토큰 재설정이 필요합니다"
# 토큰 없이 보낸 요청(등록·토큰 수령)의 401 TOKEN_INVALID는 서버 계약상 등록 비밀값 불일치뿐이다(8.1절). 토큰 거절과
# 달리 토큰 재설정으로는 풀리지 않는다(ISS-176 ③. 서버 message에 이유가 함께 찍힌다)
_REGISTER_SECRET_NOTE = "등록 비밀값이 서버와 맞지 않습니다. 토큰 재설정으로는 풀리지 않으니 관리자 확인이 필요합니다"


class _TokenNotReceived(Exception):
    """토큰을 이미 수령한 것으로 서버가 답했는데 단말기에 토큰이 없다. 실패 종류를 구분하기 위한 내부 예외다."""

# TLS 때문에 연결하지 못했을 때 남기는 안내(ISS-142). 연결 실패는 보통 DEBUG로만 남기지만, TLS 실패는
# 설정을 고쳐야 풀리므로 연속 실패의 첫 회를 WARNING으로 남긴다.
TLS_VERIFY_NOTE = ("TLS 인증서 검증 실패: 고정한 인증서(tls.pinned_cert_path)가 서버 인증서와 다르거나, "
                   "서버 인증서에 접속 주소(IP SAN)가 없습니다")
TLS_OTHER_NOTE = "TLS 연결 실패: 서버와 TLS 설정(프로토콜·인증서 형식)이 맞지 않습니다"
# SSLError의 하위 분류지만 연결이 끊긴 것이라 일반 연결 실패로 본다
_TLS_CONNECTION_DROPS = (ssl.SSLEOFError, ssl.SSLZeroReturnError, ssl.SSLSyscallError)


def tls_problem(error: BaseException) -> str | None:
    """연결 실패의 원인 사슬(__cause__·__context__)에 TLS 오류가 있으면 안내 문구, 없으면 None.

    httpx는 ssl 오류를 ConnectError로, ServerApiClient는 그것을 ServerUnreachable로 감싸므로 사슬을 따라간다.
    사슬이 끊겨도 메시지에 CERTIFICATE_VERIFY_FAILED가 있으면 검증 실패로 본다.
    TLS 도중 연결이 끊긴 오류(SSLEOFError·SSLZeroReturnError·SSLSyscallError)는 설정 문제가 아니라 망 문제일 수
    있어 TLS 실패로 보지 않는다(None).
    """
    seen: set[int] = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, _TLS_CONNECTION_DROPS):
            return None
        if isinstance(current, ssl.SSLCertVerificationError) or "CERTIFICATE_VERIFY_FAILED" in str(current):
            return TLS_VERIFY_NOTE
        if isinstance(current, ssl.SSLError):
            return TLS_OTHER_NOTE
        current = current.__cause__ or current.__context__
    return None


class ConnectionMonitor:
    """서버 연결을 주기적으로 확인하고, 상태가 바뀌면 등록된 쪽에 알린다.

    다른 담당 항목에서 쓰는 것(설계서 이름 그대로):
    - api.heartbeat(db_version=, applied_level=) -> HeartbeatReply (D-12)
    - identity.try_pickup_credential() -> bool (D-15, D-16): 확인할 때마다 부른다. 토큰이 이미 있으면
      서버에 묻지 않고 True(저장하지 못한 토큰은 이때 다시 저장, 재시작 뒤에는 저장된 토큰을 읽어 옴),
      없으면 등록·토큰 수령을 요청해 받았으면 True, 승인 전이면 False. 서버에 닿지 못하면
      ServerUnreachable·ServerTimeout을 올려야 연결 실패로 센다. heartbeat에 토큰을 붙이는
      ServerApiClient도 같은 신원 저장소에서 토큰을 읽는다(token_provider)
    - identity.last_pickup_status (D-16): try_pickup_credential()이 False를 준 직후 서버가 토큰 없이 알려 준 상태.
      ACTIVE면 이미 수령했는데 단말기에 토큰이 없는 것이라 토큰 거절과 같이 실패로 세고 token_rejected를 켠다.
      PENDING·SUSPENDED는 정상 응답이다. 속성이 없거나 None이면 승인 전(PENDING)으로 본다.
    - identity.token, identity.recover_credential(rejected, *, should_stop) -> CredentialResponse | None (D-16):
      heartbeat 직전에 token을 읽어 두고, 서버가 그 토큰을 거절하면(401 TOKEN_INVALID) 그 토큰을 넘겨 한 번 복구를
      요청한다(관리자가 토큰을 재설정했으면 새 토큰이 온다). should_stop은 멈추는 중인지 알려 주는 함수다(ISS-154 ⑥).
      토큰을 바꾸는 곳은 이 확인 스레드뿐이다
    - settings(DeviceSettingsView, D-37): db_version·applied_level은 get_many로 같은 시점에 함께 읽고,
      device_status는 속성으로 읽고 쓴다.
      db_version이 없으면(동기화 전) 0으로 보낸다. 저장된 값이 깨졌으면 View가 경고와 함께 None을
      주고, DB 자체를 읽거나 쓰지 못하면 sqlite3.Error를 올린다. WAL이라 읽기는 쓰기 잠금에 막히지
      않지만, 상태가 바뀌어 저장해야 할 때는 다른 연결이 쓰기 잠금을 쥐고 있으면 그 연결의 busy
      timeout만큼 기다린다. 단말기 조립(D-40)에서는 연결 모니터에 짧은 timeout으로 여는 View를 넘기는
      것을 권한다(신원 저장소가 토큰을 다시 저장할 때의 대기는 이것으로 줄지 않는다)
    """

    def __init__(
        self,
        settings: DeviceSettingsView,
        api: ServerApiClient,
        identity: DeviceIdentityStore,
        interval_s: float = 5.0,  # device.heartbeat_interval_s
        failures_to_disconnect: int = 2,
    ) -> None:
        self._settings = settings
        self._api = api
        self._identity = identity
        self._interval_s = interval_s
        self._failures_to_disconnect = failures_to_disconnect

        # 처음 실행해 아직 확인하지 못했으면 PENDING(D-08). 연결은 확인 전이므로 끊김으로 시작한다.
        try:
            saved = settings.device_status  # 한 번도 확인하지 않았거나 깨진 값이면 None
        except Exception:  # DB를 읽지 못함(잠금 시간 초과, 스키마 없음 등): 첫 확인 결과로 덮어쓴다
            logger.exception("저장된 단말기 상태를 읽지 못해 PENDING으로 시작합니다")
            saved = None
        initial_status = DeviceStatus(saved or DeviceStatus.PENDING)
        self._current = LinkStatus(reachable=False, device_status=initial_status)
        self._failures = 0
        self._failure_kinds: set[tuple] = set()  # 이번 연속 실패에서 이미 크게 남긴 실패 종류
        self._save_failing = False  # 상태 저장이 실패하는 중이면 True(로그를 한 번만 크게 남긴다)
        self._days_save_failing = False   # 경고 기간 저장이 실패하는 중이면 True(ISS-130)
        self._bad_days: object = None     # 마지막으로 경고한 범위 밖 경고 기간(같은 값은 한 번만 남긴다)
        self._paused = False
        self._listeners: list[LinkListener] = []
        # 상태 교체와 알림을 한 줄로 세워, 알림이 상태가 바뀐 순서대로 나가게 한다.
        # listener 안에서 pause()를 불러도 막히지 않도록 같은 스레드는 다시 들어올 수 있게 한다.
        # current()는 잠그지 않고 읽는다.
        self._lock = threading.RLock()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._credential_busy = threading.Event()   # 토큰 수령·복구 요청을 보내는 중(stop()이 더 기다린다)

    # ------------------------------------------------------------ 바깥에서 쓰는 메서드 (D-07, D-09)

    def start(self) -> None:
        """heartbeat를 시작한다(D-07). 첫 확인은 바로 한다.

        pause()로 멈춘 뒤 다시 부르면 즉시 heartbeat를 재개한다(오프라인 모드 고정 해제).
        단말기를 오프라인 고정 상태로 켰다면 start()를 부르지 않는다.
        stop()이 끝내지 못한 이전 스레드가 아직 돌고 있으면 RuntimeError.
        """
        thread = self._thread
        if thread is not None and not self._stop.is_set():  # 이미 돌고 있음: 멈춤만 푼다
            with self._lock:
                self._paused = False
            self._wake.set()
            return
        if thread is not None and thread.is_alive():
            raise RuntimeError("이전 연결 확인 스레드가 아직 끝나지 않았습니다")
        with self._lock:
            self._paused = False
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="connection-monitor", daemon=True)
        self._thread.start()

    def pause(self) -> None:
        """heartbeat를 멈춘다(D-09, 오프라인 모드 고정). 서버와 통신하지 않으므로 '연결 끊김'으로 둔다."""
        with self._lock:
            self._paused = True
            self._failures = 0
            self._failure_kinds.clear()
            self._notify(self._swap(self._disconnected()))

    def stop(self, timeout_s: float = 3.0, credential_wait_s: float = CREDENTIAL_STOP_WAIT_S) -> None:
        """확인 스레드를 끝낸다. 프로그램 종료와 시험에서 쓴다.

        timeout_s 안에 끝나지 않으면(요청이 걸려 있음) 경고를 남기고 스레드를 계속 기억해 둔다. 그때 토큰 수령·복구
        요청이 걸려 있으면 그 응답을 받도록 credential_wait_s만큼 더 기다린다(받은 토큰을 잃지 않게, ISS-154 ⑥).
        heartbeat처럼 다른 요청은 더 기다리지 않는다.
        """
        self._stop.set()
        self._wake.set()
        thread = self._thread
        if thread is None:
            return
        thread.join(timeout_s)
        if thread.is_alive() and self._credential_busy.is_set():
            logger.info("토큰 요청의 응답을 받으려고 최대 %.1f초 더 기다립니다", credential_wait_s)
            thread.join(credential_wait_s)
            timeout_s += credential_wait_s
        if thread.is_alive():
            logger.warning("연결 확인 스레드가 %.1f초 안에 끝나지 않았습니다", timeout_s)
        else:
            self._thread = None

    def current(self) -> LinkStatus:
        """현재 연결 상태(D-09). 잠그지 않고 읽는다."""
        return self._current

    def on_change(self, listener: LinkListener) -> None:
        """상태가 바뀔 때마다 listener(이전 상태, 새 상태)를 부르게 등록한다(D-09).

        알림은 상태가 바뀐 순서대로 하나씩 나간다. 확인 스레드 또는 pause()를 부른 스레드에서
        불리며, 그동안 다음 상태 변경이 기다리므로 오래 걸리는 일은 listener 쪽에서 넘겨서 한다.
        """
        with self._lock:
            self._listeners.append(listener)

    # ------------------------------------------------------------ 확인 루프

    def _run(self) -> None:
        """멈춤 상태가 아니면 interval_s마다 한 번 확인한다. 멈춘 동안에는 start()·stop()을 기다린다."""
        while not self._stop.is_set():
            started = time.monotonic()
            if not self._paused:
                try:
                    self._check_once()
                except Exception:  # 안전망: 예상하지 못한 오류로 확인 스레드가 끝나지 않게 한다
                    logger.exception("서버 연결 확인 중 예상하지 못한 오류가 났습니다")
            timeout = None if self._paused else max(0.0, started + self._interval_s - time.monotonic())
            self._wake.wait(timeout)
            self._wake.clear()

    def _check_once(self) -> None:
        """서버에 한 번 물어보고 결과를 반영한다."""
        try:
            # 두 값을 한 번에 읽어 같은 시점의 값을 보낸다. 따로 읽으면 그 사이에 동기화(D-25)가 두 값을
            # 함께 바꿀 때 한 번도 함께 있던 적 없는 조합이 서버로 갈 수 있다.
            values = self._settings.get_many("db_version", "applied_level")
            db_version, applied_level = values["db_version"], values["applied_level"]
        except Exception as error:
            # 서버 탓은 아니지만 연결을 확인하지 못한 것은 같으므로 연속 실패로 센다. 한 번이면 연결
            # 상태를 그대로 두고, 계속되면 끊김으로 바꿔 '연결됨'이 확인 없이 남지 않게 한다.
            self._failed(error, logging.ERROR, "단말기 설정을 읽지 못해 연결을 확인하지 못했습니다", exc_info=True)
            return

        status_before = self._peek_status()  # 응답을 기다리는 사이 다른 곳이 상태를 바꿨는지 보려고 미리 읽는다(ISS-006 ①)
        reply: HeartbeatReply | None = None
        sent: str | None = None  # heartbeat에 붙인 토큰. 거절되면 이 토큰으로 복구를 요청한다
        rejected: ServerApiError | None = None
        token_missing = False  # 서버는 ACTIVE라는데 단말기에 토큰이 없다(이미 수령했는데 잃음)
        try:
            # 토큰 확인은 신원 저장소에 맡긴다(토큰이 있어도 매번 불러야 저장하지 못한 토큰을 다시 저장한다).
            picked = self._credential_request(
                lambda: self._identity.try_pickup_credential(should_stop=self._stop.is_set))
            if self._stop.is_set():
                # 멈추는 중: 남은 요청을 건너뛰었을 수 있어 결과를 반영하지 않고 heartbeat도 보내지 않는다(ISS-154 ⑥)
                return
            if not picked:
                # 서버가 토큰 없이 알려 준 상태. 없으면(상태를 알려 주지 않는 신원 저장소) 승인 전으로 본다(5.5절)
                status = DeviceStatus(getattr(self._identity, "last_pickup_status", None) or DeviceStatus.PENDING)
                token_missing = status is DeviceStatus.ACTIVE
            else:
                # 토큰이 있거나 방금 받았다. 토큰 수령은 서버에 묻지 않고 True를 줄 수 있으므로
                # heartbeat 응답으로 연결과 상태를 판정한다.
                sent = self._identity.token
                reply = self._api.heartbeat(
                    db_version=db_version if db_version is not None else 0,  # 동기화 전이면 0
                    applied_level=applied_level,
                )
                if reply is None:  # 본문 없는 응답: ServerApiClient는 204를 이미 오류로 올린다(ISS-087). 다른 api 구현 대비
                    raise ServerApiError(204, None, "heartbeat 응답에 본문이 없습니다")
                status = reply.device_status
        except (ServerUnreachable, ServerTimeout) as error:
            note = tls_problem(error)
            if note:  # 설정을 고쳐야 풀리는 실패: 종류별 첫 회를 WARNING으로(ISS-142)
                self._failed(error, logging.WARNING, note)
            else:     # 서버가 꺼졌거나 망이 끊김: 흔한 일이라 DEBUG
                self._failed(error, logging.DEBUG)
            return
        except ServerApiError as error:
            if error.code is ErrorCode.TOKEN_INVALID and sent is not None:
                # 서버가 가진 토큰을 거절했다. 복구는 이 except 밖에서 한다(여기서 난 예외는 아래 except로 가지 않는다).
                rejected = error
            elif error.code is ErrorCode.TOKEN_INVALID:
                # 토큰을 붙이지 않은 요청이다. 단말기 안에서 토큰이 없어 보내지 않았으면(TokenMissing) 토큰 없음,
                # 서버가 답했으면 등록 비밀값 불일치다(ISS-176 ③)
                note = _TOKEN_MISSING_NOTE if isinstance(error, TokenMissing) else _REGISTER_SECRET_NOTE
                self._failed(error, logging.ERROR, note)
                return
            elif error.status == 503:
                # 서버가 DB 잠금 때문에 잠시 못 받았다(서버 I-04: 본문은 {detail}뿐이라 code가 없다). 서버가 꺼진
                # 것처럼 흔한 일시 장애라 DEBUG로 남긴다. 연속 실패 수·끊김 판정은 그대로 센다. 500 같은 다른 5xx는
                # 서버 문제를 가리지 않도록 WARNING이다.
                self._failed(error, logging.DEBUG)
                return
            else:
                self._failed(error, logging.WARNING)
                return
        except Exception as error:
            self._failed(error, logging.WARNING)
            return
        if rejected is not None:
            assert sent is not None
            self._recover(rejected, sent)
            return
        status = DeviceStatus(status)
        if token_missing:
            # 서버가 알려 준 ACTIVE는 사실이므로 저장하되(오프라인 답변은 가능), 서버와는 통신할 수 없는 상태다.
            # 토큰이 있는 거절과 같이 실패로 세고 token_rejected를 켠다. 관리자 토큰 재설정이 필요하다.
            self._save_status(status)
            self._rejected(_TokenNotReceived(_TOKEN_MISSING_MESSAGE), status, note=_TOKEN_MISSING_NOTE)
            return
        # DB 쓰기는 잠금 밖에서 한다(pause()와 알림이 DB 잠금을 기다리지 않게). 확인하는 사이에
        # 오프라인 고정이 켜졌어도 서버가 실제로 알려 준 상태이므로 저장하고, 연결 상태만 반영하지 않는다.
        status = self._status_after_request(status, status_before)
        self._save_status(status)
        self._succeeded(status, reply)
        if reply is not None:   # 연결 상태를 먼저 반영한다(저장이 DB 잠금을 기다려도 늦지 않게)
            self._save_stale_warning_days(reply.stale_warning_days)

    def _succeeded(self, status: DeviceStatus, reply: HeartbeatReply | None) -> None:
        with self._lock:
            if self._paused:  # 확인하는 사이에 오프라인 고정이 켜졌으면 결과를 버린다
                return
            self._failures = 0
            self._failure_kinds.clear()
            previous = self._current
            if reply is None:
                new = LinkStatus(
                    reachable=True,
                    device_status=status,
                    server_db_version=previous.server_db_version,
                )
            else:
                new = LinkStatus(
                    reachable=True,
                    device_status=status,
                    server_db_version=reply.server_db_version,
                    sync_required=reply.sync_required,
                    wipe_required=reply.wipe_required,
                    wipe_seq=reply.wipe_seq,
                    results_ready=reply.results_ready,
                )
            changed = self._swap(new)
            if changed and not previous.reachable:
                logger.info("서버에 연결되었습니다")
            self._notify(changed)

    def _failed(
        self, error: Exception, level: int, note: str = "", exc_info: bool = False, changes: dict | None = None,
    ) -> None:
        """연결 확인 실패. 연속 실패 중 종류마다 처음 한 번만 level로 남기고, 나머지는 debug로 남긴다.
        서버 끊김이 이어지는 중에 새 종류(설정 읽기 실패·토큰 거절 등)가 나오면 그것도 level로 남긴다.
        두 종류가 번갈아 나와도 종류마다 한 번이다. exc_info가 참이면 level로 남길 때 traceback을 함께 남긴다.
        changes는 실패와 함께 바꿀 LinkStatus 필드(토큰 거절, _rejected)로, 끊김 전환과 합쳐 한 번에 교체·알린다."""
        with self._lock:
            if self._paused:
                return
            self._failures += 1
            kind = (type(error), getattr(error, "status", None), getattr(error, "code", None), note)
            loud = kind not in self._failure_kinds
            self._failure_kinds.add(kind)
            logger.log(
                level if loud else logging.DEBUG,
                "연결 확인 실패(%d회 연속): %s%s",
                self._failures,
                error,
                f" ({note})" if note else "",
                exc_info=error if (exc_info and loud) else None,
            )
            changed = None
            if self._failures >= self._failures_to_disconnect:
                changed = self._swap(replace(self._disconnected(), **(changes or {})))
                if changed and changed[0].reachable:
                    logger.info("서버 연결이 끊겼습니다")
            elif changes:
                changed = self._swap(replace(self._current, **changes))
            self._notify(changed)

    def _credential_request(self, call: Callable[[], _T]) -> _T:
        """토큰 수령·복구 요청을 부르는 동안 '토큰 요청 중' 표시를 켠다(stop()이 응답을 기다린다, ISS-154 ⑥)."""
        self._credential_busy.set()
        try:
            return call()
        finally:
            self._credential_busy.clear()

    def _recover(self, rejected: ServerApiError, sent: str) -> None:
        """서버가 heartbeat의 토큰(sent)을 거절했을 때 새 토큰을 한 번 요청한다. 확인 스레드에서 잠금 밖에서 부른다.

        토큰은 승인 뒤 한 번만 발급되므로 관리자가 토큰을 재설정했을 때만 새 토큰이 온다(5.5절).
        - 새 토큰이 왔으면 상태는 건드리지 않고 다음 확인을 바로 시작한다. 새 토큰으로 보낸 heartbeat가
          모든 값을 채운다(여기서 연결됨으로 바꾸면 동기화·삭제 지시 값이 한 번 꺼졌다 다시 켜진다).
        - 그 밖(토큰 없음, 복구 요청 실패)은 지금까지처럼 연속 실패로 센다. 응답에 상태가 있으면 저장하고
          LinkStatus에도 반영하며(예: 사용 중지), token_rejected를 켠다.
        멈춤·종료 중이면 요청하지 않는다(stop이 복구 요청을 기다리지 않게).
        """
        if self._stop.is_set() or self._paused:
            return
        reply = None
        try:
            # 수령 요청 뒤 404면 다시 등록까지 이어진다. 그사이 stop()이 오면 다시 등록은 보내지 않는다(ISS-154 ⑥)
            reply = self._credential_request(
                lambda: self._identity.recover_credential(sent, should_stop=self._stop.is_set))
        except (ServerUnreachable, ServerTimeout, ServerApiError) as error:
            logger.debug("토큰 복구 요청이 실패했습니다: %s", error)
        except Exception:
            logger.warning("토큰 복구 요청 중 예상하지 못한 오류가 났습니다", exc_info=True)
        if reply is not None and reply.device_token is not None:
            logger.info("서버에서 새 토큰을 받았습니다. 바로 연결을 다시 확인합니다")
            self._wake.set()
            return
        status = DeviceStatus(reply.status) if reply is not None else None
        if status is not None:
            self._save_status(status)  # DB 쓰기는 잠금 밖에서
        if status is DeviceStatus.PENDING and self._identity.token is None:
            # 서버에 이 단말기가 없어 다시 등록했고 거절된 옛 토큰을 지웠다. 서버가 새 승인 대기를 알려 준
            # 정상 응답이다(승인되면 토큰 수령 경로가 새 토큰을 받는다). 거절이 아니므로 실패로 세지 않는다.
            self._succeeded(status, None)
            return
        self._rejected(rejected, status)

    def _rejected(
        self, error: Exception, status: DeviceStatus | None, note: str = _TOKEN_REJECTED_NOTE,
    ) -> None:
        """토큰 거절·미수령을 반영한다. _failed와 같은 규칙으로 실패를 세면서 token_rejected를 켠다(status가 있으면
        그 상태로). 상태 교체와 알림은 한 번이다."""
        changes: dict = {"token_rejected": True}
        if status is not None:
            changes["device_status"] = status
        self._failed(error, logging.ERROR, note, changes=changes)

    def _peek_status(self) -> object:
        """저장된 단말기 상태를 읽는다. 값이 없으면 None, 읽지 못하면(DB 잠김·엄격한 settings의 깨진 값) _UNKNOWN.
        이 읽기는 연결 확인의 성패에 영향을 주지 않는다."""
        try:
            return self._settings.device_status
        except Exception:  # noqa: BLE001
            return _UNKNOWN

    def _status_after_request(self, status: DeviceStatus, before: object) -> DeviceStatus:
        """응답의 상태로 쓸 값. 요청을 보내는 사이 저장된 상태가 바뀌었으면(질문 처리가 403으로 SUSPENDED를 저장한
        경우, D-17) 응답은 그보다 앞선 서버 상태일 수 있으므로 저장된 값을 이번 상태로 쓴다. 서버가 정말 바뀌었다면
        다음 확인이 맞춘다(ISS-006 ①). 바뀌지 않았거나 저장된 값을 읽지 못하면 응답의 상태 그대로다."""
        if before is _UNKNOWN:
            return status
        stored = self._peek_status()
        if stored is _UNKNOWN or stored is None or stored == before:  # 읽지 못하면 바뀐 것을 알 수 없다
            return status
        try:
            kept = DeviceStatus(stored)
        except ValueError:
            return status
        if kept != status:
            logger.debug("응답을 기다리는 사이 단말기 상태가 %s로 바뀌어 이번 응답의 상태(%s)는 쓰지 않습니다", kept, status)
        return kept

    def _save_status(self, status: DeviceStatus) -> None:
        """D-08: 확인한 단말기 상태가 저장된 값과 다르면 저장한다. 실패하면 다음 확인 때 다시 저장한다.

        메모리에 기억해 둔 값이 아니라 저장된 값과 비교한다. 질문 처리(D-17)처럼 다른 곳이 상태를
        바꿔도 다음 확인에서 서버가 알려 준 상태로 맞춘다. 확인 스레드에서 잠금 밖에서 부른다.
        다른 곳이 상태를 쓴 직후라면 그 값을 서버 응답으로 되돌릴 수 있지만, 다음 확인에서 다시 맞춰진다.
        저장된 값이 깨졌으면 View가 None을 주므로 새 값으로 덮어쓰게 된다. 깨진 값에 ValueError를 내는
        엄격한 settings가 와도 같은 결과가 되도록 ValueError는 "저장된 값 없음"으로 본다.
        """
        try:
            try:
                stored = self._settings.device_status
            except ValueError:  # 엄격한 settings의 깨진 값: 새 값으로 덮어쓴다
                stored = None
            if stored != status:
                self._settings.device_status = status
        except Exception:
            if self._save_failing:
                logger.debug("단말기 상태(%s)를 다시 저장하지 못했습니다", status, exc_info=True)
            else:
                logger.exception("단말기 상태(%s)를 저장하지 못했습니다. 다음 확인 때 다시 저장합니다", status)
            self._save_failing = True
            return
        self._save_failing = False

    def _save_stale_warning_days(self, days: object) -> None:
        """D-08: heartbeat 응답의 오래된 DB 경고 기간(stale_warning_days, 서버 설정)이 저장된 값과 다르면 저장한다
        (ISS-130). DeviceStatusPresenter(D-34)가 이 값으로 경고를 판단한다. 확인 스레드에서 잠금 밖에서 부른다.

        - 이 속성이 없는 settings(속성 5개만 있던 예전 모양·시험용 가짜)면 건너뛴다.
        - 1~36500 밖이면 저장하지 않는다(같은 값은 한 번만 WARNING). 화면은 저장된 값이나 초기값을 그대로 쓴다.
        - 저장에 실패하면 다음 확인 때 다시 저장한다(처음 한 번만 크게 남긴다).
        - 오프라인 고정이 켜진 사이에도 서버가 실제로 알려 준 값이므로 저장한다(_save_status와 같다).
        """
        if not hasattr(type(self._settings), "stale_warning_days"):
            return
        if isinstance(days, bool) or not isinstance(days, int) or not 1 <= days <= STALE_WARNING_DAYS_MAX:
            if days != self._bad_days:
                logger.warning("서버가 보낸 오래된 DB 경고 기간(stale_warning_days=%r)이 1~%d일 밖이라 저장하지 않습니다",
                               days, STALE_WARNING_DAYS_MAX)
                self._bad_days = days
            return
        self._bad_days = None
        try:
            if self._settings.stale_warning_days != days:
                self._settings.stale_warning_days = days
        except Exception:
            if self._days_save_failing:
                logger.debug("오래된 DB 경고 기간(%d일)을 다시 저장하지 못했습니다", days, exc_info=True)
            else:
                logger.exception("오래된 DB 경고 기간(%d일)을 저장하지 못했습니다. 다음 확인 때 다시 저장합니다", days)
            self._days_save_failing = True
            return
        self._days_save_failing = False

    # ------------------------------------------------------------ 내부 보조 (잠금 안에서 부른다)

    def _disconnected(self) -> LinkStatus:
        """끊긴 상태. 단말기 상태와 서버 DB 버전은 마지막 값을 남긴다."""
        return replace(
            self._current,
            reachable=False,
            sync_required=False,
            wipe_required=False,
            wipe_seq=0,
            results_ready=False,
        )

    def _swap(self, new: LinkStatus) -> tuple[LinkStatus, LinkStatus] | None:
        """바뀌었으면 (이전, 새 상태)를, 같으면 None을 돌려준다."""
        previous = self._current
        if new == previous:
            return None
        self._current = new
        return previous, new

    def _notify(self, changed: tuple[LinkStatus, LinkStatus] | None) -> None:
        """listener 하나가 실패해도 나머지와 확인 스레드는 계속 돈다."""
        if changed is None:
            return
        for listener in list(self._listeners):
            try:
                listener(*changed)
            except Exception:
                logger.exception("연결 상태 알림을 처리하지 못했습니다")
