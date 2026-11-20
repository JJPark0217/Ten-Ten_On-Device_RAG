"""단말기 상태 표시 DeviceStatusPresenter (상세설계서 6.7절, 체크리스트 D-33·D-34, FR-27).

대화 화면(SCR-D01) 위쪽 상태 묶음(DeviceStatusView, device/models.py)을 만든다. 화면은 GET /ui/status
(ui_routes)로 이 결과를 받아 그리고, 주기적으로 다시 읽는다.

    첫째 줄  운용 모드 · Resource Level · 오프라인 모드 고정(자물쇠 아이콘)
    둘째 줄  권한 등급 · DB 버전 · 마지막 동기화 시각
    알림     오래된 DB 경고(D-34), 승인 대기·사용 중지 안내, 토큰 거절(token_rejected, 관리자 토큰 재설정 필요), 연결 상태 변화
    이 묶음에 없는 것: 사후 검증 알림 배지(안 읽은 판정 수)와 동기화 진행 막대. 둘 다 SCR-D01에 있지만
    다른 항목(사후 검증 확장 P-10 unread_count, 동기화 D-23 progress)의 값이라, /ui/status에 함께 실을지는 ui_routes(I-27)에서 정한다.

값을 읽는 곳:
    운용 모드          AdaptiveRuntimeController.decide_operating_mode(). 다음 질문이 쓸 모드와 같은 규칙이다
    오프라인 모드 고정  운용 모드가 OFFLINE_LOCKED인지. ARC는 offline_locked가 켜져 있을 때만 그 값을 준다
    Resource Level     ResourceMonitor.latest().level. ARC.current_resource()는 생성 직후 최대 2초를 기다려서
                       화면 갱신에는 쓰지 않는다
    연결·단말기 상태    ConnectionMonitor.current(). 메모리 값이라 DB를 읽지 않는다
    권한 등급·DB 버전·마지막 동기화 시각·경고 기간
                       device_settings의 applied_level·db_version·synced_at·stale_warning_days를 SELECT 한 번으로
                       읽는다(같은 시점의 값. 동기화 전환이 이 값들을 함께 바꾸기 때문이다)
    운용 모드는 ARC가 ConnectionMonitor.current()를 따로 읽어 정하므로, 그 사이 연결이 바뀌면 한 번의 갱신
    동안 reachable과 운용 모드가 어긋나 보일 수 있다(다음 갱신에서 맞춰진다).

device_settings 값의 형식 (쓰는 쪽과의 약속):
    synced_at           시간대가 있는 ISO 8601 문자열(datetime.isoformat(), 예: 2026-11-12T05:03:21.123456+00:00).
                        D-25 commit_switch가 동기화 전환과 같은 트랜잭션에서 쓴다. 시간대가 없으면 읽을 수 없는
                        값으로 본다(어느 시간대인지 모르면 경과 시간을 잴 수 없다)
    stale_warning_days  1~36500의 정수. heartbeat 응답의 stale_warning_days(서버 설정)다. 없거나 깨졌으면 7(초기값)

오래된 DB 판단 (D-34, is_db_stale):
    - 마지막 동기화 시각을 읽을 수 있으면 now - synced_at이 경고 기간보다 길 때 True다(딱 경고 기간이면 아직
      아니다).
    - 시계가 synced_at보다 하루 넘게 이르면 경과 시간을 알 수 없으므로 '시각을 모름'으로 본다. 하루 안쪽은
      재부팅 뒤 시계가 조금 늦는 경우(Pi 5에 RTC 전지가 없으면 fake-hwclock이 꺼질 때 시각으로 돌아간다)라
      경고하지 않는다.
    - 시각을 모르면: 동기화한 적이 있으면(db_version이나 synced_at이 저장돼 있음, 값이 깨졌어도) True다. DB가
      얼마나 오래됐는지 확인할 수 없으므로 경고하는 쪽을 택하고, 그 이유를 경고 로그로 한 번 남긴다. 동기화한
      적이 없으면 False다(경고 기간만 저장된 경우 포함). 문서가 없다는 안내는 질문할 때 따로 한다(EmptyLocalIndex).

실패 처리:
    화면이 주기적으로 부르므로 snapshot()·is_db_stale()은 실행 중 오류를 올리지 않는다. 읽지 못한 값은 None
    (모름)으로 두고 경고 로그를 남긴다. 같은 원인(같은 예외 종류와 메시지, 또는 같은 저장값)은 다시 읽힐 때까지
    한 번만 남긴다.
    - DB를 읽지 못함(sqlite3.Error, 파일·폴더 문제의 OSError): settings_ok=False, 권한 등급·DB 버전·동기화 시각은
      None, db_stale은 False(동기화했는지 모름)
    - 저장된 값이 깨짐(형식이 틀림, 문자열이 아님): 그 값만 None(경고 기간은 7)
    - 운용 모드를 정하지 못함(ARC가 DB를 읽지 못함 등): 운용 모드·오프라인 모드 고정은 None
    - 자원 스냅샷이 아직 없음(ResourceMonitor.start() 전): Resource Level은 None
    시간대가 없는 now처럼 호출 쪽 실수는 그대로 올린다.
"""
from __future__ import annotations

import logging
import sqlite3
import threading
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Protocol

from ondevice_rag.device.models import DeviceStatusView, LinkStatus
from ondevice_rag.device.storage.device_settings_repository import STALE_WARNING_DAYS_MAX, DeviceSettingsRepository
from ondevice_rag.ragcore.domain.enums import OperatingMode, ResourceLevel
from ondevice_rag.ragcore.domain.objects import ResourceSnapshot

__all__ = ["DeviceStatusPresenter", "DeviceStatusView", "STALE_WARNING_DAYS_DEFAULT"]

logger = logging.getLogger(__name__)

STALE_WARNING_DAYS_DEFAULT = 7          # 6.7절 초기값. 서버가 heartbeat로 다른 값을 줄 수 있다
# 시계가 synced_at보다 이만큼까지 이르면 재부팅 뒤 늦은 시계로 본다. 최소 경고 기간(1일)보다 길게 잡지 않는다
# (그 안쪽의 음수 경과 시간은 경고 기간을 넘을 수 없어서, 경과 시간 비교만으로 판단해도 되기 때문이다)
CLOCK_BEHIND_TOLERANCE = timedelta(days=1)
_MAX_WARNING_DAYS = STALE_WARNING_DAYS_MAX   # 100년. 이보다 크면 깨진 값으로 본다(timedelta 범위도 넘지 않게). 저장 쪽과 같은 값

_KEYS = ["db_version", "applied_level", "synced_at", "stale_warning_days"]


# ---------------------------------------------------------------- 받는 객체의 모양

class _Runtime(Protocol):           # AdaptiveRuntimeController (D-01)
    def decide_operating_mode(self) -> OperatingMode: ...


class _Resources(Protocol):         # ResourceMonitor (D-02~D-06)
    def latest(self) -> ResourceSnapshot: ...


class _Link(Protocol):              # ConnectionMonitor (D-07~D-09)
    def current(self) -> LinkStatus: ...


@dataclass(frozen=True)
class _Stored:
    """device_settings에서 읽은 값(해석 뒤). DB를 읽지 못했으면 ok가 False이고 나머지는 기본값이다."""

    ok: bool = True
    db_version: int | None = None
    applied_level: int | None = None
    synced_at: datetime | None = None   # 없거나 읽을 수 없으면 None
    synced_once: bool = False           # db_version이나 synced_at이 저장돼 있다(값이 깨졌어도)
    synced_at_stored: bool = False      # synced_at 값이 저장돼 있다(깨졌어도)
    stale_warning_days: int = STALE_WARNING_DAYS_DEFAULT


def _require_aware(now: object) -> datetime:
    if not isinstance(now, datetime):
        raise TypeError(f"now는 datetime이어야 합니다: {now!r}")
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError(f"now에 시간대가 없습니다: {now!r}")
    return now


def _text(value: object) -> str:
    if not isinstance(value, str):          # 손으로 고쳐 BLOB이 들어간 경우(TEXT 열이라 숫자는 문자열로 바뀐다)
        raise ValueError(f"문자열이 아닙니다({type(value).__name__})")
    return value


def _int(value: object) -> int:
    return int(_text(value))


def _utc_time(value: object) -> datetime:
    """synced_at 값을 UTC datetime으로. 시간대가 없으면 ValueError."""
    at = datetime.fromisoformat(_text(value))
    if at.tzinfo is None or at.utcoffset() is None:
        raise ValueError("시간대가 없습니다")
    return at.astimezone(timezone.utc)


def _days(value: object) -> int:
    """stale_warning_days 값을 일수로. 정수가 아니거나 1~36500 밖이면 ValueError."""
    days = _int(value)
    if not 1 <= days <= _MAX_WARNING_DAYS:
        raise ValueError(f"1~{_MAX_WARNING_DAYS}이어야 합니다: {days}")
    return days


class DeviceStatusPresenter:
    """대화 화면 위쪽 상태 묶음(D-33)과 오래된 DB 경고 판단(D-34).

    connect  DB 연결을 여는 함수(`with connect() as conn:`). device_settings를 읽기만 한다.
    now      지금 시각(시간대가 있는 datetime). 시험에서 바꿔 끼운다.
    상태를 갖지 않으며(로그 중복 방지용 표시만 있다) 여러 스레드에서 같이 불러도 된다.
    """

    def __init__(
        self,
        *,
        runtime: _Runtime,
        resources: _Resources,
        link: _Link,
        connect: Callable[[], AbstractContextManager[sqlite3.Connection]],
        repo: DeviceSettingsRepository | None = None,
        now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ) -> None:
        self._runtime = runtime
        self._resources = resources
        self._link = link
        self._connect = connect
        self._repo = repo or DeviceSettingsRepository()
        self._now = now
        self._failing: dict[str, str] = {}      # 지금 실패 중인 대상 → 원인(같은 원인은 한 번만 로그)
        self._lock = threading.Lock()

    # ------------------------------------------------------------ 공개 API

    def snapshot(self) -> DeviceStatusView:
        """지금 상태 묶음(D-33). 읽지 못한 값은 None으로 채우고 예외를 올리지 않는다."""
        now = _require_aware(self._now())
        link = self._link.current()
        mode = self._operating_mode()
        stored = self._read_settings()
        return DeviceStatusView(
            operating_mode=mode,
            resource_level=self._resource_level(),
            access_level=stored.applied_level,
            db_version=stored.db_version,
            synced_at=stored.synced_at,
            db_stale=self._stale(stored, now),
            stale_warning_days=stored.stale_warning_days,
            offline_locked=None if mode is None else mode is OperatingMode.OFFLINE_LOCKED,
            device_status=link.device_status,
            reachable=link.reachable,
            settings_ok=stored.ok,
            token_rejected=link.token_rejected,
        )

    def is_db_stale(self, now: datetime) -> bool:
        """마지막 동기화 뒤 경고 기간이 지났는지(D-34). 답변 말풍선(SCR-D03)의 경고에도 쓴다.

        now는 시간대가 있는 datetime이어야 한다(아니면 TypeError·ValueError). DB를 읽지 못하면 False."""
        now = _require_aware(now)
        return self._stale(self._read_settings(), now)

    # ------------------------------------------------------------ 판단

    def _stale(self, stored: _Stored, now: datetime) -> bool:
        """오래된 DB인지(모듈 설명의 규칙)."""
        if stored.synced_at is not None:
            behind = stored.synced_at - now
            if behind <= CLOCK_BEHIND_TOLERANCE:
                self._recovered("clock")
                return now - stored.synced_at > timedelta(days=stored.stale_warning_days)
            self._failed("clock", f"시계({now.isoformat()})가 마지막 동기화 시각보다 {behind}만큼 이릅니다",
                         reason_key="behind")
        elif stored.synced_once and not stored.synced_at_stored:     # 깨진 값이면 _parse가 이미 경고했다
            self._failed("synced_at", "동기화 기록(db_version)은 있는데 마지막 동기화 시각(synced_at)이 없어 "
                         "오래된 DB 경고를 띄웁니다", reason_key="missing")
        elif not stored.synced_once and stored.ok:   # 동기화 기록이 모두 지워짐(전체 삭제 등): 표시를 지운다
            self._recovered("clock")
            self._recovered("synced_at")
        # 시각을 모른다: 동기화한 적이 있으면 경고, 없으면(또는 DB를 읽지 못함) 아니다
        return stored.synced_once

    # ------------------------------------------------------------ 읽기

    def _operating_mode(self) -> OperatingMode | None:
        try:
            mode = self._runtime.decide_operating_mode()
        except Exception as e:     # ARC가 DB(offline_locked)를 읽지 못함 등
            self._failed("operating_mode", e)
            return None
        self._recovered("operating_mode")
        return mode

    def _resource_level(self) -> ResourceLevel | None:
        try:
            level = self._resources.latest().level
        except Exception as e:     # start() 전이면 RuntimeError
            self._failed("resource", e)
            return None
        self._recovered("resource")
        return level

    def _read_settings(self) -> _Stored:
        try:
            with self._connect() as conn:
                raw = self._repo.get_many(conn, _KEYS)
        except (sqlite3.Error, OSError) as e:
            self._failed("device_settings", e)
            return _Stored(ok=False)
        self._recovered("device_settings")
        return _Stored(
            db_version=self._parse("db_version", raw.get("db_version"), _int),
            applied_level=self._parse("applied_level", raw.get("applied_level"), _int),
            synced_at=self._parse("synced_at", raw.get("synced_at"), _utc_time),
            synced_once=raw.get("db_version") is not None or raw.get("synced_at") is not None,
            synced_at_stored=raw.get("synced_at") is not None,
            stale_warning_days=self._parse("stale_warning_days", raw.get("stale_warning_days"), _days,
                                           STALE_WARNING_DAYS_DEFAULT),
        )

    def _parse(self, key: str, value: object, parse: Callable[[object], object], missing: object = None):
        """저장된 값을 해석한다. 값이 없으면 missing, 깨졌으면 경고 후 missing.

        OverflowError도 깨진 값으로 본다(0001-01-01T00:00+05:00처럼 UTC로 바꾸면 범위를 벗어나는 시각)."""
        if value is None:
            if key != "synced_at":              # synced_at이 없는 경우의 경고는 _stale이 정한다
                self._recovered(key)
            return missing
        try:
            parsed = parse(value)
        except (ValueError, OverflowError) as e:
            self._failed(key, f"device_settings[{key!r}]={value!r}를 읽을 수 없어 모르는 값으로 둡니다: {e}",
                         reason_key=repr(value))
            return missing
        self._recovered(key)
        return parsed

    # ------------------------------------------------------------ 로그

    def _failed(self, what: str, error: Exception | str, *, reason_key: str | None = None) -> None:
        """같은 원인은 다시 읽힐 때까지 한 번만 경고한다. 화면이 몇 초마다 부르기 때문이다.

        원인은 예외 종류와 메시지(또는 reason_key)로 구분한다. 예외로 실패하면 첫 로그에 traceback을 붙인다
        (start() 전의 RuntimeError처럼 예상된 것도 붙어, 시작 직후 한 번 남을 수 있다). 메시지가 매번 바뀌는
        예외는 매번 남는다(지금 쓰는 sqlite3·OSError·ResourceMonitor의 메시지는 고정이다)."""
        if isinstance(error, Exception):
            reason = reason_key or f"{type(error).__name__}: {error}"
            message = f"상태 표시용 {what}를 읽지 못했습니다: {reason}"
            exc_info = error
        else:
            reason = reason_key or error
            message = error
            exc_info = None
        with self._lock:
            first = self._failing.get(what) != reason
            self._failing[what] = reason
        if first:
            logger.warning(message, exc_info=exc_info)

    def _recovered(self, what: str) -> None:
        with self._lock:
            had = self._failing.pop(what, None) is not None
        if had:
            logger.info("상태 표시용 %s를 다시 읽었습니다", what)
