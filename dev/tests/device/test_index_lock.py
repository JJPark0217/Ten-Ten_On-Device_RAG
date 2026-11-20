"""IndexLock 테스트 (D-31). 스레드 순서는 Event/Barrier와 관찰용 속성(readers, writers_waiting) 폴링으로 맞추고,
"아직 막혀 있다"는 확인에만 짧은 시간 대기(wait(0.1) 등)를 쓴다. 모든 대기에 제한 시간을 둬서
교착이면 멈추지 않고 실패한다."""
from __future__ import annotations

import random
import threading
import time

import pytest

from ondevice_rag.device.sync.index_lock import IndexLock, IndexLockCancelled, IndexLockError

T = 5.0  # 모든 대기의 제한 시간(초)


def wait_until(pred, timeout: float = T) -> bool:
    """조건이 참이 될 때까지 짧게 폴링한다(내부 상태 관찰용). 시간 안에 안 되면 False."""
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.001)
    return pred()


def bounded(fn):
    """테스트 본문을 별도 스레드에서 돌리고 T초 안에 안 끝나면 실패시킨다(잘못된 사용이 조용히 교착하는 구현 방지).
    잠금 상태가 스레드별이므로 본문 전체를 한 스레드에서 실행한다."""
    import functools

    @functools.wraps(fn)
    def wrapper(lock):
        box: list[BaseException] = []

        def body():
            try:
                fn(lock)
            except BaseException as e:  # noqa: BLE001
                box.append(e)

        t = threading.Thread(target=body, daemon=True)
        t.start()
        t.join(T)
        assert not t.is_alive(), "교착 의심: 잘못된 사용이 예외 없이 멈춤"
        if box:
            raise box[0]

    return wrapper


class Runner:
    """스레드를 띄우고, 끝날 때 join(timeout)과 예외 수집을 한다."""

    def __init__(self) -> None:
        self.threads: list[threading.Thread] = []
        self.errors: list[BaseException] = []

    def start(self, fn, *args) -> threading.Thread:
        def run():
            try:
                fn(*args)
            except BaseException as e:  # noqa: BLE001
                self.errors.append(e)

        t = threading.Thread(target=run, daemon=True)
        t.start()
        self.threads.append(t)
        return t

    def join_all(self) -> None:
        for t in self.threads:
            t.join(T)
            assert not t.is_alive(), "스레드가 끝나지 않음(교착 의심)"
        assert not self.errors, self.errors


@pytest.fixture
def lock() -> IndexLock:
    return IndexLock()


@pytest.fixture
def run() -> Runner:
    r = Runner()
    yield r
    # 테스트 실패 시에도 남은 스레드가 영원히 멈추지 않도록 daemon이다.


def test_여러_읽기가_동시에_잡힌다(lock, run):
    n = 5
    barrier = threading.Barrier(n, timeout=T)  # 전원이 동시에 읽기 잠금 안에 있어야 통과

    def reader():
        with lock.reading():
            barrier.wait()

    for _ in range(n):
        run.start(reader)
    run.join_all()


def test_쓰기는_진행_중인_읽기가_끝나야_얻는다(lock, run):
    in_read, release, got_write = threading.Event(), threading.Event(), threading.Event()

    def reader():
        with lock.reading():
            in_read.set()
            assert release.wait(T)

    def writer():
        with lock.writing():
            got_write.set()

    run.start(reader)
    assert in_read.wait(T)
    run.start(writer)
    assert wait_until(lambda: lock.writers_waiting == 1)
    assert not got_write.is_set()
    release.set()
    assert got_write.wait(T)
    run.join_all()


def test_쓰기_중_읽기는_대기한다(lock, run):
    in_write, release, got_read = threading.Event(), threading.Event(), threading.Event()

    def writer():
        with lock.writing():
            in_write.set()
            assert release.wait(T)

    def reader():
        with lock.reading():
            got_read.set()

    run.start(writer)
    assert in_write.wait(T)
    run.start(reader)
    assert not got_read.wait(0.1)
    release.set()
    assert got_read.wait(T)
    run.join_all()


def test_쓰기_대기_중_새_읽기는_쓰기_뒤로_밀린다(lock, run):
    in_read, release_r1 = threading.Event(), threading.Event()
    order: list[str] = []
    order_lock = threading.Lock()
    release_w = threading.Event()

    def r1():
        with lock.reading():
            in_read.set()
            assert release_r1.wait(T)

    def writer():
        with lock.writing():
            with order_lock:
                order.append("w")
            assert release_w.wait(T)

    def r2():
        with lock.reading():
            with order_lock:
                order.append("r2")

    run.start(r1)
    assert in_read.wait(T)
    run.start(writer)
    assert wait_until(lambda: lock.writers_waiting == 1)
    t2 = run.start(r2)
    # r2는 r1이 읽기 중이어도 쓰기 대기 때문에 들어가지 못한다.
    t2.join(0.1)
    assert t2.is_alive() and order == []
    release_r1.set()
    assert wait_until(lambda: order == ["w"])
    release_w.set()
    run.join_all()
    assert order == ["w", "r2"]


def test_쓰기끼리_상호_배제(lock, run):
    in_w1, release, got_w2 = threading.Event(), threading.Event(), threading.Event()

    def w1():
        with lock.writing():
            in_w1.set()
            assert release.wait(T)

    def w2():
        with lock.writing():
            got_w2.set()

    run.start(w1)
    assert in_w1.wait(T)
    run.start(w2)
    assert not got_w2.wait(0.1)
    release.set()
    assert got_w2.wait(T)
    run.join_all()


def test_읽기_예외_시_잠금이_풀린다(lock, run):
    with pytest.raises(ValueError):
        with lock.reading():
            raise ValueError("x")
    assert lock.readers == 0
    with lock.writing(timeout=T):  # 읽기가 남아 있으면 TimeoutError
        pass


def test_쓰기_예외_시_잠금이_풀린다(lock, run):
    with pytest.raises(ValueError):
        with lock.writing():
            raise ValueError("x")
    assert lock.writer_active is False
    with lock.reading():
        pass
    with lock.writing(timeout=T):
        pass


@bounded
def test_읽기_재진입은_예외이고_이후_정상(lock):
    with lock.reading():
        with pytest.raises(IndexLockError, match="재진입"):
            with lock.reading():
                pytest.fail("들어가면 안 됨")
        assert lock.readers == 1  # 바깥 읽기는 그대로
    assert lock.readers == 0
    with lock.writing(timeout=T):
        pass


@bounded
def test_읽기_중_쓰기_업그레이드는_예외이고_이후_정상(lock):
    with lock.reading():
        with pytest.raises(IndexLockError, match="업그레이드"):
            with lock.writing():
                pytest.fail("들어가면 안 됨")
        assert lock.writers_waiting == 0
    with lock.writing(timeout=T):
        pass


@bounded
def test_쓰기_중_읽기_쓰기_요청은_예외이고_이후_정상(lock):
    with lock.writing():
        with pytest.raises(IndexLockError, match="쓰기 잠금을 쥔 채 읽기"):
            with lock.reading():
                pytest.fail("들어가면 안 됨")
        with pytest.raises(IndexLockError, match="쓰기 잠금을 쥔 채 쓰기"):
            with lock.writing():
                pytest.fail("들어가면 안 됨")
        assert lock.writer_active is True
    assert lock.writer_active is False
    with lock.reading():
        pass
    with lock.writing(timeout=T):
        pass


def test_IndexLockError는_RuntimeError(lock):
    assert issubclass(IndexLockError, RuntimeError)


def test_스레드별_상태라_다른_스레드의_읽기는_영향_없다(lock, run):
    both = threading.Barrier(2, timeout=T)

    def reader():
        with lock.reading():
            both.wait()

    with lock.reading():
        run.start(reader)  # 다른 스레드는 재진입이 아니다
        both.wait()
    run.join_all()


def test_writing_timeout은_TimeoutError이고_이후_읽기_쓰기_정상(lock, run):
    in_read, release = threading.Event(), threading.Event()

    def reader():
        with lock.reading():
            in_read.set()
            assert release.wait(T)

    run.start(reader)
    assert in_read.wait(T)
    with pytest.raises(TimeoutError):
        with lock.writing(timeout=0.05):
            pytest.fail("얻으면 안 됨")
    # 대기 표시가 정리되어, 새 읽기가 막히지 않는다(읽기 잠금은 아직 reader가 쥔 상태).
    assert lock.writers_waiting == 0
    got = threading.Event()

    def reader2():
        with lock.reading():
            got.set()

    run.start(reader2)
    assert got.wait(T)
    release.set()
    run.join_all()
    with lock.writing(timeout=T):
        pass


def test_timeout으로_실패한_쓰기_때문에_막혀_있던_읽기가_풀린다(lock, run):
    """쓰기가 대기 표시를 올려 둔 동안 막힌 읽기는, 쓰기가 포기하면 깨어나야 한다(notify)."""
    in_read, release = threading.Event(), threading.Event()
    reader2_done = threading.Event()
    writer_waiting = threading.Event()

    def r1():
        with lock.reading():
            in_read.set()
            assert release.wait(T)

    def w():
        writer_waiting.set()
        with pytest.raises(TimeoutError):
            with lock.writing(timeout=0.3):
                pass

    def r2():
        with lock.reading():
            reader2_done.set()

    run.start(r1)
    assert in_read.wait(T)
    run.start(w)
    assert writer_waiting.wait(T)
    assert wait_until(lambda: lock.writers_waiting == 1)
    run.start(r2)  # 쓰기 대기 때문에 막힘
    assert reader2_done.wait(T)  # 쓰기가 포기하면 r1이 계속 읽기 중이어도 진행
    release.set()
    run.join_all()


def test_timeout_0은_즉시_실패_또는_성공(lock):
    with lock.writing(timeout=0):
        pass
    with lock.reading():
        pass
    # 쓰기 중 다른 스레드에서 timeout=0
    errs: list[BaseException] = []
    with lock.writing():
        def other():
            try:
                with lock.writing(timeout=0):
                    pass
            except BaseException as e:  # noqa: BLE001
                errs.append(e)

        t = threading.Thread(target=other, daemon=True)
        t.start()
        t.join(T)
        assert not t.is_alive()
    assert len(errs) == 1 and isinstance(errs[0], TimeoutError)


def test_읽기가_이미_끝난_뒤_쓰기는_바로_얻는다(lock):
    with lock.reading():
        pass
    with lock.writing(timeout=T):
        pass
    with lock.reading():
        pass


@pytest.mark.parametrize("round_", range(5))
def test_스트레스_불변식(round_):
    lock = IndexLock()
    n_threads, iters = 40, 60
    state_lock = threading.Lock()
    readers = 0
    writers = 0
    violations: list[str] = []
    start = threading.Barrier(n_threads, timeout=T)
    errors: list[BaseException] = []

    def worker(seed: int):
        nonlocal readers, writers
        rnd = random.Random(seed * 1000 + round_)
        try:
            start.wait()
            for _ in range(iters):
                if rnd.random() < 0.2:
                    with lock.writing(timeout=30):
                        with state_lock:
                            writers += 1
                            if readers != 0 or writers != 1:
                                violations.append(f"write r={readers} w={writers}")
                        time.sleep(0)  # 양보
                        with state_lock:
                            if readers != 0 or writers != 1:
                                violations.append(f"write-end r={readers} w={writers}")
                            writers -= 1
                else:
                    with lock.reading():
                        with state_lock:
                            readers += 1
                            if writers != 0:
                                violations.append(f"read w={writers}")
                        time.sleep(0)
                        with state_lock:
                            if writers != 0:
                                violations.append(f"read-end w={writers}")
                            readers -= 1
        except BaseException as e:  # noqa: BLE001
            errors.append(e)

    threads = [threading.Thread(target=worker, args=(i,), daemon=True) for i in range(n_threads)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
        assert not t.is_alive(), "교착 의심"
    assert not errors, errors
    assert not violations, violations[:5]
    assert lock.readers == 0 and not lock.writer_active and lock.writers_waiting == 0


def test_마지막_읽기가_끝나면_막힌_읽기와_대기_쓰기를_모두_깨운다(lock, run):
    """notify_all 대신 notify면 교착하는 순서(독립 검증에서 찾음): 막힌 읽기 하나만 깨우면 그 읽기는 대기 중 쓰기
    때문에 다시 잠들고, 쓰기는 깨지 못해 둘 다 영원히 기다린다."""
    hold = threading.Event()
    reader_a_in = threading.Event()
    done: list[str] = []

    def reader_a():
        with lock.reading():
            reader_a_in.set()
            assert hold.wait(T)

    def writer0():
        with pytest.raises(TimeoutError):
            with lock.writing(timeout=0.15):
                pass

    def reader_b():
        with lock.reading():
            done.append("R_B")

    def writer1():
        with lock.writing():
            done.append("W1")

    run.start(reader_a)
    assert reader_a_in.wait(T)
    w0 = run.start(writer0)
    assert wait_until(lambda: lock.writers_waiting == 1)
    run.start(reader_b)                     # 대기 중 쓰기 W0 때문에 막힌다
    run.start(writer1)
    assert wait_until(lambda: lock.writers_waiting == 2)
    w0.join(T)                              # W0 시간 초과: R_B와 W1이 다시 대기열에 선다
    assert not w0.is_alive()
    time.sleep(0.05)                        # R_B가 깨어나 W1 때문에 다시 잠들 시간
    hold.set()                              # 마지막 읽기 R_A 해제
    assert wait_until(lambda: sorted(done) == ["R_B", "W1"]), f"교착 의심: {done}"


def test_timeout에_nan은_ValueError이고_대기_표시를_남기지_않는다(lock):
    with pytest.raises(ValueError, match="nan"):
        with lock.writing(timeout=float("nan")):
            pass
    assert lock.writers_waiting == 0
    with lock.reading():
        pass


@bounded
def test_ensure_not_held는_잠금을_쥐지_않았으면_아무것도_하지_않는다(lock):
    assert lock.ensure_not_held() is None
    with lock.reading():
        pass
    lock.ensure_not_held()   # 풀린 뒤에도 정상
    with lock.writing():
        pass
    lock.ensure_not_held()


@bounded
def test_ensure_not_held는_읽기_잠금을_쥐고_있으면_IndexLockError(lock):
    with lock.reading():
        with pytest.raises(IndexLockError, match="읽기"):
            lock.ensure_not_held()
        assert lock.readers == 1   # 잠금 상태는 그대로
    assert lock.readers == 0
    lock.ensure_not_held()


@bounded
def test_ensure_not_held는_쓰기_잠금을_쥐고_있으면_IndexLockError(lock):
    with lock.writing():
        with pytest.raises(IndexLockError, match="쓰기"):
            lock.ensure_not_held()
        assert lock.writer_active
    assert not lock.writer_active
    lock.ensure_not_held()


def test_ensure_not_held는_다른_스레드가_쥔_잠금과_무관하고_기다리지_않는다(lock, run):
    for mode in ("reading", "writing"):
        held, release = threading.Event(), threading.Event()

        def holder():
            with getattr(lock, mode)():
                held.set()
                release.wait(T)

        t = run.start(holder)
        assert held.wait(T)
        start = time.monotonic()
        lock.ensure_not_held()
        assert time.monotonic() - start < 1.0
        release.set()
        t.join(T)
    run.join_all()


def test_관찰용_속성은_읽기_전용이다(lock):
    for name in ("readers", "writer_active", "writers_waiting"):
        with pytest.raises(AttributeError):
            setattr(lock, name, 1)


# ---------------------------------------------------------------- reading(timeout, cancel) (ISS-108)


def _hold_write(lock: IndexLock):
    """다른 스레드가 쓰기 잠금을 쥐고 있게 한다. (풀기 이벤트, 스레드)를 돌려준다."""
    held, release = threading.Event(), threading.Event()

    def body():
        with lock.writing():
            held.set()
            release.wait(T)

    t = threading.Thread(target=body, daemon=True)
    t.start()
    assert held.wait(T)
    return release, t


def test_reading_timeout_raises_while_writer_holds_the_lock():
    lock = IndexLock()
    release, t = _hold_write(lock)
    try:
        started = time.monotonic()
        with pytest.raises(TimeoutError):
            with lock.reading(timeout=0.2):
                pytest.fail("쓰기 중에는 읽기 잠금을 얻으면 안 된다")
        assert 0.15 <= time.monotonic() - started < 2.0
    finally:
        release.set()
        t.join(T)
    assert lock.readers == 0
    with lock.reading(timeout=0.2):          # 시간 초과가 상태를 남기지 않았으니 쓰기가 끝나면 얻는다
        assert lock.readers == 1


def test_reading_timeout_does_not_affect_waiting_writer():
    # 읽기가 시간 초과로 나가도 쓰기 대기 수·읽기 수는 그대로이고, 쓰기는 읽기가 끝나면 얻는다
    lock = IndexLock()
    reader_in, reader_out = threading.Event(), threading.Event()

    def reader():
        with lock.reading():
            reader_in.set()
            reader_out.wait(T)

    r = threading.Thread(target=reader, daemon=True)
    r.start()
    assert reader_in.wait(T)
    got_write = threading.Event()

    def writer():
        with lock.writing():
            got_write.set()

    w = threading.Thread(target=writer, daemon=True)
    w.start()
    assert wait_until(lambda: lock.writers_waiting == 1)
    with pytest.raises(TimeoutError):        # 쓰기 우선이라 새 읽기는 기다리다 시간 초과
        with lock.reading(timeout=0.1):
            pass
    assert lock.writers_waiting == 1 and lock.readers == 1
    reader_out.set()
    assert got_write.wait(T)
    r.join(T)
    w.join(T)


def test_reading_timeout_zero_still_acquires_a_free_lock():
    lock = IndexLock()
    with lock.reading(timeout=0):
        assert lock.readers == 1


def test_reading_timeout_nan_is_rejected():
    with pytest.raises(ValueError):
        with IndexLock().reading(timeout=float("nan")):
            pass


def test_reading_cancel_interrupts_the_wait():
    lock = IndexLock()
    release, t = _hold_write(lock)
    cancel = threading.Event()
    threading.Timer(0.15, cancel.set).start()
    try:
        started = time.monotonic()
        with pytest.raises(IndexLockCancelled):
            with lock.reading(cancel=cancel):
                pytest.fail("취소했으면 잠금을 얻으면 안 된다")
        assert time.monotonic() - started < 2.0
    finally:
        release.set()
        t.join(T)
    assert lock.readers == 0


def test_reading_cancel_set_does_not_block_a_free_lock():
    # 기다릴 필요가 없으면 cancel이 켜져 있어도 얻는다(취소는 호출 쪽이 따로 확인한다)
    lock = IndexLock()
    cancel = threading.Event()
    cancel.set()
    with lock.reading(cancel=cancel):
        assert lock.readers == 1


def test_reading_cancel_set_before_a_blocked_wait_raises_immediately():
    lock = IndexLock()
    release, t = _hold_write(lock)
    cancel = threading.Event()
    cancel.set()
    try:
        started = time.monotonic()
        with pytest.raises(IndexLockCancelled):
            with lock.reading(cancel=cancel, timeout=T):
                pass
        assert time.monotonic() - started < 1.0
    finally:
        release.set()
        t.join(T)


def test_reading_with_cancel_still_gets_the_lock_after_the_writer_finishes():
    lock = IndexLock()
    release, t = _hold_write(lock)
    cancel = threading.Event()
    threading.Timer(0.15, release.set).start()
    with lock.reading(cancel=cancel, timeout=T):
        assert lock.readers == 1
    t.join(T)


def test_reading_timeout_and_cancel_keep_reentrancy_error():
    lock = IndexLock()
    with lock.reading():
        with pytest.raises(IndexLockError):
            with lock.reading(timeout=1.0, cancel=threading.Event()):
                pass


# ---- ISS-117 ⑤: timeout=inf·1e300이 OverflowError를 내지 않는다 ----

def _hold(lock, kind, run):
    """다른 스레드가 kind('reading'|'writing') 잠금을 쥔 채 release를 기다리게 한다. (잠금 쥐기 완료, 놓기) 이벤트를 돌려준다."""
    held, release = threading.Event(), threading.Event()

    def holder():
        with getattr(lock, kind)():
            held.set()
            release.wait(T)

    run.start(holder)
    assert held.wait(T)
    return release


@pytest.mark.parametrize("timeout", [float("inf"), 1e300])
def test_읽기가_쥔_동안_writing_timeout_inf는_OverflowError_없이_기다리고_풀리면_얻는다(lock, run, timeout):
    release = _hold(lock, "reading", run)
    got = threading.Event()

    def writer():
        with lock.writing(timeout=timeout):
            got.set()

    run.start(writer)
    assert wait_until(lambda: lock.writers_waiting == 1) and not got.is_set()
    release.set()
    assert got.wait(T)
    run.join_all()
    assert lock.writers_waiting == 0 and not lock.writer_active


@pytest.mark.parametrize("timeout", [float("inf"), 1e300])
def test_쓰기가_쥔_동안_reading_timeout_inf는_OverflowError_없이_기다리고_풀리면_얻는다(lock, run, timeout):
    release = _hold(lock, "writing", run)
    got = threading.Event()

    def reader():
        with lock.reading(timeout=timeout):
            got.set()

    run.start(reader)
    time.sleep(0.2)                                          # 기다리는 중 OverflowError가 났다면 스레드가 이미 끝나 있다
    assert not got.is_set() and run.threads[-1].is_alive() and not run.errors
    release.set()
    assert got.wait(T)
    run.join_all()
    assert lock.readers == 0


def test_읽기가_쥔_동안_writing_timeout_음의_무한대는_TimeoutError이고_대기_표시를_남기지_않는다(lock, run):
    release = _hold(lock, "reading", run)
    try:
        with pytest.raises(TimeoutError):
            with lock.writing(timeout=float("-inf")):
                pass
        assert lock.writers_waiting == 0
    finally:
        release.set()
    run.join_all()


def test_쓰기가_쥔_동안_reading_timeout_음의_무한대는_TimeoutError이고_읽기_수를_남기지_않는다(lock, run):
    release = _hold(lock, "writing", run)
    try:
        with pytest.raises(TimeoutError):
            with lock.reading(timeout=float("-inf")):
                pass
        assert lock.readers == 0
    finally:
        release.set()
    run.join_all()


@pytest.mark.parametrize("timeout", [float("-inf"), float("inf")])
def test_빈_잠금에서는_timeout이_무한대여도_바로_얻는다(lock, timeout):
    with lock.writing(timeout=timeout):
        pass
    with lock.reading(timeout=timeout):
        pass
    assert lock.readers == 0 and not lock.writer_active


def test_한_번에_기다리는_상한은_바쁜_대기가_되지_않을_만큼_크고_OverflowError를_피할_만큼_작다():
    """상한이 너무 작으면(0 포함) 깨어남이 폭주해 CPU를 쓰고, inf이면 Condition.wait이 OverflowError다."""
    from ondevice_rag.device.sync import index_lock

    assert 1.0 <= index_lock._MAX_WAIT_S <= threading.TIMEOUT_MAX
    assert index_lock._MAX_WAIT_S != float("inf")
