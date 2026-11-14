"""DeviceStatusPresenter 시험 (체크리스트 D-33·D-34). device_settings는 실제 schema.sql SQLite를 쓴다."""
from __future__ import annotations

import logging
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from ondevice_rag.device.models import LinkStatus
from ondevice_rag.device.storage.device_settings_repository import DeviceSettingsRepository
from ondevice_rag.device.ui.device_status_presenter import DeviceStatusPresenter
from ondevice_rag.ragcore.domain.enums import DeviceStatus, OperatingMode, ResourceLevel
from ondevice_rag.ragcore.domain.objects import ResourceSnapshot

KST = timezone(timedelta(hours=9))
SYNCED = datetime(2026, 11, 5, 14, 0, tzinfo=KST)            # 05:00Z
NOW = SYNCED + timedelta(days=1)


class FakeRuntime:
    def __init__(self, mode=OperatingMode.INTERNAL, error=None):
        self.mode, self.error = mode, error

    def decide_operating_mode(self):
        if self.error:
            raise self.error
        return self.mode


class FakeResources:
    def __init__(self, level=ResourceLevel.GOOD, error=None):
        self.level, self.error = level, error

    def latest(self):
        if self.error:
            raise self.error
        return ResourceSnapshot(cpu_percent=10.0, ram_percent=20.0, cpu_temp_c=None, level=self.level,
                                measured_at=NOW)


class FakeLink:
    def __init__(self, reachable=True, status=DeviceStatus.ACTIVE, token_rejected=False):
        self.status = LinkStatus(reachable=reachable, device_status=status, token_rejected=token_rejected)

    def current(self):
        return self.status


def save(connect, **values):
    with connect() as conn:
        DeviceSettingsRepository().set_many(conn, values)


def make(connect, *, runtime=None, resources=None, link=None, now=NOW):
    return DeviceStatusPresenter(runtime=runtime or FakeRuntime(), resources=resources or FakeResources(),
                                 link=link or FakeLink(), connect=connect, now=lambda: now)


def synced(connect, at=SYNCED, **extra):
    save(connect, db_version=57, applied_level=2, synced_at=at.isoformat(), **extra)


# ---------------------------------------------------------------- snapshot (D-33)

def test_상태_묶음을_모두_채운다(connect):
    synced(connect, stale_warning_days=7)
    view = make(connect).snapshot()
    assert view.operating_mode is OperatingMode.INTERNAL and view.resource_level is ResourceLevel.GOOD
    assert view.access_level == 2 and view.db_version == 57
    assert view.synced_at == SYNCED and view.synced_at.utcoffset() == timedelta(0)   # UTC로 돌려준다
    assert view.db_stale is False and view.stale_warning_days == 7
    assert view.offline_locked is False and view.device_status is DeviceStatus.ACTIVE and view.reachable


def test_토큰_거절_상태를_그대로_전한다(connect):
    """토큰이 거절돼도 device_status는 ACTIVE로 남으므로, 화면이 알 수 있게 따로 전한다."""
    assert make(connect).snapshot().token_rejected is False
    view = make(connect, link=FakeLink(True, DeviceStatus.ACTIVE, token_rejected=True)).snapshot()
    assert view.token_rejected is True and view.device_status is DeviceStatus.ACTIVE


@pytest.mark.parametrize("mode, locked", [(OperatingMode.OFFLINE_LOCKED, True), (OperatingMode.OFFLINE, False)])
def test_오프라인_모드_고정은_운용_모드로_정한다(connect, mode, locked):
    assert make(connect, runtime=FakeRuntime(mode)).snapshot().offline_locked is locked


def test_동기화_전이면_값이_없고_경고도_없다(connect):
    view = make(connect, link=FakeLink(False, DeviceStatus.PENDING)).snapshot()
    assert (view.db_version, view.access_level, view.synced_at) == (None, None, None)
    assert view.db_stale is False and view.stale_warning_days == 7
    assert view.device_status is DeviceStatus.PENDING and view.reachable is False


def test_설정은_SELECT_한_번으로_읽는다(connect):
    calls = []

    class Spy(DeviceSettingsRepository):
        def get_many(self, conn, keys):
            calls.append(list(keys))
            return super().get_many(conn, keys)

    synced(connect)
    p = DeviceStatusPresenter(runtime=FakeRuntime(), resources=FakeResources(), link=FakeLink(),
                              connect=connect, repo=Spy(), now=lambda: NOW)
    p.snapshot()
    assert len(calls) == 1 and set(calls[0]) >= {"db_version", "applied_level", "synced_at", "stale_warning_days"}


# ---------------------------------------------------------------- is_db_stale (D-34)

@pytest.mark.parametrize("elapsed, expected", [
    (timedelta(days=7), False),                              # 딱 경고 기간이면 아직 아니다
    (timedelta(days=7, microseconds=1), True),
    (timedelta(hours=-2), False),                            # 재부팅 뒤 조금 늦은 시계
    (timedelta(days=-1), False),                             # 허용치(1일)까지는 늦은 시계로 본다
    (timedelta(days=-3), True),                              # 그보다 이르면 경과 시간을 모른다 → 경고
])
def test_경고_기간이_지나면_오래된_DB(connect, elapsed, expected):
    synced(connect)
    assert make(connect).is_db_stale(SYNCED + elapsed) is expected


def test_서버가_정한_경고_기간을_쓴다(connect):
    synced(connect, stale_warning_days=3)
    p = make(connect)
    assert p.is_db_stale(SYNCED + timedelta(days=3, seconds=1)) is True
    assert p.is_db_stale(SYNCED + timedelta(days=2)) is False


@pytest.mark.parametrize("bad", ["abc", "0", "-1", "7.5", "99999999999"])
def test_깨진_경고_기간은_7일로_본다(connect, bad, caplog):
    synced(connect, stale_warning_days=bad)
    with caplog.at_level(logging.WARNING):
        view = make(connect, now=SYNCED + timedelta(days=7, seconds=1)).snapshot()
    assert view.stale_warning_days == 7 and view.db_stale is True and "stale_warning_days" in caplog.text


@pytest.mark.parametrize("bad", ["어제", "2026-11-05T05:00:00", "0001-01-01T00:00:00+05:00"])
def test_동기화_시각을_읽을_수_없으면_경고한다(connect, bad):
    save(connect, db_version=57, synced_at=bad)
    view = make(connect).snapshot()
    assert view.synced_at is None and view.db_stale is True


def test_동기화했는데_시각이_없으면_경고한다(connect):
    save(connect, db_version=57)
    assert make(connect).is_db_stale(NOW) is True


def test_DB_버전이_깨져도_시각으로_판단한다(connect):
    save(connect, db_version="abc", synced_at=SYNCED.isoformat())
    p = make(connect)
    assert p.snapshot().db_version is None
    assert p.is_db_stale(SYNCED + timedelta(days=8)) is True


@pytest.mark.parametrize("now, error", [(datetime(2026, 11, 12), ValueError), ("2026-11-12", TypeError)])
def test_now는_시간대가_있는_datetime이어야_한다(connect, now, error):
    with pytest.raises(error):
        make(connect).is_db_stale(now)
    with pytest.raises(error):
        make(connect, now=now).snapshot()


# ---------------------------------------------------------------- 실패 처리

def warnings_of(caplog):
    return [r for r in caplog.records if r.levelno == logging.WARNING]


def broken_presenter(*errors):
    """connect가 errors를 차례로 올린다(마지막 것을 반복)."""
    queue = list(errors)

    def broken():
        raise queue.pop(0) if len(queue) > 1 else queue[0]

    return DeviceStatusPresenter(runtime=FakeRuntime(), resources=FakeResources(), link=FakeLink(),
                                 connect=broken, now=lambda: NOW)


@pytest.mark.parametrize("error", [sqlite3.OperationalError("database is locked"), PermissionError("db 폴더")])
def test_DB를_읽지_못해도_예외_없이_모름으로_둔다(caplog, error):
    p = broken_presenter(error)
    with caplog.at_level(logging.WARNING):
        view, _ = p.snapshot(), p.snapshot()
    assert view.settings_ok is False and view.db_version is None and view.db_stale is False
    assert view.operating_mode is OperatingMode.INTERNAL
    assert len(warnings_of(caplog)) == 1                     # 같은 원인은 한 번만
    assert warnings_of(caplog)[0].exc_info is not None       # 첫 로그에는 traceback
    assert p.is_db_stale(NOW) is False


def test_원인이_다르면_다시_경고한다(caplog):
    p = broken_presenter(sqlite3.OperationalError("database is locked"),
                         sqlite3.OperationalError("no such table: device_settings"))
    with caplog.at_level(logging.WARNING):
        p.snapshot(); p.snapshot(); p.snapshot()
    assert len(warnings_of(caplog)) == 2


def test_읽을_수_있게_되면_회복을_알린다(connect, caplog):
    runtime, resources = FakeRuntime(error=sqlite3.OperationalError("locked")), FakeResources(error=RuntimeError("전"))
    p = make(connect, runtime=runtime, resources=resources)
    with caplog.at_level(logging.INFO):
        p.snapshot()
        runtime.error = resources.error = None
        view = p.snapshot()
        p.snapshot()
    assert view.operating_mode is OperatingMode.INTERNAL and view.resource_level is ResourceLevel.GOOD
    infos = [r.getMessage() for r in caplog.records if r.levelno == logging.INFO]
    assert sorted(infos) == sorted(["상태 표시용 operating_mode를 다시 읽었습니다", "상태 표시용 resource를 다시 읽었습니다"])


def test_DB를_다시_읽으면_회복을_알린다(connect, caplog):
    calls = []

    def flaky():
        calls.append(1)
        if len(calls) == 1:
            raise sqlite3.OperationalError("database is locked")
        return connect()

    p = DeviceStatusPresenter(runtime=FakeRuntime(), resources=FakeResources(), link=FakeLink(),
                              connect=flaky, now=lambda: NOW)
    with caplog.at_level(logging.INFO):
        assert p.snapshot().settings_ok is False
        assert p.snapshot().settings_ok is True
    assert "device_settings를 다시 읽었습니다" in caplog.text


def test_운용_모드와_자원을_모르면_None(connect):
    p = make(connect, runtime=FakeRuntime(error=sqlite3.OperationalError("locked")),
             resources=FakeResources(error=RuntimeError("start() 전")))
    view = p.snapshot()
    assert view.operating_mode is None and view.offline_locked is None and view.resource_level is None


def test_깨진_값은_고쳐지면_다시_경고한다(connect, caplog):
    p = make(connect)
    save(connect, applied_level="x")
    with caplog.at_level(logging.WARNING):
        p.snapshot(); p.snapshot()
        assert caplog.text.count("applied_level") == 1
        save(connect, applied_level=2)
        assert p.snapshot().access_level == 2
        save(connect, applied_level="x")
        p.snapshot()
    assert caplog.text.count("'applied_level']='x'") == 2


# ---------------------------------------------------------------- 검토 뒤 보강

def test_동기화_시각만_깨져_있어도_동기화한_것으로_본다(connect):
    save(connect, synced_at="어제")                          # db_version 없음
    assert make(connect).is_db_stale(NOW) is True


def test_DB_버전이_깨지고_시각이_없으면_경고한다(connect):
    save(connect, db_version="abc")
    assert make(connect).is_db_stale(NOW) is True


def test_경고_기간만_저장돼_있으면_동기화_전이다(connect):
    save(connect, stale_warning_days=3)                      # heartbeat가 첫 동기화 전에 저장한 경우
    view = make(connect).snapshot()
    assert view.db_stale is False and view.stale_warning_days == 3


@pytest.mark.parametrize("days, used", [("36500", 36500), ("36501", 7)])
def test_경고_기간_상한(connect, days, used):
    synced(connect, stale_warning_days=days)
    assert make(connect).snapshot().stale_warning_days == used


def test_연결됐지만_승인_대기(connect):
    view = make(connect, link=FakeLink(True, DeviceStatus.PENDING), runtime=FakeRuntime(OperatingMode.OFFLINE)).snapshot()
    assert view.reachable is True and view.device_status is DeviceStatus.PENDING


def test_동기화_시각이_없어_경고하면_이유를_한_번_남긴다(connect, caplog):
    save(connect, db_version=57, applied_level=2)
    p = make(connect)
    with caplog.at_level(logging.WARNING):
        assert [p.snapshot().db_stale for _ in range(3)] == [True, True, True]
    assert len(warnings_of(caplog)) == 1 and "synced_at" in caplog.text


def test_시계가_크게_이르면_한_번_경고한다(connect, caplog):
    synced(connect, at=datetime(9999, 12, 31, tzinfo=timezone.utc))
    p = make(connect)
    with caplog.at_level(logging.WARNING):
        assert p.snapshot().db_stale is True and p.snapshot().db_stale is True
    assert len(warnings_of(caplog)) == 1 and "이릅니다" in caplog.text


def test_다른_깨진_값이면_다시_경고하고_값을_지우면_회복한다(connect, caplog):
    p = make(connect)
    with caplog.at_level(logging.INFO):
        save(connect, applied_level="x"); p.snapshot()
        save(connect, applied_level="y"); p.snapshot()
        with connect() as conn:
            conn.execute("DELETE FROM device_settings WHERE key = 'applied_level'")
        p.snapshot()
        save(connect, applied_level="y"); p.snapshot()
    assert len(warnings_of(caplog)) == 3
    assert "applied_level를 다시 읽었습니다" in caplog.text


def test_문자열이_아닌_저장값도_깨진_값으로_본다(connect):
    with connect() as conn:
        conn.execute("INSERT INTO device_settings (key, value) VALUES ('synced_at', ?)", (b"2026",))
        conn.execute("INSERT INTO device_settings (key, value) VALUES ('stale_warning_days', ?)", (b"3",))
    view = make(connect).snapshot()
    assert view.synced_at is None and view.db_stale is True and view.stale_warning_days == 7


def test_예상하지_못한_예외도_traceback과_함께_한_번_남긴다(connect, caplog):
    p = make(connect, runtime=FakeRuntime(error=AttributeError("조립 실수")))
    with caplog.at_level(logging.WARNING):
        p.snapshot(); p.snapshot()
    [record] = warnings_of(caplog)
    assert record.exc_info is not None and "AttributeError" in record.getMessage()


def test_DeviceStatusView는_models에_있다():
    from ondevice_rag.device import models
    from ondevice_rag.device.ui import device_status_presenter
    assert device_status_presenter.DeviceStatusView is models.DeviceStatusView


# ---------------------------------------------------------------- 재확인 뒤 보강

def test_시계_허용치_경계(connect):
    synced(connect)
    p = make(connect)
    assert p.is_db_stale(SYNCED - timedelta(days=1)) is False
    assert p.is_db_stale(SYNCED - timedelta(days=1, microseconds=1)) is True


class MovingClock:
    def __init__(self, start):
        self.t = start

    def __call__(self):
        self.t += timedelta(seconds=5)
        return self.t


def test_시간이_흘러도_같은_원인은_한_번만_경고한다(connect, caplog):
    synced(connect, at=datetime(9999, 1, 1, tzinfo=timezone.utc))
    p = DeviceStatusPresenter(runtime=FakeRuntime(), resources=FakeResources(), link=FakeLink(),
                              connect=connect, now=MovingClock(NOW))
    with caplog.at_level(logging.WARNING):
        p.snapshot(); p.snapshot()
        save(connect, synced_at=SYNCED.isoformat())
        with connect() as conn:
            conn.execute("DELETE FROM device_settings WHERE key = 'synced_at'")
        p.snapshot(); p.snapshot()
    assert len(warnings_of(caplog)) == 2                     # 시계 한 번, 시각 없음 한 번


def test_시계가_맞으면_회복을_알린다(connect, caplog):
    synced(connect, at=datetime(9999, 1, 1, tzinfo=timezone.utc))
    p = make(connect)
    with caplog.at_level(logging.INFO):
        p.snapshot()
        synced(connect)
        assert p.snapshot().db_stale is False
    assert "clock를 다시 읽었습니다" in caplog.text


def test_깨진_동기화_시각은_경고가_하나다(connect, caplog):
    save(connect, db_version=57, synced_at="어제")
    with caplog.at_level(logging.WARNING):
        make(connect).snapshot()
    assert len(warnings_of(caplog)) == 1


@pytest.mark.parametrize("first, again", [
    ({"synced_at": "x"}, {"synced_at": "x"}),
    ({"db_version": 57}, {"db_version": 58}),
    ({"db_version": 57, "synced_at": "9999-01-01T00:00:00+00:00"}, {"db_version": 58, "synced_at": "9999-01-01T00:00:00+00:00"}),
])
def test_전체_삭제_뒤_같은_문제가_다시_생기면_다시_경고한다(connect, caplog, first, again):
    p = make(connect)
    with caplog.at_level(logging.WARNING):
        save(connect, **first); p.snapshot()
        with connect() as conn:
            conn.execute("DELETE FROM device_settings")
        p.snapshot()
        save(connect, **again)
        assert p.snapshot().db_stale is True
    assert len(warnings_of(caplog)) == 2
