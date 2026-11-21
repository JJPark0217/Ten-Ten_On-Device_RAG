"""DeviceSyncAgent.run_connected_cycle·request·start·stop(D-21) 테스트.

test_device_sync_agent.py의 가짜 API·SpySwitcher·FakeVectorStore를 그대로 쓰고, 연결 모니터·설정 View·이력 업로드·결과 수신은
가짜로 둔다. 대부분 스레드 없이 run_connected_cycle을 직접 부르고, 워커는 아래쪽 소수 테스트만 띄운다. 시각은 가짜 시계,
스레드 동기화는 Event·Condition(짧은 timeout)으로 하고 time.sleep은 쓰지 않는다.
SyncFailed 원인 분기(보정 1·H1)는 SyncFailed를 직접 던지지 않고 실제 sync_database를 거쳐 만든다."""
from __future__ import annotations

import threading
import time
from dataclasses import replace

import pytest

from ondevice_rag.device.models import (
    DeviceRejected,
    LinkStatus,
    ServerApiError,
    ServerTimeout,
    ServerUnreachable,
)
from ondevice_rag.device.sync.device_sync_agent import (
    CycleResult,
    DeviceSyncAgent,
    SyncFailed,
    SyncStage,
    SyncTrigger,
)
from ondevice_rag.ragcore.domain.api_schemas import SyncCompleteRequest
from ondevice_rag.ragcore.domain.enums import DeviceStatus, ErrorCode

from .test_device_sync_agent import (
    MODEL_ID,
    CountFailStore,
    FakeApi,
    SpySwitcher,
    ent,
    full_plan,
    initial,
    plan,
    rows,
)

T = SyncTrigger
ACTIVE, SUSPENDED, PENDING = DeviceStatus.ACTIVE, DeviceStatus.SUSPENDED, DeviceStatus.PENDING
WIPED = SyncCompleteRequest(db_version=0, applied_level=None, doc_count=0, wiped=True, wipe_seq=1)


def wiped(seq: int) -> SyncCompleteRequest:
    return WIPED.model_copy(update={"wipe_seq": seq})


WAIT_S = 5.0   # 워커 테스트에서 기다리는 상한(보통은 곧바로 끝난다)


# ------------------------------------------------------------ 가짜

class FakeMonitor:
    """ConnectionMonitor 흉내. set은 바뀌었으면 알림까지, put은 알림 없이 바꾼다(heartbeat 값이 그대로인 경우)."""

    def __init__(self) -> None:
        self.link = LinkStatus(reachable=True, device_status=ACTIVE)
        self.listeners: list = []

    def current(self) -> LinkStatus:
        return self.link

    def on_change(self, listener) -> None:
        self.listeners.append(listener)

    def put(self, **changes) -> None:
        self.link = replace(self.link, **changes)

    def set(self, **changes) -> None:
        old = self.link
        self.put(**changes)
        if old != self.link:
            for listener in list(self.listeners):
                listener(old, self.link)


class FakeView:
    """DeviceSettingsView 흉내. fail에 예외를 넣으면 다음 offline_locked 읽기가 한 번 예외."""

    def __init__(self) -> None:
        self.locked = False
        self.fail: BaseException | None = None
        self.reads = 0

    @property
    def offline_locked(self) -> bool:
        self.reads += 1
        if self.fail is not None:
            error, self.fail = self.fail, None
            raise error
        return self.locked


class FakeClock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


class SpyStep:
    """3·10단계 가짜. 호출을 events에 남기고, hook을 부른 뒤 error가 있으면 던진다."""

    def __init__(self, events: list[str], name: str) -> None:
        self.events = events
        self.name = name
        self.calls = 0
        self.error: BaseException | None = None
        self.hook = None
        self.result = 0

    def _step(self) -> int:
        self.calls += 1
        self.events.append(self.name)
        if self.hook is not None:
            self.hook()
        if self.error is not None:
            raise self.error
        return self.result


class SpyUploader(SpyStep):
    def upload_pending(self) -> int:
        return self._step()


class SpyInbox(SpyStep):
    def pull_results(self) -> int:
        return self._step()


class HookApi(FakeApi):
    """계획 요청 직전에 on_plan을 부른다(실패 직후의 연결 상태를 바꾸거나 주기 중 요청을 넣는 데 씀)."""

    def __init__(self, events) -> None:
        super().__init__(events)
        self.on_plan = None
        self.planned = threading.Event()

    def request_sync_plan(self, request):
        self.planned.set()
        if self.on_plan is not None:
            self.on_plan()
        return super().request_sync_plan(request)


class WipeSwitcher(SpySwitcher):
    """wipe_all 호출을 남기고, 그때 에이전트의 내부 잠금이 잡혀 있었는지 기록한다."""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.owner: DeviceSyncAgent | None = None
        self.busy_at_wipe: list[bool] = []

    def wipe_all(self):
        self._maybe_fail("wipe")
        if self.owner is not None:
            self.busy_at_wipe.append(self.owner._busy.locked())
        return super().wipe_all()


class RecordingAgent(DeviceSyncAgent):
    """워커 테스트용. 주기마다 받은 트리거와 결과를 남기고 Condition으로 알린다. raise_once면 다음 주기가 한 번 예외."""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.cond = threading.Condition()
        self.cycles: list[frozenset] = []
        self.results: list[CycleResult] = []
        self.periodic_calls = 0
        self.raise_once: BaseException | None = None

    def run_connected_cycle(self, triggers):
        try:
            if self.raise_once is not None:
                error, self.raise_once = self.raise_once, None
                raise error
            result = super().run_connected_cycle(triggers)
            self.results.append(result)
            return result
        finally:
            with self.cond:
                self.cycles.append(frozenset(triggers))
                self.cond.notify_all()

    def _periodic_due(self):
        due = super()._periodic_due()
        with self.cond:
            self.periodic_calls += 1
            self.cond.notify_all()
        return due

    def wait_until(self, predicate) -> None:
        with self.cond:
            assert self.cond.wait_for(predicate, WAIT_S), "워커가 제한 시간 안에 도달하지 못했습니다"


# ------------------------------------------------------------ fixture

@pytest.fixture
def events() -> list[str]:
    return []


@pytest.fixture
def store() -> CountFailStore:
    return CountFailStore()


@pytest.fixture
def switcher(connect, store, events) -> WipeSwitcher:
    return WipeSwitcher(connect, vector_store=store, events=events)


@pytest.fixture
def api(events) -> HookApi:
    return HookApi(events)


@pytest.fixture
def monitor() -> FakeMonitor:
    return FakeMonitor()


@pytest.fixture
def view() -> FakeView:
    return FakeView()


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def uploader(events) -> SpyUploader:
    return SpyUploader(events, "upload")


@pytest.fixture
def inbox(events) -> SpyInbox:
    return SpyInbox(events, "pull")


@pytest.fixture
def make(connect, switcher, api, tmp_path, monitor, view, clock, events):
    """에이전트를 만든다. 기본으로 처음 동기화(DB 버전 5, 문서 1)를 sync_database로 해 두고 기록을 비운다. 이렇게 해도
    D-21의 '첫 연결 동기화'는 아직 안 한 상태다(run_connected_cycle을 거치지 않았으므로)."""
    made: list[DeviceSyncAgent] = []

    def _make(*, cls=DeviceSyncAgent, prime=True, **kwargs) -> DeviceSyncAgent:
        kwargs.setdefault("monitor", monitor)
        kwargs.setdefault("view", view)
        kwargs.setdefault("clock", clock)
        agent = cls(connect, switcher, api, embedding_model_id=MODEL_ID, rules_dir=tmp_path / "rules", page_size=2,
                    **kwargs)
        switcher.owner = agent
        made.append(agent)
        if prime:
            initial(agent, api, 1)
            api.plan = plan(version=5)   # 이후 기본은 빈 계획
            events.clear()
            api.reports.clear()
            api.requests.clear()
        return agent

    yield _make
    for agent in made:
        agent.stop(WAIT_S)


@pytest.fixture
def agent(make, uploader, inbox) -> DeviceSyncAgent:
    """이력 업로드·결과 수신까지 넣은 에이전트."""
    return make(uploader=uploader, inbox=inbox)


def finish_first_sync(agent, api, clock, events) -> None:
    """첫 연결 동기화를 끝내고 settle 구간을 지나 기록을 비운다."""
    result = agent.run_connected_cycle(())
    assert "sync" in result.ran and result.summary is not None
    clock.t += 100
    events.clear()
    api.reports.clear()
    api.requests.clear()


def make_pending_report(agent, api, events) -> None:
    """완료 보고만 실패한 동기화로 보내지 못한 보고를 남긴다."""
    api.report_error = ServerUnreachable("보고 실패")
    agent.sync_database()
    api.report_error = None
    assert agent.has_pending_report
    events.clear()
    api.reports.clear()
    api.requests.clear()


# ------------------------------------------------------------ 생성자·전제

@pytest.mark.parametrize("kwargs", [
    {"poll_interval_s": 0}, {"poll_interval_s": -1}, {"poll_interval_s": float("inf")}, {"poll_interval_s": True},
    {"settle_s": -0.1}, {"settle_s": float("nan")}, {"settle_s": "10"},
])
def test_간격_값이_잘못되면_ValueError(make, kwargs):
    with pytest.raises(ValueError):
        make(prime=False, **kwargs)


def test_기존_호출은_monitor_없이도_sync_database를_쓴다(make):
    agent = make(monitor=None, view=None)   # prime이 sync_database를 돈다
    assert agent.progress().last_summary is not None


@pytest.mark.parametrize("missing", ["monitor", "view"])
def test_monitor나_view가_없으면_주기와_start는_ValueError(make, missing):
    agent = make(prime=False, **{missing: None})
    with pytest.raises(ValueError):
        agent.run_connected_cycle(())
    with pytest.raises(ValueError):
        agent.start()


def test_트리거는_하나도_문자열도_집합도_받는다(agent, api):
    assert "sync" in agent.run_connected_cycle(T.MANUAL).ran
    assert "sync" in agent.run_connected_cycle("MANUAL").ran
    assert "sync" in agent.run_connected_cycle([T.MANUAL, T.RECONNECTED]).ran
    with pytest.raises(ValueError):
        agent.run_connected_cycle("없는트리거")


def test_sync_database와_겹치면_RuntimeError(agent, monitor):
    monitor.put(wipe_required=True, wipe_seq=1)
    agent._busy.acquire()
    try:
        with pytest.raises(RuntimeError):
            agent.run_connected_cycle(())
    finally:
        agent._busy.release()


# ------------------------------------------------------------ 가드

def expected_guard(status, locked, reachable, wipe):
    if status is PENDING:
        return (), "pending"
    # 삭제 지시(ISS-173)는 고정·끊김이어도 지우고, 서버와 통신하는 완료 보고만 미룬다
    if wipe:
        return ("wipe",), "offline_locked" if locked else None if reachable else "unreachable"
    if locked:
        return (), "offline_locked"
    if not reachable:
        return (), "unreachable"
    if status is SUSPENDED:
        return (), "suspended"
    return ("upload", "sync"), None


@pytest.mark.parametrize("wipe", [False, True])
@pytest.mark.parametrize("reachable", [True, False])
@pytest.mark.parametrize("locked", [False, True])
@pytest.mark.parametrize("status", [PENDING, ACTIVE, SUSPENDED])
def test_가드_경우의_수(agent, api, monitor, view, uploader, inbox, switcher, events, status, locked, reachable, wipe):
    # 끊긴 상태의 wipe_required는 실제 모니터가 만들지 않지만 고정·끊김이어도 지우는지 확인하려고 넣는다
    monitor.put(device_status=status, reachable=reachable, wipe_required=wipe, wipe_seq=1 if wipe else 0)
    view.locked = locked
    result = agent.run_connected_cycle(())
    ran, reason = expected_guard(status, locked, reachable, wipe)
    assert (result.ran, result.skipped_reason) == (ran, reason)
    assert ("wipe" in events) == ("wipe" in ran)
    assert uploader.calls == (1 if "upload" in ran else 0) and inbox.calls == 0
    if not ran:
        assert events == [] and api.reports == []
    if wipe and status is not PENDING:
        assert (api.reports == [WIPED]) == (reason is None)   # 보고는 막히지 않았을 때만


def test_고정이면_wipe_required여도_지우기만_하고_서버와_통신하지_않는다(
    agent, api, monitor, view, uploader, inbox, events, connect
):
    monitor.put(device_status=SUSPENDED, wipe_required=True, wipe_seq=1)
    view.locked = True
    result = agent.run_connected_cycle({T.WIPE_REQUIRED, T.MANUAL, T.RECONNECTED})
    assert result == CycleResult(ran=("wipe",), skipped_reason="offline_locked")
    assert events == ["wipe"] and api.reports == [] and api.requests == []
    assert uploader.calls == 0 and inbox.calls == 0
    assert rows(connect) == []                      # 로컬은 지웠다
    assert agent._wipe_pending_value() == 1         # 보고를 못 했으니 삭제 대기는 남는다


def test_고정_해제_뒤_첫_연결은_wipe만_하고_업로드_동기화_수신은_안_한다(agent, api, monitor, uploader, inbox, events, connect):
    monitor.put(reachable=False)
    agent.run_connected_cycle(())   # 고정 중·끊김: 아무것도 안 함
    monitor.put(reachable=True, device_status=SUSPENDED, wipe_required=True, wipe_seq=1, results_ready=True)
    result = agent.run_connected_cycle({T.RECONNECTED, T.WIPE_REQUIRED, T.RESULTS_READY})
    assert result == CycleResult(ran=("wipe",))
    assert events == ["wipe", "report"] and uploader.calls == 0 and inbox.calls == 0
    assert api.requests == [] and api.reports == [WIPED]
    assert rows(connect) == []


def test_첫_확인이_끊김이면_조용히_끝나고_첫_연결_플래그를_바꾸지_않는다(agent, monitor, events):
    monitor.put(reachable=False)
    assert agent.run_connected_cycle(()) == CycleResult(skipped_reason="unreachable")
    monitor.put(reachable=True)
    assert "sync" in agent.run_connected_cycle(()).ran   # 연결되면 첫 연결 동기화가 돈다


# ------------------------------------------------------------ 2단계 전체 삭제

def test_wipe_성공이면_wiped_보고_한_번_뒤_주기_끝(agent, api, monitor, uploader, inbox, connect, switcher):
    monitor.put(device_status=SUSPENDED, wipe_required=True, wipe_seq=1, results_ready=True, sync_required=True)
    result = agent.run_connected_cycle({T.MANUAL, T.RESULTS_READY})
    assert result == CycleResult(ran=("wipe",))
    assert api.reports == [WIPED] and api.requests == []
    assert uploader.calls == 0 and inbox.calls == 0
    assert rows(connect) == []
    assert switcher.busy_at_wipe == [True] and not agent._busy.locked()


def test_wiped_보고는_주기_시작_때_본_wipe_seq를_싣는다(agent, api, monitor):
    monitor.put(device_status=SUSPENDED, wipe_required=True, wipe_seq=5)
    agent.run_connected_cycle(T.MANUAL)
    assert api.reports == [SyncCompleteRequest(db_version=0, applied_level=None, doc_count=0, wiped=True, wipe_seq=5)]


def test_wipe_seq가_0이면_지우되_보고하지_않는다(agent, api, monitor, switcher, connect, caplog):
    monitor.put(device_status=SUSPENDED, wipe_required=True, wipe_seq=0)
    result = agent.run_connected_cycle(T.MANUAL)
    assert result == CycleResult(ran=("wipe",))
    assert api.reports == [] and rows(connect) == []
    assert "지시 번호" in caplog.text and not agent._busy.locked()


def test_ACTIVE여도_wipe_required면_wipe만(agent, api, monitor, uploader):
    monitor.put(wipe_required=True, wipe_seq=1)
    assert agent.run_connected_cycle(T.MANUAL).ran == ("wipe",)
    assert api.reports == [WIPED] and uploader.calls == 0


def test_wipe_all이_실패하면_보고하지_않는다(agent, api, monitor, switcher, connect):
    monitor.put(device_status=SUSPENDED, wipe_required=True, wipe_seq=1)
    switcher.fail["wipe"] = RuntimeError("drop 실패")
    result = agent.run_connected_cycle(())
    assert result == CycleResult(ran=("wipe",), skipped_reason="wipe_failed")
    assert api.reports == [] and not agent._busy.locked()


def test_wipe_보고가_실패해도_예외_없이_끝난다(agent, api, monitor, connect):
    monitor.put(device_status=SUSPENDED, wipe_required=True, wipe_seq=1)
    api.report_error = ServerUnreachable("끊김")
    assert agent.run_connected_cycle(()) == CycleResult(ran=("wipe",))
    assert rows(connect) == [] and api.reports == []
    assert agent._wipe_pending_value() == 1         # 보고에 성공할 때까지 삭제 대기를 유지한다


def test_wipe_뒤에는_보내지_못한_완료_보고와_백오프가_없다(agent, api, monitor, events):
    make_pending_report(agent, api, events)
    agent._consecutive_failures = 5
    agent._next_auto_at = 10 ** 9
    monitor.put(device_status=SUSPENDED, wipe_required=True, wipe_seq=1)
    agent.run_connected_cycle(())
    assert not agent.has_pending_report and api.reports == [WIPED]
    assert agent._consecutive_failures == 0 and agent._next_auto_at is None


def test_wipe_보고_직후_한_번_더_돌아도_안전하다(agent, api, monitor, connect, switcher):
    """보정 4: 보고 뒤 다음 heartbeat까지 wipe_required가 참으로 남아 같은 삭제가 다시 돈다."""
    monitor.put(device_status=SUSPENDED, wipe_required=True, wipe_seq=1)
    first = agent.run_connected_cycle(T.WIPE_REQUIRED)
    second = agent.run_connected_cycle(())
    assert first == second == CycleResult(ran=("wipe",))
    assert api.reports == [WIPED, WIPED] and rows(connect) == []
    assert switcher.events.count("wipe") == 2


# ------------------------------------------------------------ 순서와 None 단계

def test_순서는_업로드_보고재전송_동기화_수신(agent, api, events, monitor):
    make_pending_report(agent, api, events)
    monitor.put(results_ready=True)
    result = agent.run_connected_cycle(())
    assert result.ran == ("upload", "flush", "sync", "pull") and result.skipped_reason is None
    assert events[0] == "upload" and events[1] == "report"   # flush
    assert events.index("plan") > 1 and events[-2] == "report" and events[-1] == "pull"
    assert len(api.reports) == 2 and not agent.has_pending_report


def test_uploader와_inbox가_None이면_3_10단계를_조용히_건너뛴다(make, api, monitor, events):
    agent = make()
    monitor.put(results_ready=True)
    result = agent.run_connected_cycle({T.RECONNECTED, T.RESULTS_READY, T.MANUAL})
    assert result.ran == ("sync",) and result.skipped_reason is None and result.error is None
    assert result.summary is not None and api.reports == [SyncCompleteRequest(db_version=5, applied_level=1, doc_count=1)]
    assert "upload" not in events and "pull" not in events


def test_None_단계만_있고_할_일이_없으면_ran이_비어_있다(make, api, monitor, clock, events):
    agent = make()
    finish_first_sync(agent, api, clock, events)
    monitor.put(results_ready=True)   # inbox가 없으니 할 일 없음
    assert agent.run_connected_cycle(T.RESULTS_READY) == CycleResult()
    assert events == []


# ------------------------------------------------------------ 4~9단계 조건

@pytest.mark.parametrize("trigger,link,runs", [
    ({T.SYNC_REQUIRED}, {}, True),
    ({T.MANUAL}, {}, True),
    ({T.STARTUP_DAMAGED}, {}, True),
    (set(), {"sync_required": True}, True),
    ({T.RECONNECTED}, {}, False),
    ({T.RESULTS_READY}, {}, False),
    ({T.WIPE_REQUIRED}, {}, False),   # 알림 뒤 wipe_required가 이미 거짓이 된 경우
    (set(), {}, False),
])
def test_4_9단계_조건표(make, api, monitor, clock, events, trigger, link, runs):
    agent = make()
    finish_first_sync(agent, api, clock, events)
    monitor.put(**link)
    result = agent.run_connected_cycle(trigger)
    assert ("sync" in result.ran) == runs
    assert (len(api.requests) == 1) == runs


def test_catalog_damaged만으로는_돌지_않는다(make, api, monitor, clock, events, switcher):
    """D-22 H1 회귀: 전체 재동기화 뒤에도 손상이면 주기 확인마다 30.6MB가 반복된다."""
    agent = make()
    finish_first_sync(agent, api, clock, events)
    switcher._catalog_damaged = True
    assert "sync" not in agent.run_connected_cycle(()).ran
    assert "sync" not in agent.run_connected_cycle(T.RECONNECTED).ran
    assert api.requests == []


def test_RECONNECTED만이면_보고_재전송만(make, api, clock, events):
    agent = make()
    finish_first_sync(agent, api, clock, events)
    make_pending_report(agent, api, events)
    result = agent.run_connected_cycle(T.RECONNECTED)
    assert result.ran == ("flush",) and api.requests == [] and len(api.reports) == 1
    assert not agent.has_pending_report


def test_첫_연결_동기화는_한_번만(agent, api, events):
    first = agent.run_connected_cycle(())
    assert first.ran == ("upload", "sync") and first.summary is not None
    assert api.reports == [SyncCompleteRequest(db_version=5, applied_level=1, doc_count=1)]   # 빈 계획으로 보고 다시 보냄
    second = agent.run_connected_cycle(())
    assert second.ran == ("upload",) and len(api.requests) == 1


def test_첫_연결_동기화가_실패하면_다음_주기에_다시(agent, api):
    api.plan_error = ServerApiError(503, None, "점검")
    assert agent.run_connected_cycle(()).error is not None
    api.plan_error = None
    assert agent.run_connected_cycle(()).summary is not None
    assert "sync" not in agent.run_connected_cycle(()).ran
    assert len(api.requests) == 2


# ------------------------------------------------------------ SyncFailed 원인 분기(보정 1·H1, 실제 sync_database)

def test_계획_요청_연결_끊김이고_실제로_끊겼으면_세지_않고_멈춘다(agent, api, monitor, inbox):
    api.plan_error = ServerUnreachable("끊김")
    api.on_plan = lambda: monitor.put(reachable=False)
    result = agent.run_connected_cycle(T.RESULTS_READY)
    assert isinstance(result.error, SyncFailed) and result.error.stage is SyncStage.PLANNING
    assert isinstance(result.error.__cause__, ServerUnreachable)
    assert result.skipped_reason == "unreachable" and result.ran == ("upload", "sync")
    assert agent._consecutive_failures == 0 and inbox.calls == 0


def test_계획_요청_연결_끊김이어도_아직_연결돼_있으면_센다(agent, api, inbox):
    """H1: heartbeat는 되는데 계획 요청만 실패. 세지 않으면 주기 확인마다 다시 시도한다."""
    api.plan_error = ServerUnreachable("이 요청만 실패")
    result = agent.run_connected_cycle(T.RESULTS_READY)
    assert isinstance(result.error.__cause__, ServerUnreachable) and result.skipped_reason is None
    assert agent._consecutive_failures == 1 and result.ran == ("upload", "sync", "pull") and inbox.calls == 1


@pytest.mark.parametrize("still_reachable", [True, False])
def test_계획_요청_DeviceRejected는_연결과_무관하게_세지_않고_멈춘다(agent, api, monitor, inbox, still_reachable):
    api.plan_error = DeviceRejected("사용 중지")
    if not still_reachable:
        api.on_plan = lambda: monitor.put(reachable=False)
    result = agent.run_connected_cycle(T.RESULTS_READY)
    assert isinstance(result.error.__cause__, DeviceRejected) and result.skipped_reason == "rejected"
    assert agent._consecutive_failures == 0 and inbox.calls == 0


def test_스테이징_페이지_시간_초과이고_연결돼_있으면_센다(agent, api, inbox):
    """H1: chunk 페이지(30초)만 시간 초과. 세지 않으면 30초마다 큰 내려받기를 다시 한다."""
    api.docs[3] = 2
    api.plan = plan(ent(3), version=6)
    api.page_errors[(3, 0)] = ServerTimeout("chunk 30초")
    result = agent.run_connected_cycle(T.RESULTS_READY)
    assert result.error.stage is SyncStage.STAGING and isinstance(result.error.__cause__, ServerTimeout)
    assert result.error.counted is False   # sync_fail_count(전체 재동기화)는 세지 않지만 백오프는 센다
    assert agent._consecutive_failures == 1 and inbox.calls == 1 and result.skipped_reason is None


def test_스테이징_페이지_시간_초과_뒤_끊겼으면_세지_않는다(agent, api, monitor, inbox):
    api.docs[3] = 2
    api.plan = plan(ent(3), version=6)
    api.page_errors[(3, 0)] = ServerTimeout("chunk 30초")
    api.page_hook = lambda doc_id, offset: monitor.put(reachable=False)
    result = agent.run_connected_cycle(T.RESULTS_READY)
    assert result.error.stage is SyncStage.STAGING and result.skipped_reason == "unreachable"
    assert agent._consecutive_failures == 0 and inbox.calls == 0


def test_정리_실패는_세고_10단계로(agent, api, switcher, inbox):
    switcher.fail["discard"] = RuntimeError("discard 실패")
    result = agent.run_connected_cycle(T.RESULTS_READY)
    assert result.error.stage is SyncStage.CLEANUP and api.requests == []
    assert agent._consecutive_failures == 1 and inbox.calls == 1 and result.ran[-1] == "pull"


def test_503은_세고_10단계로(agent, api, inbox):
    api.plan_error = ServerApiError(503, None, "점검")
    result = agent.run_connected_cycle(T.RESULTS_READY)
    assert result.error.stage is SyncStage.PLANNING and isinstance(result.error.__cause__, ServerApiError)
    assert agent._consecutive_failures == 1 and inbox.calls == 1 and result.skipped_reason is None


# ------------------------------------------------------------ 백오프

def fail_auto(agent, api) -> CycleResult:
    api.plan_error = ServerApiError(503, None, "점검")
    return agent.run_connected_cycle(T.SYNC_REQUIRED)


def test_백오프_1_2회는_다음_주기에_3회부터_60초_4회_120초(make, api, clock):
    agent = make()
    for n in (1, 2, 3):
        result = fail_auto(agent, api)
        assert result.error is not None and agent._consecutive_failures == n
    assert len(api.requests) == 3   # 1·2회째 뒤에는 시각을 옮기지 않아도 바로 다시 했다
    clock.t += 59.9
    assert fail_auto(agent, api).skipped_reason == "backoff" and len(api.requests) == 3
    clock.t += 0.1
    assert fail_auto(agent, api).error is not None and agent._consecutive_failures == 4
    clock.t += 119.9
    assert fail_auto(agent, api).skipped_reason == "backoff"
    clock.t += 0.1
    fail_auto(agent, api)
    assert agent._consecutive_failures == 5 and len(api.requests) == 5


def test_백오프_상한은_3600초(make, api, clock):
    agent = make()
    for _ in range(12):
        fail_auto(agent, api)
        clock.t += 3600
    assert agent._consecutive_failures == 12
    assert agent._next_auto_at == clock.t   # 마지막 실패 시각 + 3600
    clock.t -= 0.1
    assert fail_auto(agent, api).skipped_reason == "backoff"


def test_MANUAL은_백오프를_무시하고_성공하면_0(make, api, clock):
    agent = make()
    for _ in range(3):
        fail_auto(agent, api)
    assert fail_auto(agent, api).skipped_reason == "backoff"
    api.plan_error = None
    result = agent.run_connected_cycle(T.MANUAL)
    assert result.summary is not None and agent._consecutive_failures == 0 and agent._next_auto_at is None
    clock.t += 100
    assert agent.run_connected_cycle(T.SYNC_REQUIRED).summary is not None   # 백오프 없이 자동 시도


def test_고쳐지지_않은_손상도_세고_첫_연결은_끝난다(make, api, switcher, store):
    agent = make()
    api.plan = full_plan(ent(1), version=7)
    switcher.after_commit = lambda: setattr(store, "count_fail", True)
    result = agent.run_connected_cycle(T.MANUAL)
    assert result.summary is not None and result.summary.integrity_damaged_after is True
    assert agent._consecutive_failures == 1 and agent._first_sync_done


def test_백오프_중에도_보고_재전송은_한다(make, api, clock, events):
    """보정 2: 백오프로 4~9단계를 건너뛰는 주기에도, RECONNECTED가 아닌 트리거에서도 보고는 다시 보낸다."""
    agent = make()
    api.report_error = ServerUnreachable("보고 실패")
    agent.sync_database()   # 보고만 실패한 성공 동기화(직접 불러 백오프 카운터는 그대로)
    assert agent.has_pending_report
    for _ in range(3):
        assert "flush" in fail_auto(agent, api).ran   # 실패하는 주기에도 매번 보고를 다시 시도한다
    assert agent._consecutive_failures == 3 and agent.has_pending_report
    api.report_error = None
    api.requests.clear()
    result = agent.run_connected_cycle(T.SYNC_REQUIRED)
    assert result.ran == ("flush",) and result.skipped_reason == "backoff"
    assert api.requests == [] and len(api.reports) == 1 and not agent.has_pending_report


def test_RESULTS_READY_주기에서도_보고_재전송(agent, api, clock, events):
    finish_first_sync(agent, api, clock, events)
    make_pending_report(agent, api, events)
    result = agent.run_connected_cycle(T.RESULTS_READY)
    assert result.ran == ("upload", "flush", "pull") and len(api.reports) == 1


def test_보고_재전송이_실패해도_계속한다(agent, api, events):
    make_pending_report(agent, api, events)
    api.report_error = RuntimeError("보고 실패")
    result = agent.run_connected_cycle(T.MANUAL)
    assert result.ran == ("upload", "flush", "sync", "pull") and result.summary is not None
    assert agent.has_pending_report   # 이번 동기화 보고도 실패해 남았다


# ------------------------------------------------------------ 3·10단계 예외

@pytest.mark.parametrize("error,reason", [
    (ServerUnreachable("끊김"), "unreachable"),
    (DeviceRejected("사용 중지"), "rejected"),
])
def test_업로드_연결_거절_예외는_주기를_멈춘다(agent, api, uploader, inbox, error, reason):
    uploader.error = error
    result = agent.run_connected_cycle({T.MANUAL, T.RESULTS_READY})
    assert result == CycleResult(ran=("upload",), skipped_reason=reason)
    assert api.requests == [] and inbox.calls == 0


TOKEN_INVALID = ServerApiError(401, ErrorCode.TOKEN_INVALID, "invalid token")


def test_업로드가_401_TOKEN_INVALID면_주기를_멈춘다(agent, api, uploader, inbox):
    uploader.error = TOKEN_INVALID
    result = agent.run_connected_cycle({T.MANUAL, T.RESULTS_READY})
    assert result == CycleResult(ran=("upload",), skipped_reason="token_invalid")
    assert api.requests == [] and inbox.calls == 0


def test_수신이_401_TOKEN_INVALID면_멈춘다(agent, inbox):
    inbox.error = TOKEN_INVALID
    result = agent.run_connected_cycle(T.MANUAL)
    assert result.ran == ("upload", "sync", "pull") and result.skipped_reason == "token_invalid"


@pytest.mark.parametrize("error", [
    ServerApiError(401, None, "본문 없는 401"), ServerApiError(403, None, "x"), ServerApiError(500, None, "x"),
    ServerApiError(403, ErrorCode.TOKEN_INVALID, "상태가 401이 아님"),
])
def test_TOKEN_INVALID가_아닌_서버_오류는_업로드에서_다음_단계로(agent, uploader, error):
    uploader.error = error
    result = agent.run_connected_cycle({T.MANUAL})
    assert result.ran == ("upload", "sync", "pull") and result.skipped_reason is None


def test_계획_요청이_401이면_백오프를_세지_않고_멈추며_복구_뒤_바로_동기화한다(agent, api, inbox):
    api.plan_error = TOKEN_INVALID
    for _ in range(5):   # 센다면 3번째부터 백오프에 걸린다
        result = agent.run_connected_cycle(T.RESULTS_READY)
        assert isinstance(result.error, SyncFailed) and result.error.__cause__ is TOKEN_INVALID
        assert result.skipped_reason == "token_invalid"
        assert agent._consecutive_failures == 0 and agent._next_auto_at is None
    assert inbox.calls == 0
    api.plan_error = None                                    # 토큰이 복구됐다
    result = agent.run_connected_cycle(T.RESULTS_READY)
    assert result.summary is not None and result.skipped_reason is None


@pytest.mark.parametrize("error", [
    ServerApiError(401, None, "본문 없는 401"), ServerApiError(500, None, "x"),
])
def test_TOKEN_INVALID가_아닌_계획_오류는_지금처럼_센다(agent, api, error):
    api.plan_error = error
    result = agent.run_connected_cycle(T.RESULTS_READY)
    assert result.skipped_reason is None
    assert agent._consecutive_failures == 1


def test_연결_모니터가_토큰_거절을_알리면_주기를_건너뛴다(agent, api, monitor, uploader, inbox, events):
    monitor.put(token_rejected=True, wipe_required=True, wipe_seq=1)
    result = agent.run_connected_cycle({T.MANUAL, T.WIPE_REQUIRED})
    # 11-14 (a) 결정을 바꿈(ISS-173): 삭제 지시를 저장해 두므로 토큰 거절 중에도 지우고, 보고만 복구 뒤로 미룬다
    assert result == CycleResult(ran=("wipe",), skipped_reason="token_rejected")
    assert events == ["wipe"] and api.requests == [] and api.reports == [] and uploader.calls == 0 and inbox.calls == 0
    monitor.put(token_rejected=False)                        # 복구되면 보고만 한다(다시 지우지 않는다)
    assert agent.run_connected_cycle(T.MANUAL).ran == ()
    assert api.reports == [WIPED] and events == ["wipe", "report"] and agent._wipe_pending_value() is None


def test_업로드_일반_예외는_다음_단계로(agent, api, uploader, inbox):
    uploader.error = RuntimeError("이력 DB 오류")
    result = agent.run_connected_cycle({T.MANUAL})
    assert result.ran == ("upload", "sync", "pull") and result.summary is not None and inbox.calls == 1


def test_업로드_시간_초과는_연결이_남아_있으면_그_단계만_실패(agent, api, uploader, inbox):
    """M3: P 영역 업로드가 늘 시간 초과여도 DB 동기화가 굶지 않는다."""
    uploader.error = ServerTimeout("업로드 10초")
    result = agent.run_connected_cycle({T.MANUAL})
    assert result.ran == ("upload", "sync", "pull") and result.skipped_reason is None


def test_업로드_시간_초과_뒤_끊겼으면_멈춘다(agent, api, monitor, uploader, inbox):
    uploader.error = ServerTimeout("업로드 10초")
    uploader.hook = lambda: monitor.put(reachable=False)
    result = agent.run_connected_cycle({T.MANUAL})
    assert result == CycleResult(ran=("upload",), skipped_reason="unreachable") and api.requests == []


@pytest.mark.parametrize("error,reason", [
    (ServerUnreachable("끊김"), "unreachable"),
    (DeviceRejected("사용 중지"), "rejected"),
    (ServerTimeout("10초"), None),
    (RuntimeError("inbox 오류"), None),
])
def test_수신_예외(agent, inbox, error, reason):
    inbox.error = error
    result = agent.run_connected_cycle(T.MANUAL)
    assert result.ran == ("upload", "sync", "pull") and result.summary is not None
    assert result.skipped_reason == reason


def test_단계_사이에_고정이_켜지면_멈춘다(agent, api, view, uploader, inbox):
    uploader.hook = lambda: setattr(view, "locked", True)
    result = agent.run_connected_cycle(T.MANUAL)
    assert result == CycleResult(ran=("upload",), skipped_reason="offline_locked") and api.requests == []


def test_진행_중인_동기화는_끊지_않고_다음_단계에서_멈춘다(agent, api, view, inbox):
    api.on_plan = lambda: setattr(view, "locked", True)
    result = agent.run_connected_cycle(T.MANUAL)
    assert result.summary is not None and len(api.reports) == 1
    assert result.ran == ("upload", "sync") and result.skipped_reason == "offline_locked" and inbox.calls == 0


# ------------------------------------------------------------ 성공 직후 낡은 sync_required(M1)

def test_성공_뒤_settle_동안_sync_required를_무시한다(make, api, monitor, clock):
    agent = make(settle_s=10.0)
    monitor.put(sync_required=True)
    assert agent.run_connected_cycle(T.SYNC_REQUIRED).summary is not None
    clock.t += 9.9
    assert "sync" not in agent.run_connected_cycle(()).ran   # 커밋 직전에 떠난 heartbeat의 낡은 참 값
    clock.t += 0.1
    assert "sync" in agent.run_connected_cycle(()).ran       # 구간 뒤에도 참이면 진짜
    assert len(api.requests) == 2


def test_settle_중에도_트리거와_MANUAL은_돈다(make, api, monitor, clock):
    agent = make()
    agent.run_connected_cycle(T.MANUAL)
    assert "sync" in agent.run_connected_cycle(T.MANUAL).ran


def test_실패한_뒤에는_settle이_없다(make, api, monitor):
    agent = make()
    monitor.put(sync_required=True)
    api.plan_error = ServerApiError(503, None, "점검")
    agent.run_connected_cycle(())
    api.plan_error = None
    assert "sync" in agent.run_connected_cycle(()).ran


def test_성공하면_그_전에_쌓인_SYNC_REQUIRED만_버린다(make, api):
    agent = make()

    def during_sync():
        agent.request(T.SYNC_REQUIRED)
        agent.request(T.MANUAL)

    api.on_plan = during_sync
    agent.run_connected_cycle(T.SYNC_REQUIRED)
    assert agent._triggers == {T.MANUAL}


def test_실패하면_쌓인_SYNC_REQUIRED를_남긴다(make, api):
    agent = make()
    api.plan_error = ServerApiError(503, None, "점검")
    api.on_plan = lambda: agent.request(T.SYNC_REQUIRED)
    agent.run_connected_cycle(T.SYNC_REQUIRED)
    assert agent._triggers == {T.SYNC_REQUIRED}


# ------------------------------------------------------------ 워커(스레드)

@pytest.fixture
def worker(make, uploader, inbox):
    return make(cls=RecordingAgent, uploader=uploader, inbox=inbox, poll_interval_s=100.0)


def test_첫_확인은_기다리지_않고_바로(worker, api):
    worker.start()
    worker.wait_until(lambda: worker.results)   # 첫 연결 동기화
    assert "sync" in worker.results[0].ran and worker._thread.name == "sync-worker" and worker._thread.daemon


def test_주기_중_요청은_즉시_반환하고_끝난_뒤_한_번으로_합쳐_돈다(worker, uploader):
    """M2: 주기 중 들어온 요청은 끝난 뒤 곧바로(poll 100초를 기다리지 않고) 한 번으로 합쳐 돈다."""
    entered, release = threading.Event(), threading.Event()

    def block():
        if not entered.is_set():
            entered.set()
            assert release.wait(WAIT_S)

    uploader.hook = block
    worker.start()
    assert entered.wait(WAIT_S)
    for trigger in (T.RECONNECTED, T.RESULTS_READY, T.MANUAL):
        worker.request(trigger)   # 워커가 막혀 있어도 곧바로 돌아온다
    assert not release.is_set()
    release.set()
    worker.wait_until(lambda: len(worker.cycles) >= 2)
    worker.stop(WAIT_S)
    assert worker.cycles == [frozenset(), frozenset({T.RECONNECTED, T.RESULTS_READY, T.MANUAL})]
    assert worker.results[1].ran == ("upload", "sync", "pull")


def test_리스너는_거짓에서_참_전이만_request한다(worker, monitor, monkeypatch):
    monitor.put(reachable=False)
    worker.start()
    worker.wait_until(lambda: worker.cycles)   # 첫 확인(끊김이라 건너뜀)
    asked: list = []
    monkeypatch.setattr(worker, "request", asked.append)
    monitor.set(reachable=True)
    monitor.set(sync_required=True)
    monitor.set(server_db_version=9)               # 전이가 아님
    monitor.set(wipe_required=True, wipe_seq=1, results_ready=True)
    monitor.set(sync_required=False, wipe_required=False, results_ready=False)   # 참 → 거짓
    monitor.set(device_status=SUSPENDED)
    monitor.set(device_status=ACTIVE)              # 재승인
    monitor.set(reachable=False)
    assert asked == [T.RECONNECTED, T.SYNC_REQUIRED, T.WIPE_REQUIRED, T.RESULTS_READY, T.SYNC_REQUIRED]


def test_wipe_seq만_바뀌어도_삭제를_요청한다(worker, monitor, monkeypatch):
    monitor.put(reachable=False)
    worker.start()
    worker.wait_until(lambda: worker.cycles)
    asked: list = []
    monkeypatch.setattr(worker, "request", asked.append)
    monitor.set(reachable=True, wipe_required=True, wipe_seq=1)
    monitor.set(wipe_seq=1, results_ready=False)       # 번호가 그대로면 다시 요청하지 않는다
    monitor.set(wipe_seq=2)                            # 삭제 도중 재사용 중지
    monitor.set(wipe_required=False, wipe_seq=2)       # 참 → 거짓은 요청하지 않는다
    monitor.set(wipe_required=True)                    # 번호가 그대로여도 거짓 → 참 전이는 요청한다
    monitor.set(wipe_seq=1)                            # 번호가 줄어도(서버 DB 재생성 등) 다른 지시로 본다
    assert asked == [T.RECONNECTED, T.WIPE_REQUIRED, T.WIPE_REQUIRED, T.WIPE_REQUIRED, T.WIPE_REQUIRED]


def test_멈춘_동안_리스너는_아무것도_안_한다(worker, monitor):
    monitor.put(reachable=False)
    worker.start()
    worker.wait_until(lambda: worker.cycles)
    worker.stop(WAIT_S)
    monitor.set(reachable=True, sync_required=True)
    assert worker._triggers == set()


def test_주기_확인이_전이_알림_없이_sync_required를_잡는다(make, uploader, inbox, monitor, clock, api, events):
    worker = make(cls=RecordingAgent, poll_interval_s=0.02)
    finish_first_sync(worker, api, clock, events)
    worker.cycles.clear()
    worker.start()
    worker.wait_until(lambda: worker.periodic_calls >= 1)   # 첫 확인은 할 일 없음
    assert worker.cycles == []
    monitor.put(sync_required=True)                          # 참 → 참(알림 없음)과 같은 상황
    worker.wait_until(lambda: any("sync" in r.ran for r in worker.results[1:]))
    assert api.requests


def test_주기_안의_예외로_워커가_죽지_않는다(worker, api):
    worker.raise_once = RuntimeError("예상하지 못한 오류")
    worker.start()
    worker.wait_until(lambda: worker.cycles)
    worker.request(T.MANUAL)
    worker.wait_until(lambda: worker.results)
    assert "sync" in worker.results[0].ran and worker._thread.is_alive()


def test_가드_안의_예외도_삼킨다(worker, view):
    view.fail = OSError("설정 DB 잠김")
    worker.start()
    worker.wait_until(lambda: worker.cycles)
    worker.request(T.MANUAL)
    worker.wait_until(lambda: worker.results)
    assert worker._thread.is_alive()


def test_stop은_기다리는_워커를_깨워_끝낸다(worker):
    worker.start()
    worker.wait_until(lambda: worker.results)
    thread = worker._thread
    started = time.monotonic()
    worker.stop(WAIT_S)
    assert not thread.is_alive() and worker._thread is None
    assert time.monotonic() - started < WAIT_S / 2   # poll 100초를 기다리지 않았다


def test_start_두_번이면_RuntimeError(worker):
    worker.start()
    with pytest.raises(RuntimeError):
        worker.start()


def test_stop_뒤_start는_리스너와_STARTUP_DAMAGED를_다시_하지_않는다(worker, monitor, switcher):
    switcher._catalog_damaged = True
    worker.start()
    worker.wait_until(lambda: worker.cycles)
    assert worker.cycles[0] == frozenset({T.STARTUP_DAMAGED})
    worker.stop(WAIT_S)
    switcher._catalog_damaged = True   # 고쳐지지 않은 손상이 남아 있어도
    calls = worker.periodic_calls
    worker.start()
    worker.wait_until(lambda: worker.periodic_calls > calls)
    worker.stop(WAIT_S)
    assert len(worker.cycles) == 1 and len(monitor.listeners) == 1


def test_stop_전에_쌓인_요청은_다음_start가_가져간다(worker):
    worker.start()
    worker.wait_until(lambda: worker.results)
    worker.stop(WAIT_S)
    worker.request(T.MANUAL)
    worker.start()
    worker.wait_until(lambda: len(worker.cycles) >= 2)
    assert worker.cycles[1] == frozenset({T.MANUAL})


# ------------------------------------------------------------ 변형 검증 보강(D-21)

def test_wipe_보고가_실패해도_보내지_못한_완료_보고는_버린다(agent, api, monitor, events):
    """지운 단말기의 옛 완료 보고(옛 db_version)가 남았다가 나중에 다시 가면 안 된다."""
    make_pending_report(agent, api, events)
    monitor.put(device_status=SUSPENDED, wipe_required=True, wipe_seq=1)
    api.report_error = ServerUnreachable("끊김")
    assert agent.run_connected_cycle(()) == CycleResult(ran=("wipe",))
    assert not agent.has_pending_report


def test_업로드_뒤_고정이_켜지면_보고_재전송도_하지_않는다(agent, api, view, uploader, events):
    """L4: 보고 재전송 앞에서도 고정을 다시 본다(고정 중에는 서버와 통신하지 않는다)."""
    make_pending_report(agent, api, events)
    uploader.hook = lambda: setattr(view, "locked", True)
    result = agent.run_connected_cycle(T.MANUAL)
    assert result == CycleResult(ran=("upload",), skipped_reason="offline_locked")
    assert "report" not in events and agent.has_pending_report


def test_동기화_뒤_끊기면_결과_수신을_하지_않는다(agent, api, monitor, inbox):
    """L4: 10단계 앞에서도 연결을 다시 본다."""
    api.on_plan = lambda: monitor.put(reachable=False)
    result = agent.run_connected_cycle(T.MANUAL)
    assert result.summary is not None and result.ran == ("upload", "sync")
    assert result.skipped_reason == "unreachable" and inbox.calls == 0


def test_동기화_중_results_ready가_켜지면_같은_주기에_수신한다(agent, api, monitor, inbox, clock, events):
    """10단계는 단계 앞에서 다시 읽은 상태로 판단한다(주기 시작 때의 값이 아니라)."""
    finish_first_sync(agent, api, clock, events)
    api.on_plan = lambda: monitor.put(results_ready=True)
    result = agent.run_connected_cycle(T.SYNC_REQUIRED)
    assert result.ran == ("upload", "sync", "pull") and inbox.calls == 1


@pytest.mark.parametrize("trigger,pulls", [
    (T.RECONNECTED, True), (T.RESULTS_READY, True), (T.MANUAL, True),
    (T.SYNC_REQUIRED, False), (T.STARTUP_DAMAGED, False), (T.WIPE_REQUIRED, False),
])
def test_10단계_트리거표(agent, api, clock, events, inbox, trigger, pulls):
    finish_first_sync(agent, api, clock, events)
    result = agent.run_connected_cycle(trigger)
    assert ("pull" in result.ran) == pulls and inbox.calls == (1 if pulls else 0)


def test_첫_연결_뒤_실패에도_settle이_없다(make, api, monitor, clock, events):
    """실패 뒤에는 settle 구간이 없다. 첫 연결을 끝낸 뒤에 봐야 첫 연결 조건이 sync를 돌려 결과를 가리지 않는다."""
    agent = make()
    finish_first_sync(agent, api, clock, events)
    monitor.put(sync_required=True)
    api.plan_error = ServerApiError(503, None, "점검")
    assert agent.run_connected_cycle(()).error is not None
    api.plan_error = None
    assert "sync" in agent.run_connected_cycle(()).ran


class SwapHookLock:
    """_trigger_lock 대신 쓴다. on_exit가 있으면 다음 잠금 해제 직후 한 번 부른다(swap 직후의 요청 흉내)."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.on_exit = None

    def __enter__(self):
        self.lock.acquire()
        return self

    def __exit__(self, *exc) -> None:
        self.lock.release()
        hook, self.on_exit = self.on_exit, None
        if hook is not None:
            hook()


def test_swap_직후에_들어온_요청도_기다리지_않고_돈다(worker):
    """M2: 신호를 swap 전에 지운다. 뒤에 지우면 swap과 clear 사이의 요청 신호가 사라져 poll(100초)까지 늦는다."""
    lock = SwapHookLock()
    worker._trigger_lock = lock
    worker.start()
    worker.wait_until(lambda: worker.results)   # 첫 연결 동기화
    lock.on_exit = lambda: worker.request(T.RESULTS_READY)
    worker._wake.set()                          # 트리거 없이 깨워 swap 직후에 요청이 들어오게 한다
    worker.wait_until(lambda: frozenset({T.RESULTS_READY}) in worker.cycles)


def test_수신_시간_초과_뒤_끊겼으면_unreachable로_멈춘다(agent, monitor, inbox):
    """M3: 시간 초과 뒤 연결이 끊겼으면 그 단계만의 실패가 아니라 주기 중단이다(마지막 단계라 까닭으로만 드러난다)."""
    inbox.error = ServerTimeout("10초")
    inbox.hook = lambda: monitor.put(reachable=False)
    result = agent.run_connected_cycle(T.MANUAL)
    assert result.ran == ("upload", "sync", "pull") and result.skipped_reason == "unreachable"


def test_멈추지_못한_워커가_있으면_start는_stop_신호를_건드리지_않는다(worker, uploader):
    """L2: 중복 검사를 stop·wake를 지우기 전에 한다. 뒤에 하면 끝나 가던 이전 워커가 stop 신호를 잃고 계속 돈다."""
    entered, release = threading.Event(), threading.Event()

    def block():
        if not entered.is_set():
            entered.set()
            assert release.wait(WAIT_S)

    uploader.hook = block
    worker.start()
    assert entered.wait(WAIT_S)
    thread = worker._thread
    worker.stop(0.01)   # 주기 안에 막혀 있어 끝나지 못한다
    assert thread.is_alive()
    with pytest.raises(RuntimeError):
        worker.start()
    release.set()
    thread.join(WAIT_S)
    assert not thread.is_alive()


def test_리스너_전이_방향을_하나씩(agent, monkeypatch):
    asked: list = []
    monkeypatch.setattr(agent, "request", asked.append)
    base = LinkStatus(reachable=True, device_status=ACTIVE)
    ready = replace(base, results_ready=True)
    agent._on_link_change(base, ready)
    assert asked == [T.RESULTS_READY]
    agent._on_link_change(ready, base)              # 참 → 거짓은 요청하지 않는다
    suspended = replace(base, device_status=SUSPENDED)
    agent._on_link_change(base, suspended)          # ACTIVE → SUSPENDED도 요청하지 않는다
    assert asked == [T.RESULTS_READY]
    agent._on_link_change(suspended, base)          # 재승인
    assert asked == [T.RESULTS_READY, T.SYNC_REQUIRED]


def test_주기_확인_조건을_하나씩(make, api, monitor, clock, events):
    agent = make()
    assert agent._periodic_due()                    # 첫 연결 전
    finish_first_sync(agent, api, clock, events)
    assert not agent._periodic_due()
    for field in ("wipe_required", "results_ready", "sync_required"):
        monitor.put(**{field: True})
        assert agent._periodic_due(), field
        monitor.put(**{field: False})
    make_pending_report(agent, api, events)
    assert agent._periodic_due()                    # 보내지 못한 완료 보고
    assert agent.run_connected_cycle(T.MANUAL).summary is not None
    assert not agent.has_pending_report
    monitor.put(sync_required=True)
    assert not agent._periodic_due()                # settle 동안 낡은 sync_required
    clock.t += 10
    assert agent._periodic_due()


@pytest.mark.parametrize("status", [SUSPENDED, DeviceStatus.PENDING])
def test_ACTIVE가_아니면_첫_연결_동기화를_이유로_주기를_돌지_않는다(make, monitor, status):
    """ISS-171: 가드가 매번 건너뛰는 상태에서 30초마다 주기를 도는 것을 막는다. ACTIVE가 되면 다시 조건이 된다."""
    agent = make()
    monitor.put(device_status=status)
    assert not agent._first_sync_done and not agent._periodic_due()
    monitor.put(device_status=ACTIVE)
    assert agent._periodic_due()


def test_사용_중지여도_삭제_지시는_주기_조건이다(make, monitor):
    agent = make()
    monitor.put(device_status=SUSPENDED, wipe_required=True)
    assert agent._periodic_due()


def test_stop으로_깨어나면_쌓인_트리거로_주기를_돌지_않는다(worker):
    worker.start()
    worker.wait_until(lambda: worker.results)
    n = len(worker.cycles)
    with worker._trigger_lock:
        worker._triggers.add(T.MANUAL)              # 깨우지 않고 쌓기만 한다
    worker.stop(WAIT_S)
    assert len(worker.cycles) == n and worker._triggers == {T.MANUAL}


def test_settle_0은_허용한다(make):
    make(prime=False, settle_s=0)


def test_없는_트리거는_request에서_ValueError(agent):
    with pytest.raises(ValueError):
        agent.request("없는트리거")
    assert agent._triggers == set()


def test_검사하지_않은_손상_None은_STARTUP_DAMAGED가_아니다(worker, switcher):
    switcher._catalog_damaged = None
    worker.start()
    worker.wait_until(lambda: worker.cycles)
    assert worker.cycles[0] == frozenset()


def test_백오프_중에도_결과_수신은_한다(agent, api, inbox):
    for _ in range(3):
        fail_auto(agent, api)
    inbox.calls = 0
    result = agent.run_connected_cycle({T.SYNC_REQUIRED, T.RESULTS_READY})
    assert result.skipped_reason == "backoff" and result.ran[-1] == "pull" and inbox.calls == 1


def test_동기화가_겹치면_RuntimeError를_그대로_올린다(agent):
    agent._busy.acquire()
    try:
        with pytest.raises(RuntimeError):
            agent.run_connected_cycle(T.MANUAL)
    finally:
        agent._busy.release()


def test_고쳐지지_않은_손상_뒤에도_settle_동안_sync_required를_무시한다(make, api, switcher, store, monitor):
    agent = make()
    api.plan = full_plan(ent(1), version=7)
    switcher.after_commit = lambda: setattr(store, "count_fail", True)
    monitor.put(sync_required=True)
    assert agent.run_connected_cycle(T.MANUAL).summary.integrity_damaged_after is True
    assert "sync" not in agent.run_connected_cycle(()).ran


# ------------------------------------------------------------ 전체 삭제 지시 보존(ISS-173)

def pending_seq(connect) -> str | None:
    """device_settings에 저장된 삭제 대기 번호(문자열). 없으면 None."""
    with connect() as conn:
        row = conn.execute("SELECT value FROM device_settings WHERE key = 'wipe_pending_seq'").fetchone()
    return None if row is None else row[0]


def test_삭제_지시를_알리면_그_자리에서_번호를_저장한다(agent, monitor, connect):
    old = monitor.link
    monitor.put(device_status=SUSPENDED, wipe_required=True, wipe_seq=4)
    agent._on_link_change(old, monitor.link)
    assert pending_seq(connect) == "4"


def test_삭제_대기는_wipe_all이_지우는_설정에_들지_않아_삭제_뒤에도_남는다(agent, api, monitor, connect, view):
    monitor.put(device_status=SUSPENDED, wipe_required=True, wipe_seq=2)
    view.locked = True                                     # 보고는 미뤄지므로 저장값이 wipe_all 뒤에도 남아야 한다
    agent.run_connected_cycle(())
    assert rows(connect) == [] and pending_seq(connect) == "2"


def test_wipe_all이_실패한_뒤_연결이_끊겨도_다음_주기에_다시_지운다(agent, api, monitor, switcher, connect, events):
    monitor.put(device_status=SUSPENDED, wipe_required=True, wipe_seq=3)
    switcher.fail["wipe"] = RuntimeError("drop 실패")
    assert agent.run_connected_cycle(()).skipped_reason == "wipe_failed"
    # 연결이 끊기면 LinkStatus가 지시를 잊는다(wipe_required=False, wipe_seq=0)
    monitor.put(reachable=False, wipe_required=False, wipe_seq=0)
    switcher.fail.clear()
    result = agent.run_connected_cycle(())
    assert result == CycleResult(ran=("wipe",), skipped_reason="unreachable")
    assert rows(connect) == [] and api.reports == [] and pending_seq(connect) == "3"
    monitor.put(reachable=True)                            # 재연결: 다시 지우지 않고 보고만
    result = agent.run_connected_cycle(())
    assert result.ran == () and api.reports == [wiped(3)]
    assert pending_seq(connect) is None


def test_토큰을_잃어도_저장된_지시를_지운다(agent, api, monitor, connect):
    monitor.put(device_status=SUSPENDED, wipe_required=True, wipe_seq=1)
    agent._track_wipe_pending(monitor.link)
    monitor.put(wipe_required=False, wipe_seq=0, token_rejected=True)
    result = agent.run_connected_cycle(())
    assert result == CycleResult(ran=("wipe",), skipped_reason="token_rejected")
    assert rows(connect) == [] and pending_seq(connect) == "1" and api.reports == []


def test_재시작해도_삭제_대기가_남아_지운다(make, connect, monitor, view, api):
    first = make()
    monitor.put(device_status=SUSPENDED, wipe_required=True, wipe_seq=6)
    first._track_wipe_pending(monitor.link)               # 알림이 한 일. 그 뒤 프로세스가 죽는다
    monitor.put(wipe_required=False, wipe_seq=0, reachable=False)
    second = make(prime=False)                            # 새 프로세스: 메모리 사본·지운 번호 표시가 없다
    assert second._periodic_due() is True
    monitor.put(reachable=True)
    result = second.run_connected_cycle(())
    assert result.ran == ("wipe",) and api.reports == [wiped(6)]
    assert rows(connect) == [] and pending_seq(connect) is None


def test_재승인되어도_서버가_지시를_유지하면_지운다(agent, api, monitor, connect):
    """서버는 재승인해도 wipe_required를 거두지 않는다(삭제 완료 보고를 받아야 거둔다). 그대로 지우고 보고한다."""
    monitor.put(device_status=SUSPENDED, wipe_required=True, wipe_seq=2)
    agent._track_wipe_pending(monitor.link)
    monitor.put(device_status=ACTIVE)                      # 재승인. wipe_required는 그대로 참
    result = agent.run_connected_cycle(())
    assert result.ran == ("wipe",) and rows(connect) == []
    assert api.reports == [wiped(2)] and pending_seq(connect) is None


@pytest.mark.parametrize("changes", [
    {},                                            # 서버가 완료를 이미 기록했으나 응답을 잃어 단말기는 모르는 경우
    {"reachable": False},                          # 끊겼을 때의 거짓 값
    {"token_rejected": True},                      # 서버의 최신 값을 모른다
    {"device_status": SUSPENDED},
])
def test_link가_지시를_알리지_않아도_저장된_지시는_버리지_않는다(agent, monitor, connect, changes):
    """낡은 link(워커가 읽은 뒤 알림이 새 지시를 저장한 경우)나 끊김 값으로 저장된 지시를 지우면 ISS-173이 다시 생긴다."""
    monitor.put(device_status=SUSPENDED, wipe_required=True, wipe_seq=2)
    agent._track_wipe_pending(monitor.link)
    monitor.put(**{"device_status": ACTIVE, "wipe_required": False, "wipe_seq": 0, **changes})
    assert agent._track_wipe_pending(monitor.link) == 2
    assert pending_seq(connect) == "2"


def test_ACTIVE이고_지시가_없는데_저장값이_남았으면_보고만_다시_하고_지운다(agent, api, monitor, connect):
    """서버는 완료를 기록했는데 응답이 유실돼 저장값이 남은 경우. 서버는 낡은·중복 보고를 무시(204)하고 저장값이 지워진다."""
    monitor.put(device_status=SUSPENDED, wipe_required=True, wipe_seq=2)
    agent._track_wipe_pending(monitor.link)
    monitor.put(device_status=ACTIVE, wipe_required=False, wipe_seq=0)
    result = agent.run_connected_cycle(())
    assert result.ran == ("wipe",) and api.reports == [wiped(2)] and pending_seq(connect) is None
    assert agent.run_connected_cycle(()).ran != ("wipe",)   # 끝났으면 다시 지우지 않는다


def test_PENDING이면_저장된_지시를_처리하지_않고_승인된_뒤_지운다(agent, api, monitor, connect):
    monitor.put(device_status=SUSPENDED, wipe_required=True, wipe_seq=1)
    agent._track_wipe_pending(monitor.link)
    monitor.put(device_status=PENDING, wipe_required=False, wipe_seq=0)   # 서버 DB 초기화 뒤 재등록
    assert agent.run_connected_cycle(()) == CycleResult(skipped_reason="pending")
    assert rows(connect) != [] and pending_seq(connect) == "1"
    monitor.put(device_status=ACTIVE)                      # 승인
    assert agent.run_connected_cycle(()).ran == ("wipe",)
    assert rows(connect) == [] and api.reports == [WIPED] and pending_seq(connect) is None


def test_번호가_바뀐_재중지는_새_지시로_본다(agent, api, monitor, connect):
    monitor.put(device_status=SUSPENDED, wipe_required=True, wipe_seq=1)
    agent.run_connected_cycle(())
    assert api.reports == [WIPED]
    monitor.put(wipe_seq=2)                                # 재승인 뒤 다시 중지, 서버가 번호를 올림
    agent.run_connected_cycle(())
    assert api.reports == [WIPED, wiped(2)] and pending_seq(connect) is None


def test_낡은_번호를_보고하는_사이_온_새_지시는_지우지_않는다(agent, api, monitor, connect):
    monitor.put(device_status=SUSPENDED, wipe_required=True, wipe_seq=1)
    original = api.report_sync_complete

    def report_then_new_instruction(request):
        original(request)
        agent._track_wipe_pending(replace(monitor.link, wipe_seq=2))   # 보고 중 알림이 새 지시를 저장

    api.report_sync_complete = report_then_new_instruction
    agent.run_connected_cycle(())
    assert api.reports == [WIPED] and pending_seq(connect) == "2"


def test_보고가_실패하면_서버의_다음_지시를_기다리지_않고_다시_보고한다(agent, api, monitor, connect, events):
    monitor.put(device_status=SUSPENDED, wipe_required=True, wipe_seq=1)
    api.report_error = ServerUnreachable("끊김")
    agent.run_connected_cycle(())
    monitor.put(wipe_required=False, wipe_seq=0)           # 서버 지시가 LinkStatus에서 사라졌다
    assert agent._periodic_due()                           # 저장된 지시가 주기를 깨운다
    api.report_error = None
    result = agent.run_connected_cycle(())
    assert result.ran == () and api.reports == [WIPED] and pending_seq(connect) is None
    assert events.count("wipe") == 1                       # 지운 것을 다시 지우지 않는다


def test_번호_없는_지시는_지우기만_하고_대기를_끝낸다(agent, api, monitor, connect):
    monitor.put(device_status=SUSPENDED, wipe_required=True, wipe_seq=0)
    agent.run_connected_cycle(())
    assert rows(connect) == [] and api.reports == [] and pending_seq(connect) is None


def test_저장값이_깨졌으면_번호_없는_지시로_보고_지운다(agent, api, monitor, connect):
    with connect() as conn:
        conn.execute("INSERT INTO device_settings (key, value) VALUES ('wipe_pending_seq', 'abc')")
    monitor.put(device_status=SUSPENDED)
    result = agent.run_connected_cycle(())
    assert result.ran == ("wipe",) and rows(connect) == [] and pending_seq(connect) is None
    assert api.reports == []


def test_지우고_보고만_남은_채_보고할_수_없으면_주기를_깨우지_않는다(agent, api, monitor, view):
    monitor.put(device_status=SUSPENDED, wipe_required=True, wipe_seq=1)
    view.locked = True
    agent.run_connected_cycle(())
    monitor.put(wipe_required=False, wipe_seq=0, reachable=False)
    assert agent._periodic_due() is False                  # 30초마다 깨봐야 할 일이 없다
    monitor.put(reachable=True)
    assert agent._periodic_due() is True                   # 보고할 수 있게 되면 깬다


def test_저장하지_못해도_알림은_이어지고_다음_주기에_다시_저장한다(agent, api, monitor, connect, caplog):
    old = monitor.link
    monitor.put(device_status=SUSPENDED, wipe_required=True, wipe_seq=1)
    original = agent._store_wipe_pending

    def broken(*args):
        raise RuntimeError("DB 잠김")

    agent._store_wipe_pending = broken
    agent._on_link_change(old, monitor.link)               # 예외 없이 끝난다
    assert pending_seq(connect) is None and "저장하지 못했습니다" in caplog.text
    agent._store_wipe_pending = original
    agent.run_connected_cycle(())                          # 주기 시작에서 다시 저장하고 지운다
    assert rows(connect) == [] and api.reports == [WIPED]


def test_알림에서의_저장은_알림용_연결을_쓰고_워커_경로는_기존_연결을_쓴다(make, monitor, connect):
    """알림은 ConnectionMonitor의 잠금을 쥔 채 불리므로 짧은 대기 연결(link_connect)로 저장한다."""
    used: list[str] = []

    def tagged(name):
        def _connect():
            used.append(name)
            return connect()
        return _connect

    agent = make(link_connect=tagged("link"))
    agent._connect = tagged("main")
    old = monitor.link
    monitor.put(device_status=SUSPENDED, wipe_required=True, wipe_seq=4)
    agent._on_link_change(old, monitor.link)
    assert pending_seq(connect) == "4" and set(used) == {"link"}
    used.clear()
    monitor.put(wipe_seq=5)
    agent._track_wipe_pending(monitor.link)                # 워커 경로
    assert pending_seq(connect) == "5" and set(used) == {"main"}


def test_삭제_지시가_없는_알림은_저장값_잠금을_기다리지_않는다(agent, monitor):
    old = monitor.link
    monitor.put(reachable=False)                           # 끊김·오프라인 고정 같은 지시와 무관한 알림
    agent._wipe_lock.acquire()                             # 워커가 잠금을 쥐고 있어도
    notified = threading.Thread(target=agent._on_link_change, args=(old, monitor.link), daemon=True)
    try:
        notified.start()
        notified.join(1.0)                                 # 기본 잠금 대기(2초)를 기다리지 않고 바로 돌아온다
        assert not notified.is_alive()
    finally:
        agent._wipe_lock.release()
        notified.join(3.0)


def test_알림에서_저장_잠금을_못_잡으면_기다리지_않고_건너뛰고_다음_주기에_저장한다(
    agent, api, monitor, connect, caplog, monkeypatch
):
    from ondevice_rag.device.sync import device_sync_agent

    monkeypatch.setattr(device_sync_agent, "LINK_LOCK_WAIT_S", 0.05)
    old = monitor.link
    monitor.put(device_status=SUSPENDED, wipe_required=True, wipe_seq=1)
    agent._wipe_lock.acquire()                             # 워커가 저장값 잠금을 쥔 채 DB를 기다리는 상황
    notified = threading.Thread(target=agent._on_link_change, args=(old, monitor.link), daemon=True)
    try:
        notified.start()
        notified.join(1.0)                                 # 잠금 대기(여기서는 0.05초)보다 충분히 길고 상수 2초보다는 짧다
        assert not notified.is_alive()
    finally:
        agent._wipe_lock.release()
        notified.join(2.0)
    assert pending_seq(connect) is None and "건너뜁니다" in caplog.text
    agent.run_connected_cycle(())                          # 주기 시작에서 저장하고 지운다
    assert rows(connect) == [] and api.reports == [WIPED]


# ------------------------------------------------------------ 실행 중 새로 생긴 손상(ISS-111)

INTERVAL = 100.0


def scripted_integrity(switcher, results):
    """check_integrity가 results를 차례로 돌려주게 한다(실제 검사처럼 catalog_damaged도 갱신). 호출 목록을 돌려준다."""
    calls = []
    queue = list(results)

    def check():
        calls.append(1)
        value = queue.pop(0)
        if isinstance(value, BaseException):
            raise value
        switcher._catalog_damaged = value
        return value

    switcher.check_integrity = check
    return calls


def armed(make, clock, **kwargs):
    """start()가 정하는 첫 확인 시각을 같은 식으로 정한 에이전트(스레드는 띄우지 않는다)."""
    kwargs.setdefault("integrity_check_interval_s", INTERVAL)
    agent = make(**kwargs)
    agent._next_integrity_at = clock() + INTERVAL
    return agent


@pytest.mark.parametrize("bad", [0, -1, float("inf"), float("nan"), True, "3600"])
def test_integrity_check_interval이_잘못되면_ValueError(make, bad):
    with pytest.raises(ValueError):
        make(prime=False, integrity_check_interval_s=bad)


def test_integrity_check_interval이_None이면_확인하지_않는다(make, switcher, clock):
    agent = make(integrity_check_interval_s=None)
    calls = scripted_integrity(switcher, [True])
    agent.start()
    try:
        clock.t += 10_000
        agent._maybe_check_integrity()
    finally:
        agent.stop(WAIT_S)
    assert calls == [] and agent._next_integrity_at is None


def test_간격_전에는_확인하지_않고_간격_뒤에는_확인하고_다음_시각을_정한다(make, switcher, clock):
    agent = armed(make, clock)
    calls = scripted_integrity(switcher, [False, False])
    clock.t += INTERVAL - 1
    agent._maybe_check_integrity()
    assert calls == []
    clock.t += 1
    agent._maybe_check_integrity()
    assert len(calls) == 1 and agent._next_integrity_at == clock() + INTERVAL
    agent._maybe_check_integrity()                           # 방금 했으므로 다시 하지 않는다
    assert len(calls) == 1


def test_start는_한_간격_뒤를_첫_확인으로_정한다(make, clock):
    agent = make(integrity_check_interval_s=INTERVAL)
    agent.start()
    try:
        assert agent._next_integrity_at == clock() + INTERVAL
    finally:
        agent.stop(WAIT_S)


@pytest.mark.parametrize("before, results, pending", [
    (False, [True], True),          # 정상 → 손상: 새로 생긴 손상
    (None, [True], True),           # 검사 결과가 없었다(wipe_all 뒤): 새로 본 손상
    (True, [True], False),          # 이미 손상이던 것(전체 재동기화로도 안 고쳐짐): 다시 세우지 않는다
    (False, [False], False),
    (True, [False], False),
])
def test_정상에서_손상으로_바뀐_순간에만_표지를_세운다(make, switcher, clock, before, results, pending):
    agent = armed(make, clock)
    scripted_integrity(switcher, results)
    switcher._catalog_damaged = before
    clock.t += INTERVAL
    agent._maybe_check_integrity()
    assert agent._damage_pending is pending


def test_표지가_서면_트리거_없이도_주기가_돌고_계획_요청에_손상을_싣고_표지를_내린다(make, switcher, api, clock, events):
    agent = armed(make, clock)
    finish_first_sync(agent, api, clock, events)
    switcher._catalog_damaged = False
    scripted_integrity(switcher, [True])
    api.plan = full_plan(ent(1), version=5)
    assert agent._periodic_due() is False                    # 평소에는 할 일이 없다
    clock.t += INTERVAL
    agent._maybe_check_integrity()
    assert agent._damage_pending is True and agent._periodic_due() is True
    result = agent.run_connected_cycle(())
    assert "sync" in result.ran
    assert api.requests[-1].catalog_damaged is True
    assert agent._damage_pending is False


def test_계획_요청이_실패하면_표지가_남아_다음_주기에_다시_보낸다(make, switcher, api, clock, events):
    agent = armed(make, clock)
    finish_first_sync(agent, api, clock, events)
    switcher._catalog_damaged = False
    scripted_integrity(switcher, [True])
    clock.t += INTERVAL
    agent._maybe_check_integrity()
    api.plan_error = ServerUnreachable("끊김")
    agent.run_connected_cycle(())
    assert agent._damage_pending is True
    api.plan_error = None
    api.plan = full_plan(ent(1), version=5)
    clock.t += 1000                                          # 백오프를 지난다
    agent.run_connected_cycle(())
    assert agent._damage_pending is False


def test_연결이_끊겨_주기를_건너뛰어도_표지가_남고_재연결_뒤_동기화한다(make, switcher, api, monitor, clock, events):
    agent = armed(make, clock)
    finish_first_sync(agent, api, clock, events)
    switcher._catalog_damaged = False
    scripted_integrity(switcher, [True])
    api.plan = full_plan(ent(1), version=5)
    monitor.put(reachable=False)
    clock.t += INTERVAL
    agent._maybe_check_integrity()                           # 확인은 가드와 무관하게 한다
    assert agent._damage_pending is True
    assert agent.run_connected_cycle({T.RECONNECTED}).skipped_reason == "unreachable" and agent._damage_pending is True
    monitor.put(reachable=True)
    result = agent.run_connected_cycle({T.RECONNECTED})      # RECONNECTED만으로는 4~9단계가 안 돈다. 표지가 돌게 한다
    assert "sync" in result.ran and api.requests[-1].catalog_damaged is True and agent._damage_pending is False


@pytest.mark.parametrize("change", [{"device_status": SUSPENDED}, {"reachable": False}])
def test_사용_중지_끊김에서도_확인은_하되_동기화는_가드가_막는다(make, switcher, api, monitor, clock, events, change):
    agent = armed(make, clock)
    finish_first_sync(agent, api, clock, events)
    switcher._catalog_damaged = False
    calls = scripted_integrity(switcher, [True])
    monitor.put(**change)
    clock.t += INTERVAL
    agent._maybe_check_integrity()
    result = agent.run_connected_cycle(())
    assert len(calls) == 1 and agent._damage_pending is True and "sync" not in result.ran


def test_오프라인_고정에서도_확인은_한다(make, switcher, api, view, clock, events):
    agent = armed(make, clock)
    finish_first_sync(agent, api, clock, events)
    switcher._catalog_damaged = False
    scripted_integrity(switcher, [True])
    view.locked = True
    clock.t += INTERVAL
    agent._maybe_check_integrity()
    assert agent._damage_pending is True
    assert "sync" not in agent.run_connected_cycle(()).ran


def test_백오프_중에는_주기가_돌지_않고_4_9단계를_건너뛰며_MANUAL은_실행한다(make, switcher, api, clock, events):
    agent = armed(make, clock)
    finish_first_sync(agent, api, clock, events)
    switcher._catalog_damaged = False
    scripted_integrity(switcher, [True])
    api.plan = full_plan(ent(1), version=5)
    clock.t += INTERVAL
    agent._maybe_check_integrity()
    agent._next_auto_at = clock() + 500                      # 백오프 중
    assert agent._periodic_due() is False
    assert agent.run_connected_cycle(()).skipped_reason == "backoff"
    assert agent._damage_pending is True
    assert "sync" in agent.run_connected_cycle({T.MANUAL}).ran


def test_check_integrity가_예외를_내도_삼키고_다음_시각을_정한다(make, switcher, clock, caplog):
    agent = armed(make, clock)
    calls = scripted_integrity(switcher, [RuntimeError("chroma 오류"), False])
    clock.t += INTERVAL
    agent._maybe_check_integrity()
    assert len(calls) == 1 and agent._damage_pending is False and agent._next_integrity_at == clock() + INTERVAL
    assert "주기 무결성 검사에 실패" in caplog.text


def test_멈춘_뒤에는_확인하지_않는다(make, switcher, clock):
    agent = armed(make, clock)
    calls = scripted_integrity(switcher, [True])
    agent._stop.set()
    clock.t += INTERVAL
    agent._maybe_check_integrity()
    assert calls == [] and agent._damage_pending is False


def test_고쳐지지_않는_손상은_표지를_다시_세우지_않아_전체_재동기화가_반복되지_않는다(make, switcher, api, clock, events):
    agent = armed(make, clock)
    finish_first_sync(agent, api, clock, events)
    switcher._catalog_damaged = False
    scripted_integrity(switcher, [True, True, True])
    api.plan = full_plan(ent(1), version=5)
    clock.t += INTERVAL
    agent._maybe_check_integrity()                           # 새로 생긴 손상
    agent.run_connected_cycle(())
    assert agent._damage_pending is False
    syncs = len([e for e in events if e == "plan"])
    for _ in range(2):
        clock.t += INTERVAL
        agent._maybe_check_integrity()                       # 여전히 손상(True → True)
        assert agent._damage_pending is False
        agent.run_connected_cycle(())
    assert len([e for e in events if e == "plan"]) == syncs


def test_워커가_간격이_지나면_확인해_트리거_없이_동기화한다(make, switcher, api, clock, events):
    agent = make(cls=RecordingAgent, integrity_check_interval_s=INTERVAL, poll_interval_s=0.01)
    finish_first_sync(agent, api, clock, events)
    switcher._catalog_damaged = False
    scripted_integrity(switcher, [True])
    api.plan = full_plan(ent(1), version=5)
    base = len(agent.results)                                # finish_first_sync가 직접 돈 주기는 뺀다
    agent.start()
    try:
        agent.wait_until(lambda: agent.periodic_calls >= 1)  # 워커의 첫 반복(아직 간격 전이라 할 일 없음)
        assert len(agent.results) == base and agent._damage_pending is False
        clock.t += INTERVAL + 1
        agent.wait_until(lambda: len(agent.results) > base and "sync" in agent.results[-1].ran)
    finally:
        agent.stop(WAIT_S)
    assert api.requests[-1].catalog_damaged is True
