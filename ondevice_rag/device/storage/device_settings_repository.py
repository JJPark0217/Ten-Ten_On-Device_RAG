"""device_settings 테이블 읽기·쓰기 (상세설계서 7.3절, 체크리스트 D-37).

(key, value) 두 칸짜리 범용 테이블이다. value는 모두 TEXT라서, 정수·bool은 쓸 때 문자열로 바꾸고
읽을 때 get_int / get_bool로 되돌린다. 가능한 key 목록은 storage/schema.sql 맨 아래 주석에 있다.

트랜잭션:
    모든 메서드의 첫 인자는 SQLite 연결(conn)이다. 이 클래스는 commit·rollback을 하지 않는다.
    호출 쪽이 정한 트랜잭션 안에서 동작해야, 문서 상태 전환(D-25)처럼 여러 저장소를 한 번에
    바꾸는 작업이 전부 성공하거나 전부 취소된다(서버 DbVersionLedger.bump(conn, ...)와 같은 방식).

속성으로 쓰는 쪽 (DeviceSettingsView):
    ConnectionMonitor·AdaptiveRuntimeController 같은 곳은 `settings.db_version`처럼 속성으로 읽고
    `settings.device_status = ...`로 쓴다(설계서 6.3절 의사코드). 이 파일의 DeviceSettingsView가 그 모양을
    제공한다. 단, 속성에 접근할 때마다 연결을 새로 열어 따로 commit하므로 여러 값을 한 트랜잭션으로
    묶을 수 없다. 여러 값을 함께 바꾸는 곳(D-25 전환 등)은 DeviceSettingsRepository를 conn과 함께 쓴다.
"""
from __future__ import annotations

import logging
import sqlite3
import threading
from collections.abc import Callable, Iterable, Mapping
from contextlib import AbstractContextManager

from ondevice_rag.ragcore.domain.enums import DeviceStatus

logger = logging.getLogger(__name__)

# 오래된 DB 경고 기간(stale_warning_days)의 범위. DeviceStatusPresenter(D-34)와 같다(100년, timedelta 범위 안)
STALE_WARNING_DAYS_MAX = 36500

SettingValue = str | int | bool

_TRUE_TEXT = frozenset({"1", "true"})
_FALSE_TEXT = frozenset({"0", "false"})


def _to_text(value: SettingValue) -> str:
    """저장할 문자열로 바꾼다. str·int·bool 외의 값(None, float 등)은 TypeError.

    None을 str()로 바꾸면 'None'이 저장되고, 나중에 get_int가 ValueError를 내서 원인을 찾기 어렵다.
    그래서 쓰는 순간에 막는다. 값을 없애려면 key를 쓰지 않는다."""
    if isinstance(value, bool):   # bool은 int의 하위 클래스이므로 먼저 검사한다
        return "1" if value else "0"
    if isinstance(value, (str, int)):
        return str(value)
    raise TypeError(f"device_settings 값은 str·int·bool만 저장할 수 있습니다: {value!r} ({type(value).__name__})")


def parse_bool(text: str) -> bool:
    """저장된 문자열을 bool로 읽는다('1'·'true' → True, '0'·'false' → False, 대소문자 무시).
    그 밖의 값은 ValueError. get_bool과 get_many 결과를 직접 읽는 쪽(DeviceIdentityStore)이 같은 규칙을 쓴다."""
    lowered = text.lower()
    if lowered in _TRUE_TEXT:
        return True
    if lowered in _FALSE_TEXT:
        return False
    raise ValueError(f"{text!r}는 bool이 아닙니다")


class DeviceSettingsRepository:
    """device_settings 테이블 접근. 상태를 갖지 않으므로 하나를 여러 곳에서 같이 써도 된다."""

    def get(self, conn: sqlite3.Connection, key: str) -> str | None:
        """key의 값을 돌려준다. 없으면 None."""
        row = conn.execute("SELECT value FROM device_settings WHERE key = ?", (key,)).fetchone()
        return None if row is None else row[0]

    def get_many(self, conn: sqlite3.Connection, keys: list[str]) -> dict[str, str]:
        """주어진 key 중 있는 것만 {key: value}로 돌려준다."""
        if not keys:
            return {}
        marks = ", ".join("?" * len(keys))
        rows = conn.execute(
            f"SELECT key, value FROM device_settings WHERE key IN ({marks})", keys
        ).fetchall()
        return {row[0]: row[1] for row in rows}

    def get_int(self, conn: sqlite3.Connection, key: str) -> int | None:
        """정수로 읽는다. 없으면 None, 정수가 아닌 값이 들어 있으면 ValueError."""
        text = self.get(conn, key)
        if text is None:
            return None
        try:
            return int(text)
        except ValueError as e:
            raise ValueError(f"device_settings[{key!r}]={text!r}는 정수가 아닙니다") from e

    def get_bool(self, conn: sqlite3.Connection, key: str) -> bool | None:
        """bool로 읽는다('1'·'true' → True, '0'·'false' → False). 없으면 None, 그 밖의 값은 ValueError."""
        text = self.get(conn, key)
        if text is None:
            return None
        try:
            return parse_bool(text)
        except ValueError as e:
            raise ValueError(f"device_settings[{key!r}]={text!r}는 bool이 아닙니다") from e

    def set(self, conn: sqlite3.Connection, key: str, value: SettingValue) -> None:
        """key의 값을 쓴다. 이미 있으면 바꾼다. bool은 '1'/'0', 정수는 10진 문자열로 저장한다.
        str·int·bool 외의 값은 TypeError."""
        conn.execute(
            "INSERT INTO device_settings (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, _to_text(value)),
        )

    def set_many(self, conn: sqlite3.Connection, values: Mapping[str, SettingValue]) -> None:
        """여러 key를 쓴다. 호출 쪽 트랜잭션 안에서 한꺼번에 반영된다."""
        for key, value in values.items():
            self.set(conn, key, value)

    def delete_many(self, conn: sqlite3.Connection, keys: Iterable[str]) -> int:
        """key들을 없앤다(D-29 wipe_all). 없는 key는 무시하고, 지운 key 수를 돌려준다.
        없어진 key는 읽으면 None이다(DeviceSettingsView.db_version은 None → 연결 모니터가 0을 보낸다)."""
        deleted = 0
        for key in keys:
            deleted += conn.execute("DELETE FROM device_settings WHERE key = ?", (key,)).rowcount
        return deleted

    def set_if_absent(self, conn: sqlite3.Connection, values: Mapping[str, SettingValue]) -> None:
        """없는 key만 쓰고, 이미 있는 key는 그대로 둔다.

        "읽어 보고 없으면 만든다"를 두 연결이 동시에 하면 나중에 쓴 쪽이 덮어쓴다. 이 메서드로 쓰고
        다시 읽으면 먼저 commit한 쪽의 값으로 모두 수렴한다(SQLite는 쓰기를 한 번에 하나만 허용한다)."""
        for key, value in values.items():
            conn.execute(
                "INSERT INTO device_settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO NOTHING",
                (key, _to_text(value)),
            )


def _parse_int(text: str | None) -> int | None:
    return None if text is None else int(text)


def _parse_status(text: str | None) -> DeviceStatus | None:
    return None if text is None else DeviceStatus(text)


# DeviceSettingsView.get_many용: 속성 이름 → (저장 문자열을 읽는 함수, 깨졌을 때의 값). 읽는 규칙은 속성과 같다
_FIELDS: dict[str, tuple[Callable[[str | None], object], object]] = {
    "offline_locked": (lambda t: False if t is None else parse_bool(t), True),
    "device_token": (lambda t: t or None, None),
    "db_version": (_parse_int, None),
    "applied_level": (_parse_int, None),
    "device_status": (_parse_status, None),
}


class DeviceSettingsView:
    """device_settings를 속성처럼 읽고 쓰는 얇은 껍데기. DeviceSettingsRepository를 연결 처리와 함께 감싼다.

    connect  DB 연결을 여는 함수. `with connect() as conn:`으로 쓰며, 블록이 정상 종료되면 commit,
             예외면 rollback하고 닫는 컨텍스트 매니저를 돌려줘야 한다(ragcore.database_connection).
    repo     실제 읽기·쓰기를 맡을 저장소. 비우면 새로 만든다.

    제공하는 속성은 ConnectionMonitor·AdaptiveRuntimeController가 쓰는 6개다(PR #7, ISS-130).

        offline_locked      bool. 저장된 값이 없으면 False
        device_token        str | None
        db_version          int | None. 동기화 전이면 None(연결 모니터가 0으로 보낸다)
        applied_level       int | None
        device_status       DeviceStatus | None. 쓸 수 있다. 한 번도 확인하지 못했으면 None
        stale_warning_days  int | None. 쓸 수 있다. 오래된 DB 경고 기간(일, 1~36500). heartbeat 응답의 값을
                            연결 모니터가 저장하고 DeviceStatusPresenter(D-34)가 읽는다. 받은 적이 없으면 None

    저장된 값이 깨졌을 때 (정수 자리에 'abc', 모르는 device_status, bool이 아닌 offline_locked):
        읽는 쪽이 try로 감싸지 않아도 앱이 멈추지 않도록, 속성은 예외를 올리지 않고 아래 값을 돌려주며
        WARNING을 남긴다(같은 key·같은 값은 한 번만 남겨 5초 주기 읽기에서 로그가 쌓이지 않게 한다).
        엄격하게 거르는 쪽은 DeviceSettingsRepository(get_int·get_bool은 ValueError)다.

            device_status  → None   (연결 모니터가 PENDING으로 시작해 다음 확인에서 서버 응답으로 다시 쓴다)
            db_version     → None   (연결 모니터가 0으로 보내 서버가 동기화를 요구하고, 동기화가 다시 쓴다)
            applied_level  → None   (다음 동기화가 다시 쓴다)
            stale_warning_days → None (1~36500 밖이어도. 다음 heartbeat가 다시 쓴다)
            offline_locked → True   (고정으로 간주. 사용자가 일부러 오프라인으로 고정했을 수 있어, 서버에
                                     접속하는 쪽보다 접속하지 않는 쪽이 의도를 어길 위험이 작다)

    DB 자체를 읽지 못하는 경우(sqlite3.Error: 잠금 시간 초과, 파일 열기 실패 등)는 값을 지어낼 수 없으므로
    그대로 올린다. 질문 처리처럼 멈추면 안 되는 곳은 호출 쪽이 처리해야 한다.

    시작할 때의 주의 (D-40 조립 코드):
        ConnectionMonitor.__init__(PR #7)은 settings.device_status를 try 없이 읽는다. 그 순간 DB가 잠겨 있으면
        sqlite3.OperationalError로 생성이 실패한다. 이 경우 기본값으로 조용히 계속 가는 것보다 시작을 멈추고
        원인을 알리는 쪽이 낫다(설정을 읽지 못한 채 동작하게 되므로). 그래서 시작 조립 코드는 모니터·
        AdaptiveRuntimeController를 만들기 전에 DB를 먼저 열어(initialize_database 등) 이 오류를 시작 단계에서
        분명한 메시지로 드러내야 한다. 이 순서를 지키지 않으면 위 예외가 모니터 생성 중에 불투명하게 난다.

    여러 값을 같은 시점에 읽으려면 get_many("db_version", "applied_level")를 쓴다(SELECT 한 번).

    주의:
        - 속성에 접근할 때마다 연결을 새로 열고 따로 commit한다. 속성 하나는 그 자체로 원자적이지만,
          여러 속성을 연달아 쓰면 각각 따로 반영되고(중간에 멈추면 일부만 바뀜), 연달아 읽으면 서로
          다른 시점의 값을 볼 수 있다. 여러 값을 함께 바꾸는 곳은 DeviceSettingsRepository를 쓴다.
    """

    def __init__(
        self,
        connect: Callable[[], AbstractContextManager[sqlite3.Connection]],
        repo: DeviceSettingsRepository | None = None,
    ) -> None:
        self._connect = connect
        self._repo = repo or DeviceSettingsRepository()
        self._warned: set[tuple[str, str]] = set()
        self._warned_lock = threading.Lock()

    def _read(self, key: str, getter: Callable[[sqlite3.Connection, str], object], fallback: object):
        """getter로 읽고, 값이 깨져 ValueError가 나면 경고(같은 값은 한 번만) 후 fallback을 돌려준다."""
        with self._connect() as conn:
            try:
                return getter(conn, key)
            except ValueError:
                bad = self._repo.get(conn, key)
        self._warn_once(key, bad, fallback)
        return fallback

    def _warn_once(self, key: str, bad: str | None, fallback: object) -> None:
        with self._warned_lock:
            first = (key, bad) not in self._warned
            self._warned.add((key, bad))
        if first:
            logger.warning(
                "device_settings[%r]=%r는 읽을 수 없는 값입니다. %r(으)로 간주합니다. 값을 확인해 주세요.",
                key, bad, fallback,
            )

    def get_many(self, *names: str) -> dict[str, object]:
        """속성 이름 여러 개를 한 연결, 한 번의 SELECT로 읽어 {이름: 값}으로 돌려준다.

        속성을 하나씩 읽으면 그 사이에 다른 연결의 commit(D-25 전환처럼 두 값을 함께 바꾸는 쓰기)이 끼어
        한 번도 함께 있던 적이 없는 조합을 볼 수 있다. 이 메서드는 SELECT 한 문장으로 읽으므로 항상 같은
        시점의 값이다. 이름은 속성 5개(offline_locked, device_token, db_version, applied_level,
        device_status) 중 하나여야 하며 아니면 KeyError. 값이 없거나 깨졌을 때의 처리는 속성과 같다.
        """
        unknown = [n for n in names if n not in _FIELDS]
        if unknown:
            raise KeyError(f"읽을 수 없는 이름입니다: {unknown}. 가능한 이름: {sorted(_FIELDS)}")
        with self._connect() as conn:
            raw = self._repo.get_many(conn, list(dict.fromkeys(names)))
        result: dict[str, object] = {}
        for name in names:
            parse, fallback = _FIELDS[name]
            text = raw.get(name)
            try:
                result[name] = parse(text)
            except ValueError:
                self._warn_once(name, text, fallback)
                result[name] = fallback
        return result

    @property
    def offline_locked(self) -> bool:
        return self._read("offline_locked", lambda c, k: bool(self._repo.get_bool(c, k)), fallback=True)

    @property
    def device_token(self) -> str | None:
        with self._connect() as conn:
            return self._repo.get(conn, "device_token") or None

    @property
    def db_version(self) -> int | None:
        return self._read("db_version", self._repo.get_int, fallback=None)

    @property
    def applied_level(self) -> int | None:
        return self._read("applied_level", self._repo.get_int, fallback=None)

    @property
    def device_status(self) -> DeviceStatus | None:
        def get_status(conn: sqlite3.Connection, key: str) -> DeviceStatus | None:
            text = self._repo.get(conn, key)
            return None if text is None else DeviceStatus(text)

        return self._read("device_status", get_status, fallback=None)

    @device_status.setter
    def device_status(self, value: DeviceStatus) -> None:
        status = DeviceStatus(value)   # 잘못된 값이면 여기서 ValueError. 문자열 'ACTIVE'도 받는다
        with self._connect() as conn:
            self._repo.set(conn, "device_status", status.value)

    @property
    def stale_warning_days(self) -> int | None:
        def get_days(conn: sqlite3.Connection, key: str) -> int | None:
            text = self._repo.get(conn, key)
            if text is None:
                return None
            if not isinstance(text, str):   # BLOB 등. 화면(DeviceStatusPresenter)도 깨진 값으로 보므로 같게 본다
                raise ValueError(f"문자열이 아닙니다: {text!r}")
            days = int(text)
            if not 1 <= days <= STALE_WARNING_DAYS_MAX:
                raise ValueError(f"1~{STALE_WARNING_DAYS_MAX}이어야 합니다: {days}")
            return days

        return self._read("stale_warning_days", get_days, fallback=None)

    @stale_warning_days.setter
    def stale_warning_days(self, value: int) -> None:
        if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= STALE_WARNING_DAYS_MAX:
            raise ValueError(f"stale_warning_days는 1~{STALE_WARNING_DAYS_MAX}의 정수여야 합니다: {value!r}")
        with self._connect() as conn:
            self._repo.set(conn, "stale_warning_days", value)
