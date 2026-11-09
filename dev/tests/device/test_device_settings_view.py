"""DeviceSettingsView 테스트. 속성 접근이 ConnectionMonitor·AdaptiveRuntimeController(PR #7)의 사용 방식과 맞는지,
그리고 속성마다 따로 commit된다는 한계가 의도대로인지 확인한다. 실제 파일 DB를 쓴다."""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager

import pytest

from ondevice_rag.device.storage.device_settings_repository import (
    DeviceSettingsRepository,
    DeviceSettingsView,
)
from ondevice_rag.ragcore.domain.enums import DeviceStatus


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
    assert view.device_token is None
    assert view.db_version is None
    assert view.applied_level is None
    assert view.device_status is None


def test_저장된_값을_타입에_맞게_읽는다(connect, view):
    put(connect, offline_locked=True, device_token="tok-1", db_version=57, applied_level=2, device_status="ACTIVE")
    assert view.offline_locked is True
    assert view.device_token == "tok-1"
    assert view.db_version == 57 and isinstance(view.db_version, int)
    assert view.applied_level == 2
    assert view.device_status is DeviceStatus.ACTIVE


def test_빈_토큰은_None으로_읽는다(connect, view):
    put(connect, device_token="")
    assert view.device_token is None


def test_다른_연결에서_바뀐_값을_다음_읽기에서_본다(connect, view):
    put(connect, db_version=1)
    assert view.db_version == 1
    put(connect, db_version=2)
    assert view.db_version == 2


@pytest.mark.parametrize("key, attr", [("db_version", "db_version"), ("applied_level", "applied_level")])
def test_정수가_아닌_값은_조용히_넘기지_않고_오류(connect, view, key, attr):
    put(connect, **{key: "abc"})
    with pytest.raises(ValueError):
        getattr(view, attr)


def test_모르는_device_status는_오류(connect, view):
    put(connect, device_status="FOO")
    with pytest.raises(ValueError):
        view.device_status


def test_bool이_아닌_offline_locked는_오류(connect, view):
    put(connect, offline_locked="yes")
    with pytest.raises(ValueError):
        view.offline_locked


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
    for name in ("offline_locked", "device_token", "db_version", "applied_level"):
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
