"""DeviceSettingsView 테스트. 속성 접근이 ConnectionMonitor·AdaptiveRuntimeController(PR #7)의 사용 방식과 맞는지,
그리고 속성마다 따로 commit된다는 한계가 의도대로인지 확인한다. 실제 파일 DB를 쓴다."""
from __future__ import annotations

import logging
import sqlite3
from contextlib import contextmanager

import pytest

from ondevice_rag.device.storage.device_settings_repository import (
    DeviceSettingsRepository,
    DeviceSettingsView,
)
from ondevice_rag.ragcore.domain.enums import DeviceStatus


REPO_LOGGER = "ondevice_rag.device.storage.device_settings_repository"


@pytest.fixture
def view(connect) -> DeviceSettingsView:
    return DeviceSettingsView(connect)


def saved(connect) -> dict[str, str]:
    with connect() as conn:
        return {row["key"]: row["value"] for row in conn.execute("SELECT key, value FROM device_settings")}


def put(connect, **values) -> None:
    with connect() as conn:
        DeviceSettingsRepository().set_many(conn, values)


# ---------------------------------------------------------------- 읽기

def test_저장된_값이_없으면_None_또는_False(view):
    assert view.offline_locked is False
    assert view.db_version is None
    assert view.applied_level is None
    assert view.device_status is None


def test_저장된_값을_타입에_맞게_읽는다(connect, view):
    put(connect, offline_locked=True, device_token="tok-1", db_version=57, applied_level=2, device_status="ACTIVE")
    assert view.offline_locked is True
    assert view.db_version == 57 and isinstance(view.db_version, int)
    assert view.applied_level == 2
    assert view.device_status is DeviceStatus.ACTIVE


def test_토큰은_View로_읽지_않는다(connect, view):
    """ISS-083: 토큰 판단은 DeviceIdentityStore.token(메모리 토큰)으로 한다. DB 값은 저장 실패 중 메모리와 다를 수 있다."""
    put(connect, device_token="tok-1")
    assert not hasattr(view, "device_token")
    with pytest.raises(KeyError):
        view.get_many("device_token")


def test_다른_연결에서_바뀐_값을_다음_읽기에서_본다(connect, view):
    put(connect, db_version=1)
    assert view.db_version == 1
    put(connect, db_version=2)
    assert view.db_version == 2


# ---------------------------------------------------------------- 깨진 저장값: 예외 대신 안전한 기본값 + 경고

@pytest.mark.parametrize("attr", ["db_version", "applied_level"])
def test_정수가_아닌_값은_None으로_읽고_경고한다(connect, view, caplog, attr):
    put(connect, **{attr: "abc"})
    with caplog.at_level(logging.WARNING, logger=REPO_LOGGER):
        assert getattr(view, attr) is None
    assert f"'{attr}'" in caplog.text and "'abc'" in caplog.text


def test_모르는_device_status는_None으로_읽고_경고한다(connect, view, caplog):
    put(connect, device_status="FOO")
    with caplog.at_level(logging.WARNING, logger=REPO_LOGGER):
        assert view.device_status is None
    assert "device_status" in caplog.text and "'FOO'" in caplog.text


def test_bool이_아닌_offline_locked는_고정으로_간주하고_경고한다(connect, view, caplog):
    """사용자가 일부러 고정했을 수 있어 서버에 접속하는 쪽보다 접속하지 않는 쪽이 안전하다."""
    put(connect, offline_locked="yes")
    with caplog.at_level(logging.WARNING, logger=REPO_LOGGER):
        assert view.offline_locked is True
    assert "offline_locked" in caplog.text


def test_같은_깨진_값은_경고를_한_번만_남긴다(connect, view, caplog):
    put(connect, device_status="FOO")
    with caplog.at_level(logging.WARNING, logger=REPO_LOGGER):
        for _ in range(5):
            view.device_status
    assert len(caplog.records) == 1


def test_다른_깨진_값이나_다른_key는_다시_경고한다(connect, view, caplog):
    with caplog.at_level(logging.WARNING, logger=REPO_LOGGER):
        put(connect, device_status="FOO")
        view.device_status
        put(connect, device_status="BAR")
        view.device_status
        put(connect, db_version="x")
        view.db_version
    assert len(caplog.records) == 3


def test_값이_고쳐지면_다시_정상으로_읽는다(connect, view):
    put(connect, device_status="FOO")
    assert view.device_status is None
    put(connect, device_status="ACTIVE")
    assert view.device_status is DeviceStatus.ACTIVE


def test_값이_없을_때와_깨졌을_때의_offline_locked는_다르다(connect, view):
    assert view.offline_locked is False          # 설정한 적 없음
    put(connect, offline_locked="yes")
    assert view.offline_locked is True           # 깨짐


def test_저장소는_깨진_값에_계속_엄격하다(connect):
    """관대한 처리는 View에서만 한다. 저장소의 get_int·get_bool은 그대로 ValueError."""
    put(connect, db_version="abc", offline_locked="yes")
    repo = DeviceSettingsRepository()
    with connect() as conn:
        with pytest.raises(ValueError):
            repo.get_int(conn, "db_version")
        with pytest.raises(ValueError):
            repo.get_bool(conn, "offline_locked")


def test_DB를_읽지_못하는_오류는_삼키지_않고_올린다(connect):
    """값을 지어낼 수 없다. 잠금 시간 초과 등으로 DB를 못 읽으면 호출 쪽이 처리한다."""

    @contextmanager
    def locked():
        raise sqlite3.OperationalError("database is locked")
        yield  # pragma: no cover

    view = DeviceSettingsView(locked)
    for name in ("offline_locked", "db_version", "applied_level", "device_status"):
        with pytest.raises(sqlite3.OperationalError):
            getattr(view, name)


# ---------------------------------------------------------------- 여러 값 한 번에 읽기 (get_many)

ALL_NAMES = ("offline_locked", "db_version", "applied_level", "device_status")


def test_get_many는_속성과_같은_값을_돌려준다(connect, view):
    put(connect, offline_locked=True, device_token="tok-1", db_version=57, applied_level=2, device_status="ACTIVE")
    assert view.get_many(*ALL_NAMES) == {n: getattr(view, n) for n in ALL_NAMES}
    assert view.get_many("db_version", "applied_level") == {"db_version": 57, "applied_level": 2}


def test_get_many는_값이_없으면_속성과_같은_기본값(view):
    assert view.get_many(*ALL_NAMES) == {n: getattr(view, n) for n in ALL_NAMES}
    assert view.get_many("offline_locked")["offline_locked"] is False


def test_get_many는_깨진_값에_속성과_같은_값을_돌려주고_경고한다(connect, view, caplog):
    put(connect, db_version="abc", offline_locked="maybe", device_status="FOO", device_token="")
    with caplog.at_level(logging.WARNING, logger=REPO_LOGGER):
        got = view.get_many(*ALL_NAMES)
    # 경고는 get_many 자신이 남겨야 한다(속성을 읽기 전에 센다)
    warned = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING and r.name == REPO_LOGGER]
    assert len(warned) == 3
    assert any("db_version" in m and "abc" in m for m in warned)
    assert any("offline_locked" in m and "maybe" in m for m in warned)
    assert any("device_status" in m and "FOO" in m for m in warned)
    assert got == {"offline_locked": True, "db_version": None,
                   "applied_level": None, "device_status": None}
    assert got == {n: getattr(view, n) for n in ALL_NAMES}
    assert len([r for r in caplog.records if r.levelno == logging.WARNING]) == 3   # 같은 값은 속성으로 다시 읽어도 늘지 않는다


def test_get_many는_소문자_device_status도_속성과_같게_깨진_값으로_본다(connect, view):
    """저장값 'active'는 속성이 None(+경고)이므로 get_many도 같아야 한다(대소문자를 몰래 고쳐 읽지 않는다)."""
    put(connect, device_status="active")
    assert view.get_many("device_status") == {"device_status": None}
    assert view.get_many("device_status") == {"device_status": view.device_status}


def test_get_many는_깨진_하나가_다른_값을_막지_않는다(connect, view):
    put(connect, db_version="abc", applied_level=2)
    assert view.get_many("db_version", "applied_level") == {"db_version": None, "applied_level": 2}


def test_get_many는_모르는_이름이면_KeyError(view):
    with pytest.raises(KeyError):
        view.get_many("db_version", "active_collection")


def test_get_many는_같은_연결_한_번으로_읽는다(connect):
    opened = []

    @contextmanager
    def counting():
        opened.append(1)
        with connect() as conn:
            yield conn

    DeviceSettingsView(counting).get_many(*ALL_NAMES)
    assert len(opened) == 1


def test_get_many는_두_값을_한_문장으로_읽어_사이에_다른_쓰기가_끼지_않는다(connect):
    """속성을 따로 읽으면 두 읽기 사이에 두 값을 함께 바꾸는 commit이 끼어 (옛 db_version, 새 applied_level)를 볼 수 있다."""
    put(connect, db_version=1, applied_level=1)
    statements: list[str] = []

    @contextmanager
    def tracing():
        with connect() as conn:
            conn.set_trace_callback(statements.append)
            yield conn

    DeviceSettingsView(tracing).get_many("db_version", "applied_level")
    assert len([q for q in statements if q.lstrip().upper().startswith("SELECT")]) == 1


def test_get_many는_SELECT_단계의_DB_오류도_삼키지_않는다():
    """연결은 열리지만 읽기에서 실패하는 경우(테이블 없음 등). 연결 열기 실패만 보면 이 경우를 놓친다."""

    @contextmanager
    def empty_db():
        conn = sqlite3.connect(":memory:")
        try:
            yield conn
        finally:
            conn.close()

    view = DeviceSettingsView(empty_db)
    with pytest.raises(sqlite3.OperationalError, match="no such table"):
        view.get_many("db_version", "applied_level")
    with pytest.raises(sqlite3.OperationalError, match="no such table"):   # 속성과 같은 동작
        view.db_version


def test_get_many는_DB를_읽지_못하면_오류를_올린다():
    @contextmanager
    def locked():
        raise sqlite3.OperationalError("database is locked")
        yield  # pragma: no cover

    with pytest.raises(sqlite3.OperationalError):
        DeviceSettingsView(locked).get_many("db_version")


# ---------------------------------------------------------------- 쓰기 (device_status만)

def test_device_status를_쓰면_바로_저장된다(connect, view):
    view.device_status = DeviceStatus.ACTIVE
    assert saved(connect)["device_status"] == "ACTIVE"      # 다른 연결에서 보인다 = commit됐다
    view.device_status = DeviceStatus.SUSPENDED
    assert view.device_status is DeviceStatus.SUSPENDED
    assert saved(connect)["device_status"] == "SUSPENDED"


def test_device_status에_문자열도_쓸_수_있다(connect, view):
    view.device_status = "PENDING"
    assert saved(connect)["device_status"] == "PENDING"


def test_잘못된_device_status는_저장하지_않고_오류(connect, view):
    with pytest.raises(ValueError):
        view.device_status = "FOO"
    assert "device_status" not in saved(connect)


def test_읽기_전용_속성에는_쓸_수_없다(view):
    for name in ("offline_locked", "db_version", "applied_level"):
        with pytest.raises(AttributeError):
            setattr(view, name, 1)


# ---------------------------------------------------------------- 한계: 속성마다 따로 commit

def test_속성_접근마다_연결을_따로_열고_따로_commit한다(connect):
    """여러 속성을 한 트랜잭션으로 묶을 수 없다는 한계를 고정한다(D-25 전환에 쓰면 안 되는 이유)."""
    opened = []

    @contextmanager
    def counting_connect():
        opened.append(1)
        with connect() as conn:
            yield conn

    view = DeviceSettingsView(counting_connect)
    view.device_status = DeviceStatus.ACTIVE
    view.db_version
    view.applied_level
    assert len(opened) == 3


def test_속성을_연달아_쓰다_중간에_실패하면_앞의_쓰기만_남는다(connect):
    """저장소 메서드를 한 conn으로 묶으면 둘 다 취소되지만, 속성 두 번은 각자 commit된다."""
    calls = []

    @contextmanager
    def second_connect_fails():
        calls.append(1)
        if len(calls) == 2:
            raise sqlite3.OperationalError("database is locked")
        with connect() as conn:
            yield conn

    view = DeviceSettingsView(second_connect_fails)
    view.device_status = DeviceStatus.ACTIVE
    with pytest.raises(sqlite3.OperationalError):
        view.device_status = DeviceStatus.SUSPENDED
    assert saved(connect)["device_status"] == "ACTIVE"      # 앞의 쓰기는 이미 commit됐다



# ---------------------------------------------------------------- 오래된 DB 경고 기간 (ISS-130)

def test_경고_기간을_읽고_쓴다(connect, view):
    assert view.stale_warning_days is None                 # 받은 적이 없으면 None(화면은 초기값 7일)
    view.stale_warning_days = 14
    assert view.stale_warning_days == 14
    assert saved(connect)["stale_warning_days"] == "14"


@pytest.mark.parametrize("bad", [0, 36501, -1, True, "7", 7.0, None])
def test_경고_기간은_1부터_36500까지의_정수만_쓴다(connect, view, bad):
    with pytest.raises(ValueError):
        view.stale_warning_days = bad
    assert "stale_warning_days" not in saved(connect)


@pytest.mark.parametrize("stored", ["abc", "0", "36501", "-3"])
def test_깨진_경고_기간은_None으로_읽고_한_번만_경고(connect, view, caplog, stored):
    put(connect, stale_warning_days=stored)
    caplog.set_level(logging.WARNING)
    assert view.stale_warning_days is None
    assert view.stale_warning_days is None
    assert sum("stale_warning_days" in r.getMessage() for r in caplog.records) == 1



def test_BLOB으로_저장된_경고_기간은_깨진_값으로_본다(connect, view):
    # 화면(DeviceStatusPresenter)은 문자열이 아니면 초기값을 쓴다. View도 같게 None으로 봐야 연결 모니터가 다시 쓴다
    with connect() as conn:
        conn.execute("INSERT OR REPLACE INTO device_settings (key, value) VALUES ('stale_warning_days', ?)", (b"14",))
    assert view.stale_warning_days is None
