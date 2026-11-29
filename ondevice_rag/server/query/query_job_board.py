"""내부망 질의 작업판 QueryJobBoard (상세설계서 5.1절·5.6절, 체크리스트 S-29·S-30·S-38).

GPU 서버에서도 앙상블까지 최악 약 26초가 걸려 단말기 API의 일반 요청 제한 시간(10초)을 넘으므로,
질문은 작업으로 받아 job_id를 바로 돌려주고 질의 처리 풀(server.query_workers, 기본 스레드 4개)에서 실행한다.
단말기는 1초마다 GET /api/v1/queries/{job_id}로 진행 단계와 결과를 조회하고, 제한 시간이 지나면 취소한다.

- submit(device, question, client_query_id) -> job_id (S-29)
    같은 단말기가 같은 client_query_id로 다시 제출하면(응답 유실 뒤 재시도) 새 작업을 만들지 않고
    보관 중인 작업의 job_id를 돌려준다. 같은 id로 다른 질문을 보내면 InvalidQuery.
    단말기는 질문을 한 번에 하나만 하므로(질의 워커 1개), 새 질문이 오면 그 단말기의 진행 중인 이전 작업은
    버려진 것으로 보고 취소한다(연결이 끊겨 취소 요청이 닿지 않은 작업 정리). 그래서 같은 단말기 신원(device_id·토큰)을
    두 프로세스가 함께 쓰면(단말기 DB를 복사해 시험하는 경우 등) 서로의 작업을 취소한다.
    단말기별 풀 사용 상한: 풀에서 기다리거나 실제로 실행 중인 작업 수를 단말기별로 센다(취소·마감·등급 하락으로
    작업판에서 끝난 작업도 파이프라인이 아직 돌고 있으면 센다). max_running_per_device(기본 2)에 닿으면
    TooManyQueries다. 파이프라인이 cancel_requested를 보지 않는 동안(ISS-125) '질문 → 취소'를 빠르게 되풀이하는
    단말기가 풀 스레드를 모두 차지해 다른 단말기의 질문이 밀리지 않게 하려는 것이다.
- status(job_id, requester) / cancel(job_id, requester) (S-30)
    requester는 요청한(인증된) 단말기다. 다른 단말기의 작업은 없는 것처럼 다룬다(None·False).
    끝난 작업의 결과는 끝난 시각부터 10분(result_ttl_s) 보관한 뒤 지운다.
    취소하면 작업을 바로 지우므로 이후 조회·취소는 없는 작업이다. 아직 풀에서 기다리던 작업은 실행되지 않고,
    이미 실행 중인 작업은 cancel_requested로 중단을 요청한 뒤 결과를 버린다.
- 권한 재확인 (NFR-12, 설계 5.7·5.8과 같은 원칙)
    작업은 제출할 때의 access_level로 검색한다. 조회할 때 단말기의 현재 등급이 그보다 낮으면(관리자가 등급을
    내림) 결과를 주지 않고 작업을 처리 실패로 바꾼다. 이미 실패한 작업은 결과를 그대로 두고 실패 원인만 권한 등급
    하락으로 바꾸며, 서버가 기록한 반영 등급이 현재 등급보다 높을 때(반영 대기)도 그렇게 한다(ISS-147 ③).
- 작업 마감 (job_timeout_s, 기본 60초)
    제출 뒤 마감까지 끝나지 않은 작업(풀에서 기다리는 것 포함)은 중단을 요청하고 처리 실패로 바꾼다.
    늦게 온 결과는 버린다. 단말기는 30초에 취소하므로 보통은 그 전에 지워지고, 단말기가 꺼진 경우의 정리용이다.
- 처리 단계 갱신 (S-38)
    실행기(runner)에 넘기는 on_stage(stage)가 작업의 현재 단계를 바꾼다. 단계 키는 처리 로그 timing_ms의
    키(4.10절)와 같다(STAGE_KEYS). 단말기 QueryProgress가 같은 키를 화면 문구로 바꾸고, 모르는 키는 '처리 중'으로
    보인다(ISS-126). on_stage는 예외를 올리지 않는다(파이프라인이 예외를 처리 실패로 바꾸기 때문).
    풀에서 기다리는 동안은 단계가 None이다(단말기는 '서버에 질문을 보내는 중'을 유지한다).

작업 상태(QueryJobStatus):
    RUNNING  풀에서 기다리거나 실행 중
    DONE     결과가 ANSWERED·ABSTAINED
    FAILED   결과가 FAILED. 실행기가 예외를 올렸거나, 마감이 지났거나, 등급이 낮아졌으면 처리 실패 결과
             (최종 모드 ERROR)를 만들어 담는다 (QueryJobResponse: FAILED는 status=FAILED 결과를 담는다)

실패 원인(QueryJobFailReason, FAILED일 때만, ISS-147 ③):
    ERROR                 실행기가 예외를 올렸거나 파이프라인이 처리 실패 결과를 냄(Ollama 꺼짐 등)
    TIMEOUT               작업 마감이 지남
    ACCESS_LEVEL_LOWERED  조회 때 단말기의 현재 등급이 검색 등급보다 낮음. 실패한 작업은 서버가 기록한 단말기의
                          반영 등급(applied_level)이 현재 등급보다 높아도(관리자가 등급을 내렸는데 단말기가 아직 동기화를
                          마치지 않음, 12장 33번) 이 원인으로 바꾼다. 이미 다른 원인으로 실패한 작업도 마찬가지다
    단말기는 ERROR·TIMEOUT에서만 같은 질문을 단말기에서 처리하므로(429·5xx를 받았을 때와 같다, ISS-149), 등급 하락을
    알면 이 원인으로 바꾸는 쪽이 안전하다. 단말기에 동기화 전의 상위 등급 문서가 남아 있을 수 있어서다.
    TIMEOUT은 단말기 대기(30초)가 작업 마감(60초)보다 짧은 기본값에서는 거의 닿지 않는다(단말기가 먼저 시간 초과로 전환한다).

작업판은 프로세스 메모리에 있으므로 Uvicorn 워커는 1개로 둔다(설계 2.3절, R-01).
풀 스레드는 데몬이 아니어서, 파이프라인이 cancel_requested를 보지 않으면 서버 종료가 실행 중인 작업이 끝날
때까지 늦어진다(최악 약 26초).
"""
from __future__ import annotations

import logging
import threading
import time
import uuid
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Protocol

from ondevice_rag.ragcore.domain.enums import (
    FinalProcessingMode,
    OperatingMode,
    ProcessedBy,
    QueryJobFailReason,
    QueryJobStatus,
    QueryStatus,
)
from ondevice_rag.ragcore.domain.objects import QueryResult

logger = logging.getLogger(__name__)

# 처리 로그 timing_ms의 단계 키(4.10절)와 같은 순서. 단말기 QueryProgress(D-38)가 같은 키를 쓴다.
STAGE_KEYS: tuple[str, ...] = (
    "analyze",
    "embed",
    "risk",
    "retrieve_1",
    "confidence",
    "decide",
    "expand_retrieve_2",
    "consistency",
    "generate",
    "answer_check",
)

DEFAULT_WORKERS = 4            # server.query_workers 기본값(7.5절)
RESULT_TTL_S = 600.0           # 끝난 작업 결과 보관 시간(10분)
JOB_TIMEOUT_S = 60.0           # 작업 마감. 단말기 대기 30초(6.3절)와 서버 최악 약 26초(6.8절)보다 넉넉하게
MAX_RUNNING_PER_DEVICE = 2


class InvalidQuery(ValueError):
    """단말기가 보낸 질문이 받을 수 없는 값이다(공백뿐인 질문, 같은 client_query_id로 다른 질문). 422로 답한다."""


class TooManyQueries(Exception):
    """한 단말기가 진행 중인 작업이 상한에 닿았다."""


class QueryDevice(Protocol):
    """작업을 낸(또는 조회하는) 단말기. DeviceTokenVerifier(S-28)가 돌려주는 DeviceIdentity가 이 두 속성을 가진다.
    DeviceIdentity의 applied_level(서버가 기록한 반영 등급)도 있으면 읽는다(없으면 반영 대기를 모르는 것으로 본다)."""

    device_id: str
    access_level: int | None


StageReporter = Callable[[str], None]
CancelCheck = Callable[[], bool]
# 실행기: runner(device, question, *, on_stage, cancel_requested) -> QueryResult.
# ServerQueryService.answer_for_device가 이 모양이다(S-31).
QueryRunner = Callable[..., QueryResult]


@dataclass(frozen=True)
class QueryJobView:
    """조회 시점의 작업 상태(읽기 전용 사본). result는 DONE·FAILED일 때만 있다."""

    job_id: str
    status: QueryJobStatus
    stage: str | None
    result: QueryResult | None
    fail_reason: QueryJobFailReason | None = None   # FAILED일 때만(ISS-147 ③)


@dataclass
class _Job:
    job_id: str
    device: Any
    device_id: str
    access_level: int | None       # 검색에 쓰는 등급(제출 시점)
    question: str
    client_query_id: str | None
    submitted_at: float
    status: QueryJobStatus = QueryJobStatus.RUNNING
    stage: str | None = None
    result: QueryResult | None = None
    fail_reason: QueryJobFailReason | None = None
    finished_at: float | None = None
    cancel_event: threading.Event = field(default_factory=threading.Event)
    future: Future | None = None
    left_pool: bool = False        # 풀 사용 수에서 이미 뺐는지


def failed_result(query_id: str | None = None, db_version: int = 0) -> QueryResult:
    """서버 처리 실패 결과(status=FAILED, 최종 모드 ERROR). 검색 범위를 만들기 전에 실패하면 DB 버전을 몰라 0이다."""
    return QueryResult(
        query_id=query_id or f"srv-{uuid.uuid4().hex}",
        status=QueryStatus.FAILED,
        processing_mode=FinalProcessingMode.ERROR,
        processed_by=ProcessedBy.SERVER,
        operating_mode=OperatingMode.INTERNAL,
        db_version=db_version,
    )


def _positive_number(value: Any, what: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        raise ValueError(f"{what}은 0보다 커야 합니다: {value!r}")
    return float(value)


def _positive_int(value: Any, what: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{what}는 1 이상의 정수여야 합니다: {value!r}")
    return value


def _device_id(device: Any) -> str:
    device_id = getattr(device, "device_id", None)
    if not isinstance(device_id, str) or not device_id:
        raise ValueError("단말기 정보에 device_id가 없습니다")   # 단말기 정보 전체(토큰 해시 포함)를 메시지에 넣지 않는다
    return device_id


def _downgrade_pending(device: Any) -> bool:
    """서버가 기록한 단말기의 반영 등급(applied_level, 동기화 완료 보고 S-27)이 현재 등급보다 높은지.

    높으면 관리자가 등급을 내렸는데 단말기가 아직 동기화를 마치지 않은 '반영 대기'다(12장 33번, device_registry_service).
    단말기에는 상위 등급 문서가 남아 있을 수 있다. 값이 없거나(동기화 전) 정수가 아니면 거짓이다. 보고가 유실돼
    반영 등급이 높게 남으면 참으로 틀리는데, 그러면 단말기가 직접 답하지 않는 안전한 쪽이다.
    알려진 한계: 서버 기록이 None이면(첫 완료 보고 유실, 서버 DB를 새로 만든 뒤 재등록 등) 반영 대기로 보지 않는다.
    """
    applied = getattr(device, "applied_level", None)
    current = getattr(device, "access_level", None)
    levels = (applied, current)
    return all(isinstance(v, int) and not isinstance(v, bool) for v in levels) and applied > current


def _level_allows(current: Any, needed: int | None) -> bool:
    """현재 등급으로 needed 등급의 결과를 볼 수 있는지. 검색 등급이 없으면(실패할 작업) 막지 않는다."""
    if needed is None:
        return True
    return isinstance(current, int) and not isinstance(current, bool) and current >= needed


class QueryJobBoard:
    """내부망 질의 작업의 등록·진행 단계·취소·결과 보관. 여러 요청 스레드와 풀 스레드가 함께 쓴다."""

    def __init__(
        self,
        runner: QueryRunner,
        *,
        workers: int = DEFAULT_WORKERS,
        result_ttl_s: float = RESULT_TTL_S,
        job_timeout_s: float = JOB_TIMEOUT_S,
        max_running_per_device: int = MAX_RUNNING_PER_DEVICE,
        clock: Callable[[], float] = time.monotonic,
        job_id_factory: Callable[[], str] | None = None,
        executor: ThreadPoolExecutor | None = None,
    ) -> None:
        workers = _positive_int(workers, "질의 처리 풀 스레드 수")
        self._ttl = _positive_number(result_ttl_s, "결과 보관 시간")
        self._job_timeout = _positive_number(job_timeout_s, "작업 마감 시간")
        self._max_running = _positive_int(max_running_per_device, "단말기당 진행 작업 수")
        self._runner = runner
        self._clock = clock
        self._new_id = job_id_factory or (lambda: uuid.uuid4().hex)
        self._executor = executor or ThreadPoolExecutor(max_workers=workers, thread_name_prefix="query")
        self._lock = threading.Lock()
        self._jobs: dict[str, _Job] = {}
        self._by_client: dict[tuple[str, str], str] = {}   # (device_id, client_query_id) → job_id
        self._in_pool: dict[str, int] = {}                 # device_id → 풀에서 기다리거나 실행 중인 작업 수
        self._closed = False

    # ------------------------------------------------------------ 공개 API

    def submit(self, device: QueryDevice, question: str, client_query_id: str | None = None) -> str:
        """작업을 등록하고 풀에 넣는다(S-29). 작업판이 닫혔으면 RuntimeError."""
        if not isinstance(question, str) or not question.strip():
            raise InvalidQuery("질문이 비었습니다")
        device_id = _device_id(device)
        with self._lock:
            if self._closed:
                raise RuntimeError("질의 작업판이 닫혔습니다")
            self._expire()
            if client_query_id:
                existing = self._jobs.get(self._by_client.get((device_id, client_query_id), ""))
                if existing is not None:
                    if existing.question != question:
                        raise InvalidQuery("같은 client_query_id로 다른 질문을 보냈습니다")
                    return existing.job_id
            for previous in [job for job in self._jobs.values()
                             if job.device_id == device_id and job.status is QueryJobStatus.RUNNING]:
                logger.info("작업 %s: 단말기 %s가 새 질문을 보내 이전 작업을 취소합니다", previous.job_id, device_id)
                self._cancel_locked(previous)
            in_pool = self._in_pool.get(device_id, 0)
            if in_pool >= self._max_running:
                raise TooManyQueries(f"이 단말기의 이전 질문 {in_pool}건이 아직 서버에서 처리 중입니다")
            job_id = self._new_id()
            if job_id in self._jobs:
                raise RuntimeError(f"작업 ID가 겹칩니다: {job_id}")
            job = _Job(job_id=job_id, device=device, device_id=device_id,
                       access_level=getattr(device, "access_level", None), question=question,
                       client_query_id=client_query_id or None, submitted_at=self._clock())
            # 풀 스레드는 _run 첫머리에서 잠금을 기다리므로, 잠금을 쥔 채 넣어도 future를 먼저 기록한다
            job.future = self._executor.submit(self._run, job)
            self._in_pool[device_id] = self._in_pool.get(device_id, 0) + 1
            self._jobs[job_id] = job
            if job.client_query_id:
                self._by_client[(device_id, job.client_query_id)] = job_id
        return job_id

    def status(self, job_id: str, requester: QueryDevice) -> QueryJobView | None:
        """진행 단계와 결과(S-30). 없거나 보관 시간이 지났거나 다른 단말기의 작업이면 None.

        요청한 단말기의 현재 등급이 검색 등급보다 낮으면 작업을 처리 실패로 바꾸고 결과를 주지 않는다. 이미 실패한
        작업은 등급이 낮아졌거나 반영 대기(applied_level > access_level)면 실패 원인만 ACCESS_LEVEL_LOWERED로 바꾼다.
        """
        with self._lock:
            self._expire()
            job = self._owned(job_id, requester)
            if job is None:
                return None
            if job.fail_reason is not QueryJobFailReason.ACCESS_LEVEL_LOWERED:
                lowered = not _level_allows(getattr(requester, "access_level", None), job.access_level)
                failed = job.status is QueryJobStatus.FAILED
                if failed and (lowered or _downgrade_pending(requester)):
                    # 다른 원인(ERROR 등)으로 실패한 작업의 원인을 바꾼다. 그대로 두면 단말기가 같은 질문을 단말기 문서로
                    # 답하는데, 등급이 낮아진 단말기에는 동기화 전의 상위 등급 문서가 남아 있을 수 있다(ISS-147 ③).
                    # 결과(처리 실패)는 그대로 둔다
                    logger.warning("작업 %s: 단말기 %s의 권한 등급이 낮아져 실패 원인을 권한 등급 하락으로 바꿉니다",
                                   job.job_id, job.device_id)
                    job.fail_reason = QueryJobFailReason.ACCESS_LEVEL_LOWERED
                elif lowered:
                    logger.warning("작업 %s: 단말기 %s의 권한 등급이 낮아져 결과를 버립니다", job.job_id, job.device_id)
                    self._fail(job, QueryJobFailReason.ACCESS_LEVEL_LOWERED)
                    self._drop_queued(job)
            return QueryJobView(job.job_id, job.status, job.stage, job.result, job.fail_reason)

    def cancel(self, job_id: str, requester: QueryDevice) -> bool:
        """작업을 취소하고 지운다(S-30). 없거나 다른 단말기의 작업이면 False.

        풀에서 기다리던 작업은 실행되지 않는다. 실행 중인 작업은 cancel_requested가 참이 되고, 끝나도 결과를 버린다.
        """
        with self._lock:
            self._expire()
            job = self._owned(job_id, requester)
            if job is None:
                return False
            self._cancel_locked(job)
        return True

    def active_count(self) -> int:
        """보관 중인 작업 수(진행 중과 결과 보관 중 모두). 상태 확인·시험용."""
        with self._lock:
            self._expire()
            return len(self._jobs)

    def pool_count(self) -> int:
        """풀에서 기다리거나 실행 중인 작업 수(결과 보관 중인 것은 빼고). 사후 검증 워커가 '질의 처리 풀이 바쁜가'로 본다(P-11)."""
        with self._lock:
            return sum(self._in_pool.values())

    def shutdown(self, wait: bool = False) -> None:
        """서버를 끌 때 부른다. 기다리던 작업은 버리고, 실행 중인 작업에는 중단을 요청한다. 다시 열 수 없다."""
        with self._lock:
            self._closed = True
            for job in self._jobs.values():
                job.cancel_event.set()
                self._drop_queued(job)   # 기다리던 작업은 여기서 빼야 풀 사용 수가 맞는다(cancel_futures는 세지 않는다)
        self._executor.shutdown(wait=wait, cancel_futures=True)

    # ------------------------------------------------------------ 풀 스레드

    def _run(self, job: _Job) -> None:
        try:
            self._execute(job)
        finally:
            with self._lock:
                self._left_pool(job)

    def _execute(self, job: _Job) -> None:
        with self._lock:
            if job.cancel_event.is_set() or self._jobs.get(job.job_id) is not job:
                return
        try:
            result = self._runner(
                job.device, job.question,
                on_stage=lambda stage: self._set_stage(job, stage),
                cancel_requested=job.cancel_event.is_set,
            )
            if not isinstance(result, QueryResult):
                raise TypeError(f"실행기가 QueryResult가 아닌 값을 돌려주었습니다: {type(result).__name__}")
        except Exception:
            if not job.cancel_event.is_set():
                logger.exception("내부망 질의 작업 %s를 처리하지 못했습니다", job.job_id)
            result = failed_result()
        with self._lock:
            if job.cancel_event.is_set() or self._jobs.get(job.job_id) is not job:
                return                 # 취소·마감·등급 변경으로 끝난 작업의 결과는 버린다
            job.result = result
            if result.status is QueryStatus.FAILED:
                job.status, job.fail_reason = QueryJobStatus.FAILED, QueryJobFailReason.ERROR
            else:
                job.status = QueryJobStatus.DONE
            job.finished_at = self._clock()

    def _set_stage(self, job: _Job, stage: str) -> None:
        """처리 단계 갱신(S-38). 파이프라인 안에서 불리므로 예외를 올리지 않는다."""
        if not isinstance(stage, str) or not stage:
            logger.warning("작업 %s: 잘못된 단계 값을 무시합니다: %r", job.job_id, stage)
            return
        with self._lock:
            if job.status is QueryJobStatus.RUNNING:   # 끝난(취소·마감 포함) 작업의 단계는 바꾸지 않는다
                job.stage = stage

    # ------------------------------------------------------------ 내부 보조 (잠금을 쥔 채 부른다)

    def _owned(self, job_id: str, requester: Any) -> _Job | None:
        job = self._jobs.get(job_id)
        if job is None or job.device_id != _device_id(requester):
            return None
        return job

    def _fail(self, job: _Job, reason: QueryJobFailReason) -> None:
        """진행 중이거나 끝난 작업을 처리 실패로 바꾼다. 실행 중이면 중단을 요청하고 늦게 온 결과는 버린다."""
        job.cancel_event.set()
        job.status = QueryJobStatus.FAILED
        job.fail_reason = reason
        job.result = failed_result()
        if job.finished_at is None:
            job.finished_at = self._clock()

    def _cancel_locked(self, job: _Job) -> None:
        """취소: 중단을 요청하고 작업판에서 지운다. 아직 풀에서 기다리던 작업은 대기열에서 뺀다."""
        job.cancel_event.set()
        self._forget(job)
        self._drop_queued(job)

    def _drop_queued(self, job: _Job) -> None:
        """아직 시작하지 않은 작업을 대기열에서 뺀다. 이미 실행 중이면 _run이 끝날 때 풀 사용 수에서 뺀다."""
        if job.future is not None and job.future.cancel():
            self._left_pool(job)

    def _left_pool(self, job: _Job) -> None:
        """작업이 풀을 떠났다(실행이 끝났거나 시작 전에 빠짐). 한 작업에 한 번만 센다."""
        if job.left_pool:
            return
        job.left_pool = True
        remaining = self._in_pool.get(job.device_id, 0) - 1
        if remaining > 0:
            self._in_pool[job.device_id] = remaining
        else:
            self._in_pool.pop(job.device_id, None)

    def _forget(self, job: _Job) -> None:
        self._jobs.pop(job.job_id, None)
        if job.client_query_id:
            key = (job.device_id, job.client_query_id)
            if self._by_client.get(key) == job.job_id:
                del self._by_client[key]

    def _expire(self) -> None:
        """마감이 지난 진행 작업을 처리 실패로 바꾸고, 보관 시간이 지난 결과를 지운다."""
        now = self._clock()
        for job in list(self._jobs.values()):
            if job.finished_at is None:
                if now - job.submitted_at >= self._job_timeout:
                    logger.warning("작업 %s: %g초 안에 끝나지 않아 처리 실패로 바꿉니다", job.job_id, self._job_timeout)
                    self._fail(job, QueryJobFailReason.TIMEOUT)
                    self._drop_queued(job)
            elif now - job.finished_at >= self._ttl:
                self._forget(job)
