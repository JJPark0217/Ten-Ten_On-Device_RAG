"""PostVerificationInbox(P-09·P-10) 테스트와, 실제 업로더·수신함을 넣은 DeviceSyncAgent 연결 주기 시험.

파일 DB(conftest의 connect)와 가짜 API를 쓴다."""
from __future__ import annotations

import pytest

from ondevice_rag.device.models import DeviceRejected, ServerTimeout, ServerUnreachable
from ondevice_rag.device.storage.device_settings_repository import DeviceSettingsRepository
from ondevice_rag.device.storage.verification_inbox_repository import VerificationInboxRepository
from ondevice_rag.device.sync.device_sync_agent import DeviceSyncAgent, SyncTrigger
from ondevice_rag.device.sync.offline_history_uploader import OfflineHistoryUploader
from ondevice_rag.device.sync.post_verification_inbox import CURSOR_KEY, PostVerificationInbox
from ondevice_rag.ragcore.domain.api_schemas import OfflineRecordsResponse, PostVerificationPage
from ondevice_rag.ragcore.domain.enums import RiskLevel, Verdict

from .post_verification_helpers import history, put_history, upload_statuses, verdict
from .test_device_sync_agent import MODEL_ID, CountFailStore, SpySwitcher, initial, plan
from .test_device_sync_cycle import WAIT_S, FakeClock, FakeMonitor, FakeView, HookApi

V = Verdict


class FakePagesApi:
    """커서별 페이지를 돌려준다(없는 커서는 빈 페이지, next_cursor 그대로). 값이 예외면 던진다. 요청한 커서를 남긴다."""

    def __init__(self, pages: dict | None = None) -> None:
        self.pages = pages or {}
        self.cursors: list[str | None] = []

    def fetch_verification_results(self, cursor):
        self.cursors.append(cursor)
        result = self.pages.get(cursor, PostVerificationPage(results=[], next_cursor=cursor))
        if isinstance(result, BaseException):
            raise result
        return result


def page(*results, next_cursor):
    return PostVerificationPage(results=list(results), next_cursor=next_cursor)


def cursor_of(connect):
    with connect() as conn:
        return DeviceSettingsRepository().get(conn, CURSOR_KEY)


def inbox_ids(connect):
    with connect() as conn:
        return sorted(r[0] for r in conn.execute("SELECT record_id FROM verification_inbox"))


@pytest.fixture
def histories(connect):
    with connect() as conn:
        put_history(conn, *(history(f"r{i}", minutes=i) for i in range(6)))


def test_처음에는_커서_없이_요청하고_next_cursor를_저장한다(connect, histories):
    api = FakePagesApi({None: page(verdict("r0"), verdict("r1", V.MISMATCH), next_cursor="c1")})
    inbox = PostVerificationInbox(connect, api)
    assert inbox.pull_results() == 2
    assert api.cursors == [None, "c1"]          # c1으로 한 번 더 물어 빈 페이지를 받고 멈춘다
    assert cursor_of(connect) == "c1" and inbox_ids(connect) == ["r0", "r1"]
    assert inbox.unread_count() == 1


def test_저장된_커서에서_이어_받는다(connect, histories):
    with connect() as conn:
        DeviceSettingsRepository().set(conn, CURSOR_KEY, "c5")
    api = FakePagesApi({"c5": page(verdict("r2"), next_cursor="c6")})
    assert PostVerificationInbox(connect, api).pull_results() == 1
    assert api.cursors == ["c5", "c6"] and cursor_of(connect) == "c6"


def test_여러_페이지를_차례로_받는다(connect, histories):
    api = FakePagesApi({
        None: page(verdict("r0"), verdict("r1"), next_cursor="c1"),
        "c1": page(verdict("r2"), next_cursor="c2"),
        "c2": page(verdict("r3"), next_cursor="c3"),
    })
    assert PostVerificationInbox(connect, api).pull_results() == 4
    assert api.cursors == [None, "c1", "c2", "c3"] and cursor_of(connect) == "c3"


def test_빈_페이지에서_멈추고_커서는_새것이면_저장한다(connect, histories):
    api = FakePagesApi({None: page(next_cursor="c9")})
    assert PostVerificationInbox(connect, api).pull_results() == 0
    assert api.cursors == [None] and cursor_of(connect) == "c9"


def test_next_cursor가_None이면_멈추고_커서를_지우지_않는다(connect, histories):
    with connect() as conn:
        DeviceSettingsRepository().set(conn, CURSOR_KEY, "c1")
    api = FakePagesApi({"c1": page(verdict("r0"), next_cursor=None)})
    assert PostVerificationInbox(connect, api).pull_results() == 1
    assert api.cursors == ["c1"] and cursor_of(connect) == "c1"


def test_next_cursor가_그대로면_멈춘다(connect, histories):
    api = FakePagesApi({None: page(verdict("r0"), next_cursor="c1"), "c1": page(verdict("r1"), next_cursor="c1")})
    assert PostVerificationInbox(connect, api).pull_results() == 2
    assert api.cursors == [None, "c1"]


def test_max_pages까지만_받는다(connect, histories):
    api = FakePagesApi({None: page(verdict("r0"), next_cursor="c1"), "c1": page(verdict("r1"), next_cursor="c2"),
                        "c2": page(verdict("r2"), next_cursor="c3")})
    assert PostVerificationInbox(connect, api, max_pages=2).pull_results() == 2
    assert api.cursors == [None, "c1"] and cursor_of(connect) == "c2"


def test_offline_history에_없는_판정은_건너뛰고_커서는_진행한다(connect, histories):
    api = FakePagesApi({None: page(verdict("없음", V.MISMATCH), verdict("r0"), next_cursor="c1")})
    assert PostVerificationInbox(connect, api).pull_results() == 1
    assert inbox_ids(connect) == ["r0"] and cursor_of(connect) == "c1"


def test_다시_온_판정은_세지_않는다(connect, histories):
    api = FakePagesApi({None: page(verdict("r0"), next_cursor=None)})
    inbox = PostVerificationInbox(connect, api)
    assert inbox.pull_results() == 1
    assert inbox.pull_results() == 0 and inbox_ids(connect) == ["r0"]


@pytest.mark.parametrize("error", [ServerUnreachable("끊김"), ServerTimeout("느림"), DeviceRejected("중지")])
def test_예외는_그대로_올리고_앞_페이지는_남는다(connect, histories, error):
    api = FakePagesApi({None: page(verdict("r0"), next_cursor="c1"), "c1": error})
    with pytest.raises(type(error)):
        PostVerificationInbox(connect, api).pull_results()
    assert inbox_ids(connect) == ["r0"] and cursor_of(connect) == "c1"


def test_페이지_저장_중_실패하면_그_페이지의_판정과_커서가_함께_취소된다(connect, histories):
    class FailingRepo(VerificationInboxRepository):
        def save(self, conn, result):
            if result.record_id == "r2":
                raise RuntimeError("저장 실패")
            return super().save(conn, result)

    api = FakePagesApi({None: page(verdict("r0"), next_cursor="c1"),
                        "c1": page(verdict("r1"), verdict("r2"), next_cursor="c2")})
    with pytest.raises(RuntimeError):
        PostVerificationInbox(connect, api, FailingRepo()).pull_results()
    assert inbox_ids(connect) == ["r0"] and cursor_of(connect) == "c1"


def test_요청_중에는_DB_잠금을_쥐지_않는다(connect, histories):
    class ProbeApi(FakePagesApi):
        def fetch_verification_results(self, cursor):
            with connect() as conn:   # 수신함이 쓰기 잠금을 쥐고 있으면 바로 실패한다
                conn.execute("PRAGMA busy_timeout = 0")
                DeviceSettingsRepository().set(conn, "probe", "1")
            return super().fetch_verification_results(cursor)

    api = ProbeApi({None: page(verdict("r0"), next_cursor="c1")})
    assert PostVerificationInbox(connect, api).pull_results() == 1


def test_api가_없으면_pull_results는_RuntimeError이고_화면용은_쓸_수_있다(connect, histories):
    with connect() as conn:
        VerificationInboxRepository().save(conn, verdict("r1", V.MISMATCH))
    inbox = PostVerificationInbox(connect, None)
    with pytest.raises(RuntimeError):
        inbox.pull_results()
    assert inbox.unread_count() == 1 and [e.record_id for e in inbox.list_for_review()] == ["r1"]


def test_화면용_목록_순서와_확인은_커밋된다(connect):
    with connect() as conn:
        put_history(conn, history("high", minutes=0, risk=RiskLevel.HIGH), history("new", minutes=5))
    api = FakePagesApi({None: page(verdict("high", V.MISMATCH), verdict("new", V.NEW_ANSWER), next_cursor=None)})
    inbox = PostVerificationInbox(connect, api)
    inbox.pull_results()
    assert [e.record_id for e in inbox.list_for_review()] == ["high", "new"]
    assert [e.record_id for e in inbox.list_for_review(limit=1)] == ["high", "new"]   # 미확인 알림은 limit과 무관하게 모두
    assert inbox.acknowledge("high") is True and inbox.acknowledge("high") is False
    other = PostVerificationInbox(connect, None)            # 새 연결에서도 확인이 보인다
    assert other.unread_count() == 1
    assert [e.record_id for e in other.list_for_review()] == ["new", "high"]


@pytest.mark.parametrize("bad", [0, -1, True, 2.0])
def test_max_pages가_잘못되면_ValueError(connect, bad):
    with pytest.raises(ValueError):
        PostVerificationInbox(connect, None, max_pages=bad)


# ------------------------------------------------------------ 동기화 에이전트와 맞물림(D-21 3·10단계)

class ServerFake:
    """오프라인 이력을 받으면 받은 것마다 MISMATCH 판정을 만들어 결과 요청에서 두 건씩 돌려주는 서버 흉내.
    커서는 지금까지 전달한 건수다."""

    def __init__(self) -> None:
        self.uploaded: list[str] = []
        self.cursors: list[str | None] = []

    def upload_offline_records(self, records):
        ids = [r.record_id for r in records]
        new = [i for i in ids if i not in self.uploaded]
        self.uploaded += new
        return OfflineRecordsResponse(accepted=new, duplicates=[i for i in ids if i not in new])

    def fetch_verification_results(self, cursor):
        self.cursors.append(cursor)
        start = int(cursor) if cursor is not None else 0
        results = [verdict(rid, V.MISMATCH) for rid in self.uploaded[start:start + 2]]
        return page(*results, next_cursor=str(start + len(results)))


def test_연결_주기가_실제_업로더와_수신함으로_올리고_받는다(connect, tmp_path):
    events: list[str] = []
    switcher = SpySwitcher(connect, vector_store=CountFailStore(), events=events)
    sync_api = HookApi(events)
    monitor = FakeMonitor()
    server = ServerFake()
    agent = DeviceSyncAgent(
        connect, switcher, sync_api, embedding_model_id=MODEL_ID, rules_dir=tmp_path / "rules", page_size=2,
        monitor=monitor, view=FakeView(), clock=FakeClock(),
        uploader=OfflineHistoryUploader(connect, server, batch_size=2),
        inbox=PostVerificationInbox(connect, server),
    )
    try:
        initial(agent, sync_api, 1)
        sync_api.plan = plan(version=5)
        with connect() as conn:
            put_history(conn, *(history(f"r{i}", minutes=i) for i in range(3)))
        monitor.put(results_ready=True)
        result = agent.run_connected_cycle({SyncTrigger.RESULTS_READY})
        assert result.ran[0] == "upload" and result.ran[-1] == "pull" and result.skipped_reason is None
        assert server.uploaded == ["r0", "r1", "r2"]
        with connect() as conn:
            assert set(upload_statuses(conn).values()) == {"UPLOADED"}
        assert inbox_ids(connect) == ["r0", "r1", "r2"] and cursor_of(connect) == "3"
        assert server.cursors == [None, "2", "3"]
        assert PostVerificationInbox(connect, None).unread_count() == 3
    finally:
        agent.stop(WAIT_S)
