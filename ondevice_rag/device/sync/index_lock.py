"""인덱스 읽기·쓰기 잠금 (상세설계서 6.3절·6.5절 '잠금', 체크리스트 D-31).

질문 처리(DeviceQueryCoordinator)는 검색 범위 계산부터 답변 생성까지를 `with index_lock.reading():`
안에서 한다(6.3절). 지우는 작업(purge_removed, wipe_all)만 `with index_lock.writing():`으로 쓰기 잠금을
잡는다(6.5절 8단계·2단계). STAGED -> ACTIVE 커밋(D-25)은 잠금 없이 한다. 그래서 질문 하나는 전환 전
범위와 컬렉션, 또는 전환 후 범위와 컬렉션 중 하나만 본다(NFR-13).

규칙:
    - 읽기 잠금은 여러 스레드가 동시에 잡을 수 있다.
    - 쓰기 잠금은 진행 중인 읽기가 모두 끝난 뒤에 얻고, 쓰기 중에는 읽기와 다른 쓰기가 기다린다.
    - 쓰기 우선(writer-preferring): 쓰기 잠금을 기다리는 스레드가 있으면 새 읽기는 기다린다.
      질문이 계속 들어와도 정리 작업이 굶지 않게 하기 위해서다.
    - 쓰기 우선 잠금에서 읽기 재진입은 교착을 만든다(바깥 읽기가 안쪽 읽기를 기다리는 쓰기 뒤에 막힘).
      그래서 재진입을 지원하지 않고, 같은 스레드의 잘못된 사용은 조용히 멈추는 대신 IndexLockError로
      즉시 알린다: 읽기 중 읽기, 읽기 중 쓰기(업그레이드), 쓰기 중 읽기·쓰기.
    - 호출 쪽 규칙: 잠금 순서는 index_lock 다음 SQLite. 읽기 잠금을 쥔 채 쓰기 잠금을 부르지 않는다.

쓰기 잠금 대기 시간에는 제한을 두지 않는다(질문 한 건이 끝나기를 기다리는 것은 설계상 허용).
다만 `writing(timeout=...)`을 주면 시간 안에 못 얻을 때 TimeoutError를 낸다. 이때 '쓰기 대기 중' 표시를
되돌려 읽기가 영영 막히지 않게 한다.

읽기 잠금도 기본은 무한정 기다리지만, `reading(timeout=..., cancel=...)`을 주면 시간 안에 못 얻을 때
TimeoutError, cancel이 켜지면 IndexLockCancelled를 낸다(ISS-108). 쓰기가 멈춰도 질문 처리가 끝없이 기다리지
않고, 화면의 '취소'로 풀 수 있게 하려는 것이다. 읽기는 대기 중에 공유 상태(읽기 수·쓰기 대기 수)를 바꾸지
않으므로 이 두 경우에 되돌릴 것이 없다.

표준 라이브러리(threading)만 쓴다.
"""
from __future__ import annotations

import math
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

_READ = "읽기"
_WRITE = "쓰기"


class IndexLockError(RuntimeError):
    """같은 스레드가 IndexLock을 잘못 사용했을 때(재진입·업그레이드·쓰기 중 요청)."""


class IndexLockCancelled(Exception):
    """읽기 잠금을 기다리는 중에 cancel이 켜졌다(ISS-108). 잠금은 얻지 않았다."""


# cancel을 확인하는 간격(초). Event.set()은 잠금의 Condition을 깨우지 않으므로 이 간격으로 깨어나 확인한다
_CANCEL_POLL_S = 0.1
# 한 번에 기다리는 시간의 상한(초). timeout=inf나 1e300을 Condition.wait에 그대로 넘기면 OverflowError(timestamp out of range)다.
# 깨어날 때마다 조건과 마감을 다시 보므로 이렇게 나눠 기다려도 동작은 같다(ISS-117 ⑤).
_MAX_WAIT_S = 3600.0


class IndexLock:
    """여러 읽기 / 하나의 쓰기, 쓰기 우선 잠금. 재진입 불가."""

    def __init__(self) -> None:
        self._cond = threading.Condition(threading.Lock())
        self._readers = 0            # 읽기 잠금을 쥔 스레드 수 (0 이상)
        self._writer_active = False  # 쓰기 잠금을 쥔 스레드가 있는지
        self._writers_waiting = 0    # 쓰기 잠금을 기다리는 스레드 수
        self._local = threading.local()  # 스레드별로 지금 쥔 잠금 종류(_READ/_WRITE/없음)

    def _held(self) -> str | None:
        return getattr(self._local, "mode", None)

    def _check_not_held(self, requested: str) -> None:
        held = self._held()
        if held is None:
            return
        if held == _READ and requested == _READ:
            raise IndexLockError("읽기 잠금을 쥔 채 읽기 잠금을 다시 잡을 수 없습니다(재진입 불가)")
        if held == _READ and requested == _WRITE:
            raise IndexLockError("읽기 잠금을 쥔 채 쓰기 잠금을 잡을 수 없습니다(업그레이드 불가)")
        raise IndexLockError(f"쓰기 잠금을 쥔 채 {requested} 잠금을 잡을 수 없습니다")

    def ensure_not_held(self) -> None:
        """이 스레드가 읽기나 쓰기 잠금을 쥐고 있으면 IndexLockError, 아니면 아무것도 하지 않는다.

        잠금 안에서 부르면 안 되는 작업(쓰기 잠금을 필요할 때만 잡는 purge_removed 등)이 맨 앞에서 부른다.
        잠금이 필요 없는 경로(지울 것이 없음)에서도 같은 잘못된 호출을 일관되게 거절해, 데이터 상태에 따라
        될 때도 있고 안 될 때도 있는 호출이 생기지 않게 한다. 스레드별 상태만 보며 다른 스레드가 쥔 잠금과는
        무관하다(기다리지 않는다)."""
        held = self._held()
        if held is not None:
            raise IndexLockError(f"이 스레드가 인덱스 {held} 잠금을 쥐고 있습니다. 잠금 밖에서 불러야 합니다")

    # 관찰용 읽기 전용 값(테스트·진단). 읽는 순간 이미 바뀌었을 수 있으므로 동작 판단에 쓰지 않는다.
    @property
    def readers(self) -> int:
        """지금 읽기 잠금을 쥔 스레드 수."""
        with self._cond:
            return self._readers

    @property
    def writer_active(self) -> bool:
        """지금 쓰기 잠금을 쥔 스레드가 있는지."""
        with self._cond:
            return self._writer_active

    @property
    def writers_waiting(self) -> int:
        """쓰기 잠금을 기다리는 스레드 수."""
        with self._cond:
            return self._writers_waiting

    @contextmanager
    def reading(self, timeout: float | None = None, cancel: Any = None) -> Iterator[None]:
        """읽기 잠금. 쓰기 중이거나 쓰기를 기다리는 스레드가 있으면 기다린다.

        timeout이 None이면 무한정 기다리고, 숫자(초)면 그 안에 못 얻을 때 TimeoutError(0이어도 바로 얻을 수
        있으면 얻는다). cancel은 `is_set()`을 가진 객체(threading.Event)로, 기다리는 중에 켜지면
        IndexLockCancelled를 낸다. 기다려야 할 때만 확인하며 0.1초 간격이다. timeout=inf는 None처럼 무한정 기다리고(대기를
        상한 조각으로 나눠 OverflowError를 피한다), 음수·-inf는 기다려야 하면 바로 TimeoutError다. 이 객체의 is_set()은 잠금 안에서
        불리므로 블로킹하지 않고 이 잠금을 건드리지 않아야 한다."""
        self._check_not_held(_READ)
        if timeout is not None and math.isnan(timeout):
            raise ValueError("timeout에 nan을 줄 수 없습니다")
        deadline = None if timeout is None else time.monotonic() + timeout
        acquired = False
        try:
            with self._cond:
                while self._writer_active or self._writers_waiting > 0:
                    if cancel is not None and cancel.is_set():
                        raise IndexLockCancelled("읽기 잠금을 기다리는 중에 취소되었습니다")
                    if deadline is None and cancel is None:
                        self._cond.wait()
                        continue
                    wait_s = _CANCEL_POLL_S if cancel is not None else math.inf
                    if deadline is not None:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise TimeoutError(f"인덱스 읽기 잠금을 {timeout}초 안에 얻지 못했습니다")
                        wait_s = min(wait_s, remaining)
                    self._cond.wait(min(wait_s, _MAX_WAIT_S))
                self._readers += 1
                acquired = True   # 늘린 바로 다음에 표시해, 그 사이 예외로 읽기 수가 새는 틈을 최소로 한다
            self._local.mode = _READ
            yield
        finally:
            if acquired:
                self._local.mode = None
                with self._cond:
                    self._readers -= 1
                    if self._readers == 0:
                        # notify가 아니라 notify_all: 깨어난 하나가 대기 중 쓰기 때문에 다시 잠드는 읽기일 수 있다
                        self._cond.notify_all()

    @contextmanager
    def writing(self, timeout: float | None = None) -> Iterator[None]:
        """쓰기 잠금. 진행 중인 읽기가 모두 끝나고 다른 쓰기가 없을 때 얻는다.

        timeout이 None이면 무한정 기다리고, 숫자(초)면 그 안에 못 얻을 때 TimeoutError. timeout=inf는 None처럼 무한정
        기다리고(대기를 상한 조각으로 나눠 OverflowError를 피한다), 음수·-inf는 기다려야 하면 바로 TimeoutError다."""
        self._check_not_held(_WRITE)
        if timeout is not None and math.isnan(timeout):
            raise ValueError("timeout에 nan을 줄 수 없습니다")   # nan과의 비교는 늘 거짓이라 무한정 기다리게 된다
        deadline = None if timeout is None else time.monotonic() + timeout
        acquired = False
        try:
            with self._cond:
                self._writers_waiting += 1
                try:
                    while self._readers > 0 or self._writer_active:
                        if deadline is None:
                            self._cond.wait()
                            continue
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise TimeoutError(f"인덱스 쓰기 잠금을 {timeout}초 안에 얻지 못했습니다")
                        self._cond.wait(min(remaining, _MAX_WAIT_S))
                    self._writer_active = True
                    acquired = True   # 바로 다음에 표시해, 그 사이 예외로 쓰기 잠금이 새는 틈을 최소로 한다
                finally:
                    self._writers_waiting -= 1
                    if not acquired:
                        # 시간 초과 등으로 얻지 못하고 나감: 대기 표시를 되돌렸으니 그것 때문에 막혀 있던 읽기를 깨운다.
                        # (다른 쓰기가 잠금을 쥐고 있었다면 깨워도 다시 잠들고, 그 쓰기가 끝날 때 다시 깨운다)
                        self._cond.notify_all()
            self._local.mode = _WRITE
            yield
        finally:
            if acquired:
                self._local.mode = None
                with self._cond:
                    self._writer_active = False
                    self._cond.notify_all()
