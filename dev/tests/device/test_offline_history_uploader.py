"""OfflineHistoryUploader(P-01) 테스트. 파일 DB(conftest의 connect)와 가짜 API로 확인한다."""
from __future__ import annotations

import logging

import pytest

from ondevice_rag.device.models import DeviceRejected, ServerApiError, ServerTimeout, ServerUnreachable
from ondevice_rag.device.storage import offline_history_repository
from ondevice_rag.device.storage.offline_history_repository import OfflineHistoryRepository
from ondevice_rag.device.sync import offline_history_uploader
from ondevice_rag.device.sync.offline_history_uploader import OfflineHistoryUploader
from ondevice_rag.ragcore.domain.api_schemas import OfflineRecordsResponse
from ondevice_rag.ragcore.domain.enums import ErrorCode

from .post_verification_helpers import history, put_broken_history, put_history, upload_statuses


class FakeUploadApi:
    """받은 묶음을 남긴다. 기본은 모두 accepted. respond(ids)로 답을 바꾸고, errors[n]이 있으면 n번째(0부터) 호출이 예외."""

    def __init__(self, connect=None) -> None:
        self.batches: list[list[str]] = []
        self.respond = lambda ids: OfflineRecordsResponse(accepted=ids, duplicates=[])
        self.errors: dict[int, BaseException] = {}
        self.poison: set[str] = set()          # 이 record_id가 든 묶음은 통째로 422 INVALID_INPUT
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
        if self.poison.intersection(ids):
            raise ServerApiError(422, ErrorCode.INVALID_INPUT, "규칙에 어긋나는 이력이 있습니다")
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


# ---------------------------------------------------------------- 서버가 묶음을 422로 거절할 때 (결함 3)

def test_앞쪽_한_건이_거절돼도_같은_호출에서_나머지가_모두_올라간다(connect, api):
    ids = fill(connect, 10)
    api.poison = {ids[0]}
    uploader = OfflineHistoryUploader(connect, api)
    assert uploader.upload_pending() == 9
    st = statuses(connect)
    assert st[ids[0]] == "PENDING" and all(st[i] == "UPLOADED" for i in ids[1:])
    assert uploader.pending_count() == 1                   # 화면 표시용으로는 거절된 건도 센다


def test_거절된_건은_다음_호출에서_다시_보내지_않는다(connect, api):
    ids = fill(connect, 5)
    api.poison = {ids[2]}
    uploader = OfflineHistoryUploader(connect, api)
    assert uploader.upload_pending() == 4
    sent_before = len(api.batches)
    assert uploader.upload_pending() == 0
    assert len(api.batches) == sent_before                 # 요청 자체가 없다(걸러서 비면 끝)
    more = fill(connect, 2, start=100)
    assert uploader.upload_pending() == 2
    assert api.batches[sent_before] == more and ids[2] not in sum(api.batches[sent_before:], [])


def test_거절된_건이_배치_크기보다_많아도_뒤의_이력이_올라간다(connect, api):
    ids = fill(connect, 60)
    api.poison = set(ids[:55])                             # 가장 오래된 55건이 모두 거절
    uploader = OfflineHistoryUploader(connect, api, batch_size=50)
    assert uploader.upload_pending() == 5                  # 같은 호출 안에서 뒤 5건까지
    assert [statuses(connect)[i] for i in ids[55:]] == ["UPLOADED"] * 5
    assert uploader.pending_count() == 55
    sent = len(api.batches)
    assert uploader.upload_pending() == 0 and len(api.batches) == sent
    ids2 = fill(connect, 3, start=200)
    assert uploader.upload_pending() == 3 and api.batches[-1] == ids2


def test_거절된_건이_batch_size를_넘는_다음_호출에서도_뒤_이력을_막지_않는다(connect, api):
    ids = fill(connect, 8)
    api.poison = set(ids[:5])
    uploader = OfflineHistoryUploader(connect, api, batch_size=3)
    assert uploader.upload_pending() == 3
    later = fill(connect, 4, start=300)
    assert uploader.upload_pending() == 4
    assert statuses(connect)[later[-1]] == "UPLOADED"


def test_422가_아닌_오류는_이분하지_않고_올리며_앞서_받아들여진_것은_커밋돼_있다(connect, api):
    ids = fill(connect, 8)
    api.poison = {ids[5]}
    api.errors[3] = ServerTimeout("느림")
    uploader = OfflineHistoryUploader(connect, api)
    # 호출 순서: [0..7] 422 → [0..3] 받음 → [4..7] 422 → [4,5] 쪽에서 3번째(index 3) 호출이 시간 초과
    with pytest.raises(ServerTimeout):
        uploader.upload_pending()
    st = statuses(connect)
    assert [st[i] for i in ids[:4]] == ["UPLOADED"] * 4 and [st[i] for i in ids[4:]] == ["PENDING"] * 4
    assert len(api.batches) == 4                           # 오류 뒤에는 더 보내지 않는다


@pytest.mark.parametrize("error", [DeviceRejected("중지"),
                                   ServerApiError(500, None, "서버 오류"),
                                   ServerApiError(409, ErrorCode.INVALID_INPUT, "충돌")])
def test_422가_아닌_ServerApiError도_그대로_올린다(connect, api, error):
    fill(connect, 4)
    api.errors[0] = error
    with pytest.raises(type(error)):
        OfflineHistoryUploader(connect, api).upload_pending()
    assert len(api.batches) == 1


def test_이분_요청_횟수에_상한이_있다(connect, api, monkeypatch):
    monkeypatch.setattr(offline_history_uploader, "BISECT_REQUEST_FACTOR", 1)   # 묶음당 최대 batch_size번
    ids = fill(connect, 8)
    api.poison = set(ids)                                  # 전부 거절: 끝까지 가르려면 15번이 든다
    uploader = OfflineHistoryUploader(connect, api, batch_size=8)
    assert uploader.upload_pending() == 0
    assert len(api.batches) == 8                           # 상한에서 포기
    assert set(statuses(connect).values()) == {"PENDING"}
    count = len(api.batches)
    uploader.upload_pending()                              # 포기한 건은 거절 목록에 넣지 않아 다음에 다시 시도한다
    assert len(api.batches) > count


def test_상한_기본값은_2배이고_전부_거절돼도_상한_안에서_끝난다(connect, api):
    assert offline_history_uploader.BISECT_REQUEST_FACTOR == 2
    ids = fill(connect, 50)
    api.poison = set(ids)
    uploader = OfflineHistoryUploader(connect, api)
    assert uploader.upload_pending() == 0
    assert len(api.batches) == 99 <= 2 * 50
    assert uploader.pending_count() == 50
    assert uploader.upload_pending() == 0 and len(api.batches) == 99


def test_길이_1_묶음이_거절되면_그_건만_걸러진다(connect, api):
    ids = fill(connect, 1)
    api.poison = set(ids)
    uploader = OfflineHistoryUploader(connect, api)
    assert uploader.upload_pending() == 0
    assert api.batches == [ids]                            # 더 쪼갤 수 없어 한 번만 보냈다
    assert statuses(connect)[ids[0]] == "PENDING" and uploader.pending_count() == 1
    assert uploader.upload_pending() == 0 and len(api.batches) == 1


def test_거절_경고를_남긴다(connect, api, caplog):
    ids = fill(connect, 3)
    api.poison = {ids[1]}
    with caplog.at_level(logging.WARNING):
        OfflineHistoryUploader(connect, api).upload_pending()
    assert ids[1] in caplog.text


def test_묶음_전체가_거절되면_모두_PENDING으로_남고_멈춘다(connect, api):
    ids = fill(connect, 6)
    api.poison = set(ids)
    uploader = OfflineHistoryUploader(connect, api)
    assert uploader.upload_pending() == 0
    assert set(statuses(connect).values()) == {"PENDING"} and uploader.pending_count() == 6
    before = len(api.batches)
    assert uploader.upload_pending() == 0 and len(api.batches) == before


def test_거절_목록은_업로더_인스턴스_메모리에만_있다(connect, api):
    ids = fill(connect, 3)
    api.poison = {ids[0]}
    assert OfflineHistoryUploader(connect, api).upload_pending() == 2
    api.poison = set()                                     # 서버 규칙이 바뀌었다고 하면 새 인스턴스는 다시 보낸다
    assert OfflineHistoryUploader(connect, api).upload_pending() == 1
    assert set(statuses(connect).values()) == {"UPLOADED"}
