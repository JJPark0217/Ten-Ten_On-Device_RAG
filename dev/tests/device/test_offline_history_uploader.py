"""OfflineHistoryUploader(P-01) 테스트. 파일 DB(conftest의 connect)와 가짜 API로 확인한다."""
from __future__ import annotations

import logging

import pytest

from ondevice_rag.device.models import DeviceRejected, ServerTimeout, ServerUnreachable
from ondevice_rag.device.storage import offline_history_repository
from ondevice_rag.device.storage.offline_history_repository import OfflineHistoryRepository
from ondevice_rag.device.sync.offline_history_uploader import OfflineHistoryUploader
from ondevice_rag.ragcore.domain.api_schemas import OfflineRecordsResponse

from .post_verification_helpers import history, put_broken_history, put_history, upload_statuses


class FakeUploadApi:
    """받은 묶음을 남긴다. 기본은 모두 accepted. respond(ids)로 답을 바꾸고, errors[n]이 있으면 n번째(0부터) 호출이 예외."""

    def __init__(self, connect=None) -> None:
        self.batches: list[list[str]] = []
        self.respond = lambda ids: OfflineRecordsResponse(accepted=ids, duplicates=[])
        self.errors: dict[int, BaseException] = {}
        self.connect = connect
        self.locked_during_call: list[bool] = []

    def upload_offline_records(self, records):
        ids = [r.record_id for r in records]
        index = len(self.batches)
        self.batches.append(ids)
        if self.connect is not None:   # 요청 중에 다른 연결이 바로 쓸 수 있는지(업로더가 쓰기 잠금을 쥐지 않았는지)
            with self.connect() as conn:
                conn.execute("PRAGMA busy_timeout = 0")
                conn.execute("CREATE TABLE IF NOT EXISTS probe (x)")
                conn.execute("INSERT INTO probe VALUES (1)")
            self.locked_during_call.append(False)
        if index in self.errors:
            raise self.errors[index]
        return self.respond(ids)


@pytest.fixture
def api() -> FakeUploadApi:
    return FakeUploadApi()


def fill(connect, n: int, start: int = 0) -> list[str]:
    ids = [f"r{i:03d}" for i in range(start, start + n)]
    with connect() as conn:
        put_history(conn, *(history(rid, minutes=i) for i, rid in enumerate(ids, start=start)))
    return ids


def statuses(connect) -> dict[str, str]:
    with connect() as conn:
        return upload_statuses(conn)


def test_올릴_것이_없으면_요청하지_않고_0(connect, api):
    uploader = OfflineHistoryUploader(connect, api)
    assert uploader.upload_pending() == 0 and api.batches == [] and uploader.pending_count() == 0


def test_50건이_넘으면_묶음을_되풀이해_오래된_순으로_올린다(connect, api):
    ids = fill(connect, 120)
    uploader = OfflineHistoryUploader(connect, api)
    assert uploader.pending_count() == 120
    assert uploader.upload_pending() == 120
    assert [len(b) for b in api.batches] == [50, 50, 20]
    assert sum(api.batches, []) == ids
    assert set(statuses(connect).values()) == {"UPLOADED"} and uploader.pending_count() == 0


def test_정확히_50건이면_빈_묶음을_확인하는_조회만_하고_요청은_한_번(connect, api):
    fill(connect, 50)
    assert OfflineHistoryUploader(connect, api).upload_pending() == 50
    assert len(api.batches) == 1


def test_깨진_행이_남아도_끝난다_ISS_120(connect, api, monkeypatch):
    """깨진 행은 list_pending이 건너뛰어 PENDING으로 남는다. count_pending으로 되풀이하면 끝나지 않는다.

    list_pending의 경고 로그를 끈다: pytest가 로그 기록(예외 → list_pending 프레임 → 읽던 커서)을 붙잡아 두면 닫은 연결의
    읽기 잠금이 남아 다음 mark_uploaded가 'database is locked'가 된다(시험 환경에서만 생기는 일)."""
    monkeypatch.setattr(offline_history_repository.logger, "disabled", True)
    fill(connect, 60)
    with connect() as conn:
        for i in range(55):
            put_broken_history(conn, f"broken{i:02d}", minutes=-100 + i)   # 가장 오래된 쪽에 깨진 행 55건
    uploader = OfflineHistoryUploader(connect, api, batch_size=50, max_batches=1000)
    assert uploader.upload_pending() == 60
    assert [len(b) for b in api.batches] == [50, 10]
    assert uploader.pending_count() == 55
    assert uploader.upload_pending() == 0 and len(api.batches) == 2   # 다시 불러도 요청하지 않는다


def test_서버가_아무것도_받지_않으면_한_묶음에서_멈춘다(connect, api):
    fill(connect, 120)
    api.respond = lambda ids: OfflineRecordsResponse(accepted=[], duplicates=[])
    assert OfflineHistoryUploader(connect, api, max_batches=1000).upload_pending() == 0
    assert len(api.batches) == 1


def test_duplicates도_UPLOADED로_바꾼다(connect, api):
    ids = fill(connect, 4)
    api.respond = lambda sent: OfflineRecordsResponse(accepted=sent[:2], duplicates=sent[2:])
    assert OfflineHistoryUploader(connect, api).upload_pending() == 4
    assert statuses(connect) == {rid: "UPLOADED" for rid in ids}


def test_답하지_않은_건은_PENDING으로_남는다(connect, api):
    ids = fill(connect, 3)
    api.respond = lambda sent: OfflineRecordsResponse(accepted=[sent[0]], duplicates=[])
    assert OfflineHistoryUploader(connect, api).upload_pending() == 1
    assert statuses(connect) == {ids[0]: "UPLOADED", ids[1]: "PENDING", ids[2]: "PENDING"}


def test_보내지_않은_id는_무시하고_로그를_남긴다(connect, api, caplog):
    sent_ids = fill(connect, 2)
    with connect() as conn:
        put_history(conn, history("later", minutes=500))   # PENDING이지만 이번 묶음(batch_size=2)에 없는 행
        put_history(conn, history("ghost_done", minutes=600))
    api.respond = lambda sent: OfflineRecordsResponse(accepted=sent + ["later"], duplicates=["모르는것"])
    with caplog.at_level(logging.WARNING):
        changed = OfflineHistoryUploader(connect, api, batch_size=2, max_batches=1).upload_pending()
    assert changed == 2
    st = statuses(connect)
    assert [st[r] for r in sent_ids] == ["UPLOADED", "UPLOADED"] and st["later"] == "PENDING"
    assert "later" in caplog.text and "모르는것" in caplog.text


@pytest.mark.parametrize("error", [ServerUnreachable("끊김"), ServerTimeout("느림"), DeviceRejected("중지")])
def test_예외는_그대로_올리고_앞_묶음은_커밋되어_있다(connect, api, error):
    ids = fill(connect, 70)
    api.errors[1] = error
    uploader = OfflineHistoryUploader(connect, api)
    with pytest.raises(type(error)):
        uploader.upload_pending()
    st = statuses(connect)
    assert all(st[r] == "UPLOADED" for r in ids[:50]) and all(st[r] == "PENDING" for r in ids[50:])
    assert uploader.pending_count() == 20


def test_max_batches까지만_올린다(connect, api):
    fill(connect, 30)
    uploader = OfflineHistoryUploader(connect, api, batch_size=10, max_batches=2)
    assert uploader.upload_pending() == 20 and uploader.pending_count() == 10


def test_요청_중에는_DB_잠금을_쥐지_않는다(connect):
    fill(connect, 3)
    api = FakeUploadApi(connect)
    assert OfflineHistoryUploader(connect, api).upload_pending() == 3
    assert api.locked_during_call == [False]


def test_저장소를_넘길_수_있다(connect, api):
    fill(connect, 2)
    repo = OfflineHistoryRepository()
    assert OfflineHistoryUploader(connect, api, repo).upload_pending() == 2


@pytest.mark.parametrize("kwargs", [{"batch_size": 0}, {"batch_size": 51}, {"batch_size": True},
                                    {"max_batches": 0}, {"max_batches": 1.5}])
def test_인자가_잘못되면_ValueError(connect, api, kwargs):
    with pytest.raises(ValueError):
        OfflineHistoryUploader(connect, api, **kwargs)


def test_요청_중_다른_곳이_UPLOADED로_바꾼_행은_합계에_세지_않는다(connect):
    """돌려주는 값은 이번 호출이 실제로 바꾼 행 수다(서버가 답한 수가 아니다)."""
    fill(connect, 2)
    repo = OfflineHistoryRepository()

    class Api(FakeUploadApi):
        def upload_offline_records(self, records):
            with connect() as conn:
                repo.mark_uploaded(conn, [records[0].record_id])   # 끼어든 쓰기
            return super().upload_offline_records(records)

    assert OfflineHistoryUploader(connect, Api(), batch_size=2).upload_pending() == 1
    assert set(statuses(connect).values()) == {"UPLOADED"}
