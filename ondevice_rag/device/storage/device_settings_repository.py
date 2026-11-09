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

import sqlite3
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager

from ondevice_rag.ragcore.domain.enums import DeviceStatus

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

    def set_if_absent(self, conn: sqlite3.Connection, values: Mapping[str, SettingValue]) -> None:
        """없는 key만 쓰고, 이미 있는 key는 그대로 둔다.

        "읽어 보고 없으면 만든다"를 두 연결이 동시에 하면 나중에 쓴 쪽이 덮어쓴다. 이 메서드로 쓰고
        다시 읽으면 먼저 commit한 쪽의 값으로 모두 수렴한다(SQLite는 쓰기를 한 번에 하나만 허용한다)."""
        for key, value in values.items():
            conn.execute(
                "INSERT INTO device_settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO NOTHING",
                (key, _to_text(value)),
            )


class DeviceSettingsView:
    """device_settings를 속성처럼 읽고 쓰는 얇은 껍데기. DeviceSettingsRepository를 연결 처리와 함께 감싼다.

    connect  DB 연결을 여는 함수. `with connect() as conn:`으로 쓰며, 블록이 정상 종료되면 commit,
             예외면 rollback하고 닫는 컨텍스트 매니저를 돌려줘야 한다(ragcore.database_connection).
    repo     실제 읽기·쓰기를 맡을 저장소. 비우면 새로 만든다.

    제공하는 속성은 ConnectionMonitor·AdaptiveRuntimeController가 쓰는 5개다(PR #7).

        offline_locked   bool. 저장된 값이 없으면 False
        device_token     str | None
        db_version       int | None. 동기화 전이면 None(연결 모니터가 0으로 보낸다)
        applied_level    int | None
        device_status    DeviceStatus | None. 쓸 수 있는 유일한 속성. 한 번도 확인하지 못했으면 None

    주의:
        - 속성에 접근할 때마다 연결을 새로 열고 따로 commit한다. 속성 하나는 그 자체로 원자적이지만,
          여러 속성을 연달아 쓰면 각각 따로 반영되고(중간에 멈추면 일부만 바뀜), 연달아 읽으면 서로
          다른 시점의 값을 볼 수 있다. 여러 값을 함께 바꾸는 곳은 DeviceSettingsRepository를 쓴다.
        - 저장된 값이 형식에 맞지 않으면(정수 자리에 'abc', 모르는 device_status 등) 조용히 넘기지 않고
          ValueError를 올린다.
    """

    def __init__(
        self,
        connect: Callable[[], AbstractContextManager[sqlite3.Connection]],
        repo: DeviceSettingsRepository | None = None,
    ) -> None:
        self._connect = connect
        self._repo = repo or DeviceSettingsRepository()

    @property
    def offline_locked(self) -> bool:
        with self._connect() as conn:
            return bool(self._repo.get_bool(conn, "offline_locked"))   # 값이 없으면 고정 아님

    @property
    def device_token(self) -> str | None:
        with self._connect() as conn:
            return self._repo.get(conn, "device_token") or None

    @property
    def db_version(self) -> int | None:
        with self._connect() as conn:
            return self._repo.get_int(conn, "db_version")

    @property
    def applied_level(self) -> int | None:
        with self._connect() as conn:
            return self._repo.get_int(conn, "applied_level")

    @property
    def device_status(self) -> DeviceStatus | None:
        with self._connect() as conn:
            text = self._repo.get(conn, "device_status")
        if text is None:
            return None
        try:
            return DeviceStatus(text)
        except ValueError as e:
            raise ValueError(f"device_settings['device_status']={text!r}는 단말기 상태가 아닙니다") from e

    @device_status.setter
    def device_status(self, value: DeviceStatus) -> None:
        status = DeviceStatus(value)   # 잘못된 값이면 여기서 ValueError. 문자열 'ACTIVE'도 받는다
        with self._connect() as conn:
            self._repo.set(conn, "device_status", status.value)
