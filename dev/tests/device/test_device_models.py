"""단말기 데이터 객체·예외(D-41) 정의 시험. 체크리스트 D-41이 적은 이름·필드·상속 관계가 그대로 있는지 본다."""
from __future__ import annotations

import dataclasses
from datetime import datetime, timezone

import pytest

from ondevice_rag.device.models import (
    DeviceNotActive,
    DeviceRejected,
    DeviceStatusView,
    EmptyLocalIndex,
    LinkStatus,
    ServerApiError,
    ServerTimeout,
    ServerUnreachable,
)
from ondevice_rag.device.sync.device_sync_agent import SyncProgress, SyncStage, SyncSummary
from ondevice_rag.device.sync.local_index_switcher import SwitchResult
from ondevice_rag.ragcore.domain.enums import DeviceStatus, ErrorCode, OperatingMode, ResourceLevel


def field_names(cls) -> list[str]:
    return [f.name for f in dataclasses.fields(cls)]


# ---------------------------------------------------------------- DeviceStatus


def test_DeviceStatus는_세_값이고_문자열과_같다():
    assert [s.value for s in DeviceStatus] == ["PENDING", "ACTIVE", "SUSPENDED"]
    assert DeviceStatus.ACTIVE == "ACTIVE" and DeviceStatus("SUSPENDED") is DeviceStatus.SUSPENDED


# ---------------------------------------------------------------- 예외


def test_통신_예외의_상속_관계():
    assert issubclass(DeviceRejected, ServerApiError)   # ServerApiError를 잡는 곳에서 함께 잡힌다
    # 연결 실패·시간 초과는 서버 응답 오류가 아니고 서로의 하위도 아니다(except 순서가 의미를 바꾸지 않게)
    for cls in (ServerUnreachable, ServerTimeout):
        assert issubclass(cls, Exception) and not issubclass(cls, ServerApiError)
    assert not issubclass(ServerUnreachable, ServerTimeout) and not issubclass(ServerTimeout, ServerUnreachable)


def test_상태_예외는_통신_예외가_아니다():
    for cls in (DeviceNotActive, EmptyLocalIndex):
        assert issubclass(cls, Exception)
        assert not issubclass(cls, (ServerApiError, ServerUnreachable, ServerTimeout))


def test_DeviceRejected는_403_DEVICE_SUSPENDED():
    error = DeviceRejected("중지됨")
    assert (error.status, error.code, error.message) == (403, ErrorCode.DEVICE_SUSPENDED, "중지됨")
    assert DeviceRejected().message == ""


def test_ServerApiError_속성():
    error = ServerApiError(503, None, "busy")
    assert (error.status, error.code, error.message) == (503, None, "busy")


@pytest.mark.parametrize("status", [DeviceStatus.PENDING, DeviceStatus.SUSPENDED])
def test_DeviceNotActive는_상태를_들고_있다(status):
    error = DeviceNotActive(status)
    assert error.status is status and str(status) in str(error)


def test_통신_예외는_재시도_판단_필드의_기본값을_가진다():
    assert (ServerUnreachable.never_sent, ServerUnreachable.timed_out, ServerUnreachable.tls_failure) == (False,) * 3
    assert (ServerTimeout.never_sent, ServerTimeout.timed_out, ServerTimeout.tls_failure) == (False, True, False)


# ---------------------------------------------------------------- LinkStatus


def test_LinkStatus_필드_순서와_기본값():
    # 기존 위치 인자 생성과 비교가 그대로 동작하도록 token_rejected는 마지막이다
    assert field_names(LinkStatus) == [
        "reachable", "device_status", "server_db_version", "sync_required", "wipe_required", "wipe_seq",
        "results_ready", "token_rejected",
    ]
    link = LinkStatus(True, DeviceStatus.ACTIVE)
    assert (link.server_db_version, link.sync_required, link.wipe_required, link.wipe_seq, link.results_ready,
            link.token_rejected) == (None, False, False, 0, False, False)


def test_LinkStatus는_불변이고_값으로_비교한다():
    link = LinkStatus(True, DeviceStatus.ACTIVE, 7)
    with pytest.raises(dataclasses.FrozenInstanceError):
        link.reachable = False   # type: ignore[misc]
    assert link == LinkStatus(True, DeviceStatus.ACTIVE, 7)
    assert link != dataclasses.replace(link, token_rejected=True)
    assert LinkStatus(True, DeviceStatus.ACTIVE, 7, True) == LinkStatus(
        reachable=True, device_status=DeviceStatus.ACTIVE, server_db_version=7, sync_required=True)


# ---------------------------------------------------------------- DeviceStatusView


def test_DeviceStatusView_필드와_기본값():
    assert field_names(DeviceStatusView) == [
        "operating_mode", "resource_level", "access_level", "db_version", "synced_at", "db_stale",
        "stale_warning_days", "offline_locked", "device_status", "reachable", "settings_ok", "token_rejected",
    ]
    view = DeviceStatusView(
        operating_mode=OperatingMode.INTERNAL, resource_level=ResourceLevel.NORMAL, access_level=2, db_version=5,
        synced_at=datetime(2026, 11, 16, tzinfo=timezone.utc), db_stale=False, stale_warning_days=14,
        offline_locked=False, device_status=DeviceStatus.ACTIVE, reachable=True,
    )
    assert view.settings_ok is True and view.token_rejected is False
    with pytest.raises(dataclasses.FrozenInstanceError):
        view.db_stale = True   # type: ignore[misc]


# ---------------------------------------------------------------- 동기화·전환 결과


def test_SyncSummary_필드():
    assert field_names(SyncSummary) == [
        "full_resync", "added", "removed", "doc_count", "db_version", "applied_level", "previous_applied_level",
        "rules_version", "purge_failed", "integrity_damaged_after", "reported",
    ]
    assert SyncSummary.__dataclass_params__.frozen


def test_SyncProgress_기본값은_대기_상태():
    progress = SyncProgress()
    assert progress.stage is SyncStage.IDLE and progress.full_resync is False
    assert (progress.docs_done, progress.docs_total, progress.received_chunks, progress.total_chunks) == (0,) * 4
    assert progress.last_summary is None and progress.last_error is None
    assert SyncProgress.__dataclass_params__.frozen


def test_SwitchResult_필드():
    assert field_names(SwitchResult) == [
        "added_doc_ids", "removed_doc_ids", "rows_demoted", "doc_count", "full_resync", "collection",
        "previous_collection", "previous_applied_level", "applied_level", "db_version",
    ]
    assert SwitchResult.__dataclass_params__.frozen
