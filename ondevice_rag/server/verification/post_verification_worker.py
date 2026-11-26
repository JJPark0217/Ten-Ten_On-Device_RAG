"""사후 검증 워커 PostVerificationWorker (상세설계서 5.8절 2·3번, 2.2절, 체크리스트 P-04·P-05·P-11).

가장 오래된 QUEUED 이력을 RUNNING으로 바꾸고, min(access_level_at_query, 현재 access_level)로 서버 공통 코어
(ServerQueryService.answer_with_level)를 다시 돌린 뒤, 오프라인 결과와 서버 결과를 5종으로 판정해 DONE으로 바꾼다.
단말기가 지금 볼 수 없는 문서가 서버 답변으로 전달되지 않게 하려고 두 등급 중 낮은 쪽을 쓴다.

판정표(5.8절):
    오프라인 답변 + 서버 답변, 핵심 내용 같음(AnswerAgreementJudge.agrees) → MATCH
    오프라인 답변 + 서버 답변, 핵심 내용 다름                        → MISMATCH
    오프라인 보류 + 서버 답변                                         → NEW_ANSWER
    오프라인 보류 + 서버 보류                                         → BOTH_ABSTAINED
    오프라인 답변 + 서버 보류                                         → SERVER_UNCONFIRMED
"오프라인 답변"은 offline_records.answer_text가 있는 것, "서버 답변"은 QueryResult.status가 ANSWERED인 것이다.

실행(2.2절): 스레드 1개. 질의 처리 풀이 바쁘면(is_busy()가 참) 기다렸다가 다음 건을 잡는다.
서버 시작 때 RUNNING 건을 QUEUED로 되돌리는 일은 create_app의 lifespan이 워커 시작 전에 한다(R-03).

실패 처리(2026-11-24 결정):
- 서버 결과가 FAILED이거나 처리 모드가 ERROR: 그 건을 QUEUED로 되돌리고, 같은 호출 안에서 지금까지 실패한 건들을 뺀
  다음 QUEUED 건을 이어서 시도한다. 한 호출에서 서버 처리 실패는 probe_limit(기본 PROBE_LIMIT=3)건까지 본다(ISS-218).
  - 'LLM까지 거친 성공'만 서버가 멀쩡하다는 증거로 센다(ISS-217). 서버 결과가 ANSWERED이거나 answer_check가 있으면
    답변 생성까지 간 것이다. 검색 단계에서 끝난 보류(NO_RESULT·LOW_CONFIDENCE, SAFE 경로의 장비 모호·수치 충돌)는
    LLM을 부르지 않으므로 LLM이 죽어 있어도 DONE이 된다. 이런 건은 판정을 저장하고 대기열에서 빼되 증거로 세지 않는다.
  - 뒤 건이 LLM까지 거쳐 성공하면 서버 기반 문제가 아니라 앞 건들의 문제로 보고, 이 호출에서 실패한 건마다 의심
    횟수(메모리, record_id별)를 1 올리고 백오프는 초기화한다. 의심이 poison_limit(기본 POISON_LIMIT=3)에 닿으면 그 건을
    FAILED로 두고 경고를 남기며 의심 기록을 지운다. 늘 ERROR가 나는 이력이 뒤의 모든 단말기 이력을 막지 않게 하려는 것이다.
  - 실패가 probe_limit건에 닿거나, 더 시도할 건이 없는데 LLM을 거친 성공이 없으면 서버 쪽 기반 장애로 보고 지수
    백오프(failure_backoff_s에서 시작해 두 배씩, 최대 max_backoff_s)로 쉰다. 의심 횟수는 올리지 않는다. warning 로그는
    연속 실패의 처음 한 번만 남긴다.
  - 탐색 중(앞 건이 실패한 뒤 다음 건으로 넘어가기 전)에는 질의 처리 풀을 다시 본다. 바쁘면 이 호출에서 실패한 건은
    의심 없이 QUEUED로 두고 멈춘다(YIELDED). 사용자 질의와 겹쳐 생긴 LLM 시간 초과는 이력 탓이 아니고,
    사용자 질의를 먼저 처리해야 해서다. 겹친 질의가 실패 확인 전에 이미 끝났으면 가려내지 못한다(남는 한계).
    YIELDED는 늘 서버 처리 실패가 1건 이상 있고 LLM 성공 증거 없이 끝난 것이라 기반 장애처럼 백오프한다(의심은 올리지
    않음, ISS-220). 백오프가 없으면 Ollama가 꺼진 동안 사용자 질의가 끝날 때마다 실패할 맨 앞 건을 곧바로 다시 돌린다.
    한계: 맨 앞 건이 실패하는 순간마다 질의가 겹치면 그동안 탐색이 그 건에서 더 나아가지 못한다(백오프 간격으로만 다시 본다).
  - 한계: LLM까지 거쳐 성공하는 첫 건 앞에 늘 실패하는 이력이 probe_limit건 이상 있으면(사이의 검색 단계 보류 건은 세지
    않는다) 기반 장애와 구별하지 못해 계속 백오프하고 뒤 이력이 막힌다. 근본 해결(실패 건을 DB에 다음 시도 시각과 함께
    남겨 뒤로 보내기)은 스키마 변경이라 미뤘다(ISS-218).
  - 성공(DONE)한 건의 의심 기록은 지운다. 서버를 다시 시작하면 메모리가 비므로 처음부터 센다.
  - 뒤 건이 예상 못 한 예외로 FAILED가 된 경우는 서버 상태를 알 수 없으므로 앞 건들은 의심 없이 QUEUED로 두고
    백오프 없이 바로 다음 처리로 간다(그 건은 이미 끝났으니 대기열이 줄어든다).
  기반 장애에는 시도 상한을 두지 않는다(상한을 두면 서버가 멈춘 동안 정상 이력이 줄줄이 FAILED가 되어 잃는다).
- 예상하지 못한 예외(빈 질문 같은 데이터 이상, 버그): FAILED로 두고 판정 행은 만들지 않으며 로그를 남긴다.
  FAILED는 다시 시도하지 않고 단말기에 전달하지 않는다. 관리 화면은 '검증 실패'로 따로 센다(일치율에서 뺀다).
- DB 잠금 대기 초과(sqlite BUSY·LOCKED, 등록 워커 등 다른 쓰기가 잠금을 오래 쥔 경우): 일시적인 문제라 FAILED로 두지
  않는다. 되돌려 QUEUED로 두고 기반 장애와 같이 백오프하며, 다음 건을 시도하지 않고 의심 횟수도 올리지 않는다.
  되돌리기마저 잠금으로 실패하면 그 record_id를 기억해 두었다가 다음 처리 때 먼저 되돌린다(못 되돌린 채 서버가
  멈추면 RUNNING으로 남아 다음 시작 때 되돌린다).
- 종료 중(stop 요청 뒤)에 처리 중이던 건이 예외로 끝나면(엔진이 닫혀 생기는 예외 등) FAILED로 두지 않고 QUEUED로 되돌린다.
  종료 때문에 끊긴 것이지 그 건의 문제가 아니다. 종료 중이 아닌 예외는 위 규칙대로 FAILED다.
- 질의 처리 풀이 바쁘면 busy_wait_s마다 다시 본다. 기다리는 동안에도 stop을 확인한다.

post_verifications는 일반 INSERT로만 쓴다(INSERT OR REPLACE·VACUUM 금지). 전달 커서가 rowid라서다
(post_verification_repository.py).
"""
from __future__ import annotations

import enum
import logging
import sqlite3
import threading
from collections.abc import Callable, Collection
from datetime import datetime, timezone
from typing import Any

from ondevice_rag.ragcore.domain.enums import FinalProcessingMode, ProcessingMode, QueryStatus, Verdict
from ondevice_rag.ragcore.domain.objects import AnswerCheck, GeneratedAnswer, QueryResult
from ondevice_rag.ragcore.verification.answer_agreement_judge import AnswerAgreementJudge
from ondevice_rag.server.storage.offline_record_repository import OfflineRecordRepository, StoredOfflineRecord
from ondevice_rag.server.storage.post_verification_repository import PostVerificationRepository

logger = logging.getLogger(__name__)

AnswerWithLevel = Callable[[str, int], QueryResult]   # ServerQueryService.answer_with_level(question, access_level)
POISON_LIMIT = 3     # 앞 건이 이만큼 의심받으면(뒤 건은 LLM까지 거쳐 성공하는데 그 건만 서버 처리 실패) FAILED로 둔다
PROBE_LIMIT = 3      # 한 호출에서 서버 처리 실패를 이만큼 보면 기반 장애로 보고 백오프한다(ISS-218). 2 이상
_SQLITE_BUSY, _SQLITE_LOCKED = 5, 6


def _is_db_busy(exc: BaseException) -> bool:
    """다른 쓰기가 잠금을 쥐어 기다리다 포기한 오류인지(BUSY·LOCKED). device_routes._is_db_busy와 같은 판정."""
    return isinstance(exc, sqlite3.OperationalError) and (
        (getattr(exc, "sqlite_errorcode", 0) & 0xFF) in (_SQLITE_BUSY, _SQLITE_LOCKED)
    )


def _as_answer(text: str, model_id: str) -> GeneratedAnswer:
    """판정기 비교용 GeneratedAnswer. text 말고는 판정에 쓰이지 않아 고정 값을 넣는다."""
    return GeneratedAnswer(
        text=text, sources=(), mode=ProcessingMode.NORMAL, k=0, model_id=model_id, prompt="",
        token_logprobs=None, seed=None,
    )


def decide_verdict(
    offline_answer: str | None, server_result: QueryResult, judge: AnswerAgreementJudge
) -> Verdict:
    """판정표대로 5종 중 하나를 고른다. 서버 결과가 ANSWERED·ABSTAINED가 아니면 ValueError(판정하지 않는다).

    두 답변이 모두 있을 때만 judge.agrees를 부른다. 비교용 GeneratedAnswer는 text만 의미가 있다.
    """
    status = server_result.status
    if status not in (QueryStatus.ANSWERED, QueryStatus.ABSTAINED):
        raise ValueError(f"판정할 수 없는 서버 결과 상태입니다: {status!r}")
    server_answered = status == QueryStatus.ANSWERED
    if offline_answer is None:
        return Verdict.NEW_ANSWER if server_answered else Verdict.BOTH_ABSTAINED
    if not server_answered:
        return Verdict.SERVER_UNCONFIRMED
    server_text = server_result.answer if server_result.answer is not None else ""
    if judge.agrees(_as_answer(offline_answer, "offline"), _as_answer(server_text, "server")):
        return Verdict.MATCH
    return Verdict.MISMATCH


def _ensemble_summary(check: AnswerCheck | None) -> dict[str, Any] | None:
    """post_verifications.ensemble_json에 넣을 서버 답변 검사 요약."""
    if check is None:
        return None
    return {
        "method": str(getattr(check.method, "value", check.method)),
        "passed": bool(check.passed),
        "agreeing": int(check.agreeing),
        "total": int(check.total),
        "timed_out": int(check.timed_out),
    }


class _Outcome(enum.Enum):
    """한 번 처리한 결과. 스레드 루프가 다음에 얼마나 쉴지 정하는 데 쓴다."""

    EMPTY = "EMPTY"            # 처리할 건 없음
    DONE = "DONE"              # 판정 저장(LLM까지 거친 성공. 서버가 멀쩡하다는 증거)
    DONE_NO_LLM = "DONE_NO_LLM"  # 판정 저장했지만 LLM 전에 끝난 보류(서버 상태의 증거가 아님, ISS-217)
    RETRY = "RETRY"            # 서버 처리 실패로 QUEUED로 되돌림(백오프)
    FAILED = "FAILED"          # 예상 못 한 예외로 FAILED 처리
    YIELDED = "YIELDED"        # 탐색 중 질의 처리 풀이 바빠 멈춤(실패 건은 의심 없이 QUEUED, 기반 장애처럼 백오프, ISS-220)
    BUSY = "BUSY"              # DB 잠금 대기 초과로 QUEUED로 되돌림(기반 장애처럼 백오프, 다음 건 시도·의심 없음)


class PostVerificationWorker:
    def __init__(
        self,
        db_connect: Callable[[], sqlite3.Connection],
        answer_with_level: AnswerWithLevel,
        judge: AnswerAgreementJudge,
        *,
        is_busy: Callable[[], bool] | None = None,
        idle_wait_s: float = 5.0,
        busy_wait_s: float = 1.0,
        failure_backoff_s: float = 30.0,
        max_backoff_s: float = 300.0,
        poison_limit: int = POISON_LIMIT,
        probe_limit: int = PROBE_LIMIT,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        """db_connect는 호출마다 새 연결을 돌려준다(워커 스레드 전용). is_busy는 QueryJobBoard.pool_count() > 0(결과 보관 중인 작업은 세지 않는다)."""
        for name, value in (("idle_wait_s", idle_wait_s), ("busy_wait_s", busy_wait_s),
                            ("failure_backoff_s", failure_backoff_s), ("max_backoff_s", max_backoff_s)):
            if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
                raise ValueError(f"{name}은 0 이상의 수여야 합니다: {value!r}")
        if isinstance(poison_limit, bool) or not isinstance(poison_limit, int) or poison_limit < 1:
            raise ValueError(f"poison_limit은 1 이상 정수여야 합니다: {poison_limit!r}")
        if isinstance(probe_limit, bool) or not isinstance(probe_limit, int) or probe_limit < 2:
            # 1이면 첫 실패에서 바로 백오프해 뒤 건을 시도하지 않으므로 의심이 쌓이지 않고 독 건 하나가 대기열을 막는다
            raise ValueError(f"probe_limit은 2 이상 정수여야 합니다: {probe_limit!r}")
        if max_backoff_s < failure_backoff_s:
            raise ValueError("max_backoff_s는 failure_backoff_s보다 작을 수 없습니다")
        self._db_connect = db_connect
        self._answer_with_level = answer_with_level
        self._judge = judge
        self._is_busy = is_busy
        self._idle_wait_s = float(idle_wait_s)
        self._busy_wait_s = float(busy_wait_s)
        self._failure_backoff_s = float(failure_backoff_s)
        self._max_backoff_s = float(max_backoff_s)
        self._poison_limit = poison_limit
        self._probe_limit = probe_limit
        self._suspicion: dict[str, int] = {}          # record_id → 의심 횟수(메모리만. 서버를 다시 시작하면 비어 처음부터 센다)
        self._unrequeued: set[str] = set()            # 잠금 때문에 QUEUED로 되돌리지 못하고 RUNNING에 남은 record_id
        self._now = now if now is not None else (lambda: datetime.now(timezone.utc))
        self._backoff_s = self._failure_backoff_s     # 다음 서버 실패 때 쉴 시간
        self._failing = False                         # 연속 실패 중인지(warning을 처음 한 번만 남기려고)
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None

    # ------------------------------------------------------------ 판정·처리

    def judge(self, record: StoredOfflineRecord, server_result: QueryResult) -> Verdict:
        """P-05. decide_verdict(record.answer_text, server_result, 판정기)."""
        return decide_verdict(record.answer_text, server_result, self._judge)

    def verify_next(self) -> bool:
        """P-04. QUEUED 건을 처리했으면 True, 처리할 건이 없으면 False.

        앞 건이 서버 처리 실패(FAILED·ERROR)면 실패한 건들을 뺀 다음 건을 이어서 시도한다(모듈 머리말의 실패 처리).
        한 건의 흐름: claim_next(RUNNING, commit) → 단말기의 현재 access_level 읽기 → 등급 = min(등급들) →
        answer_with_level → judge → post_verifications 저장과 DONE을 한 트랜잭션으로 commit.
        실패 처리는 모듈 머리말을 따른다.

        서버 처리 실패(FAILED·ERROR)로 그 건을 QUEUED로 되돌린 경우와 예상 못 한 예외로 FAILED로 둔 경우도
        건을 잡아 처리한 것이므로 True다. 백오프 대기는 여기서 하지 않고 스레드 루프가 한다.
        """
        return self._process_next() is not _Outcome.EMPTY

    def _process_next(self) -> _Outcome:
        connection = self._db_connect()
        try:
            records = OfflineRecordRepository(connection)
            self._requeue_leftovers(connection, records)
            failed: list[str] = []              # 이 호출에서 서버 처리에 실패해 QUEUED로 되돌린 건
            while True:
                outcome, record_id = self._attempt(connection, records, failed)
                if outcome is _Outcome.BUSY:
                    return _Outcome.RETRY       # 잠금은 이력 탓이 아니다. 다음 건으로 가르지 않고 백오프한다
                if outcome is _Outcome.FAILED:
                    return _Outcome.FAILED      # 예외로 끝났다. 서버 상태는 모르므로 앞 건들은 의심 없이 둔다
                if outcome is _Outcome.EMPTY:
                    return _Outcome.RETRY if failed else _Outcome.EMPTY   # 실패만 있고 성공 증거 없음 → 기반 장애
                if outcome is _Outcome.DONE:
                    for failed_id in failed:    # LLM까지 거쳐 성공했으니 서버는 멀쩡하다 → 앞 건들 탓
                        self._suspect(connection, records, failed_id)
                    return _Outcome.DONE
                if outcome is _Outcome.DONE_NO_LLM:
                    if not failed:
                        return _Outcome.DONE_NO_LLM
                    if self._stop.is_set():
                        return _Outcome.RETRY
                    if self._pool_busy():
                        return _Outcome.YIELDED # 사용자 질의가 먼저다. 실패 건은 의심 없이 둔다
                    continue                    # 증거가 아니다. 실패 횟수에 넣지 않고 다음 건을 본다
                # RETRY: 서버 처리 실패
                if self._stop.is_set():
                    return _Outcome.RETRY
                if self._pool_busy():
                    return _Outcome.YIELDED     # 사용자 질의와 겹친 실패일 수 있다. 이력 탓으로 세지 않는다
                failed.append(record_id)
                if len(failed) >= self._probe_limit:
                    return _Outcome.RETRY       # 실패만 이어진다 → 기반 장애로 보고 백오프
        finally:
            connection.close()

    def _attempt(
        self, connection: sqlite3.Connection, records: OfflineRecordRepository, exclude: Collection[str] | None
    ) -> tuple[_Outcome, str | None]:
        """exclude를 뺀 가장 오래된 QUEUED 한 건을 잡아 처리한다. 결과와 그 건의 record_id(없으면 None)."""
        record = records.claim_next(exclude)
        connection.commit()
        if record is None:
            return _Outcome.EMPTY, None
        try:
            outcome = self._process(connection, records, record)
        except Exception as error:
            if _is_db_busy(error):
                self._requeue_busy(connection, records, record.record_id)
                return _Outcome.BUSY, record.record_id
            if self._stop.is_set():
                logger.warning("종료 중에 사후 검증이 끊겨 QUEUED로 되돌립니다(검증 실패로 두지 않음): record_id=%s",
                               record.record_id, exc_info=True)
                self._requeue_busy(connection, records, record.record_id, log=False)
                return _Outcome.BUSY, record.record_id
            logger.exception("사후 검증 중 예상하지 못한 오류로 FAILED 처리합니다: record_id=%s", record.record_id)
            self._mark_failed(connection, records, record.record_id)
            self._suspicion.pop(record.record_id, None)
            return _Outcome.FAILED, record.record_id
        if outcome in (_Outcome.DONE, _Outcome.DONE_NO_LLM):
            self._suspicion.pop(record.record_id, None)
        return outcome, record.record_id

    def _suspect(self, connection: sqlite3.Connection, records: OfflineRecordRepository, record_id: str) -> None:
        """뒤 건은 LLM까지 거쳐 성공했는데 이 건은 서버 처리에 실패했다. 의심 횟수를 올리고 한도에 닿으면 FAILED로 둔다."""
        count = self._suspicion.get(record_id, 0) + 1
        if count < self._poison_limit:
            self._suspicion[record_id] = count
            return
        self._suspicion.pop(record_id, None)
        try:
            changed = records.set_status(record_id, "FAILED", expected="QUEUED")
            connection.commit()
        except Exception:
            connection.rollback()
            logger.exception("의심이 쌓인 건을 FAILED로 바꾸지 못했습니다: record_id=%s", record_id)
            return
        if changed:
            logger.warning("다른 건은 성공하는데 이 건은 서버 처리에 %d번 실패해 FAILED로 둡니다: record_id=%s",
                           self._poison_limit, record_id)

    def _process(
        self, connection: sqlite3.Connection, records: OfflineRecordRepository, record: StoredOfflineRecord
    ) -> _Outcome:
        level = min(record.access_level_at_query, self._current_level(connection, record))
        result = self._answer_with_level(record.question, level)
        if result.status == QueryStatus.FAILED or result.processing_mode == FinalProcessingMode.ERROR:
            records.set_status(record.record_id, "QUEUED", expected="RUNNING")
            connection.commit()
            return _Outcome.RETRY
        verdict = self.judge(record, result)
        answered = result.status == QueryStatus.ANSWERED
        PostVerificationRepository(connection).save(
            record.record_id,
            verdict,
            server_answer=result.answer if answered else None,
            server_sources=result.sources if answered else (),
            server_processing_mode=str(getattr(result.processing_mode, "value", result.processing_mode)),
            ensemble=_ensemble_summary(result.answer_check),
            verified_at=self._now(),
        )
        if not records.set_status(record.record_id, "DONE", expected="RUNNING"):
            raise RuntimeError(f"RUNNING이 아니어서 DONE으로 바꾸지 못했습니다: {record.record_id}")
        connection.commit()
        # ANSWERED이거나 answer_check가 있으면 답변 생성(LLM)까지 갔다. 검색 단계 보류는 둘 다 없다(ISS-217)
        if answered or result.answer_check is not None:
            return _Outcome.DONE
        return _Outcome.DONE_NO_LLM

    @staticmethod
    def _current_level(connection: sqlite3.Connection, record: StoredOfflineRecord) -> int:
        """devices의 현재 access_level. 행이 없거나 NULL이면 질문 때 등급을 쓴다."""
        row = connection.execute(
            "SELECT access_level FROM devices WHERE device_id = ?", (record.device_id,)
        ).fetchone()
        if row is None or row[0] is None:
            logger.warning(
                "단말기의 현재 접근 등급이 없어 질문 때 등급(%s)을 씁니다: device_id=%s, record_id=%s",
                record.access_level_at_query, record.device_id, record.record_id,
            )
            return record.access_level_at_query
        return int(row[0])

    def _requeue_busy(self, connection: sqlite3.Connection, records: OfflineRecordRepository, record_id: str,
                      log: bool = True) -> None:
        """처리하지 못한 건(DB 잠금·종료 중 끊김)을 QUEUED로 되돌린다. 이것도 실패하면 기억해 두었다가 다음 처리 때 되돌린다."""
        if log:
            logger.warning("DB 잠금 대기를 넘겨 사후 검증을 미룹니다(검증 실패로 두지 않음): record_id=%s", record_id)
        try:
            connection.rollback()
            records.set_status(record_id, "QUEUED", expected="RUNNING")
            connection.commit()
        except Exception:
            try:
                connection.rollback()
            except Exception:
                pass
            self._unrequeued.add(record_id)
            logger.warning("QUEUED로 되돌리지 못해 다음 처리 때 다시 되돌립니다: record_id=%s", record_id, exc_info=True)

    def _requeue_leftovers(self, connection: sqlite3.Connection, records: OfflineRecordRepository) -> None:
        """앞서 잠금 때문에 되돌리지 못한 건을 QUEUED로 되돌린다. 또 실패하면 다음에 다시 한다."""
        for record_id in list(self._unrequeued):
            try:
                records.set_status(record_id, "QUEUED", expected="RUNNING")
                connection.commit()
            except Exception:
                connection.rollback()
                logger.debug("아직 QUEUED로 되돌리지 못했습니다: record_id=%s", record_id, exc_info=True)
                continue
            self._unrequeued.discard(record_id)

    @staticmethod
    def _mark_failed(connection: sqlite3.Connection, records: OfflineRecordRepository, record_id: str) -> None:
        try:
            connection.rollback()
            records.set_status(record_id, "FAILED", expected="RUNNING")
            connection.commit()
        except Exception:
            logger.exception("FAILED로 바꾸지 못했습니다(RUNNING으로 남아 다음 시작 때 되돌립니다): record_id=%s",
                             record_id)

    # ------------------------------------------------------------ 백오프

    def _wait_after(self, outcome: _Outcome) -> float:
        """처리 결과에 따라 다음 건까지 쉴 시간(초)을 정하고 백오프 상태를 고친다.

        EMPTY는 idle_wait_s(notify로 깬다). RETRY·YIELDED는 지금 백오프 값을 쓰고 두 배로 늘린다(max_backoff_s까지).
        YIELDED도 서버 처리 실패가 있었고 LLM 성공 증거가 없으므로 백오프한다(ISS-220. 백오프가 끝나면 스레드 루프가
        맨 위에서 질의 처리 풀을 다시 본다). DONE은 백오프를 처음 값으로 되돌리고 바로 다음 건을 본다.
        FAILED·DONE_NO_LLM은 백오프를 건드리지 않고 바로 다음 건을 본다(DONE_NO_LLM은 LLM을 거치지 않아 서버가
        회복했다는 증거가 아니다, ISS-217).
        """
        if outcome is _Outcome.EMPTY:
            return self._idle_wait_s
        if outcome in (_Outcome.RETRY, _Outcome.YIELDED):
            wait = self._backoff_s
            if not self._failing:
                logger.warning("서버 처리 실패로 사후 검증을 미룹니다. %.1f초 뒤 다시 시도합니다(연속 실패 동안 이 경고는 한 번만)",
                               wait)
            self._failing = True
            self._backoff_s = min(self._backoff_s * 2, self._max_backoff_s)
            return wait
        if outcome is _Outcome.DONE:
            if self._failing:
                logger.info("사후 검증이 다시 성공했습니다. 백오프를 초기화합니다")
            self._failing = False
            self._backoff_s = self._failure_backoff_s
        return 0.0

    # ------------------------------------------------------------ 스레드

    def _pool_busy(self) -> bool:
        """질의 처리 풀이 바쁜지. is_busy가 없으면 False, 읽다 예외가 나면 바쁜 것으로 본다."""
        if self._is_busy is None:
            return False
        try:
            return bool(self._is_busy())
        except Exception:
            logger.exception("질의 처리 풀 상태를 읽지 못했습니다. 바쁜 것으로 봅니다")
            return True

    def _run(self) -> None:
        while not self._stop.is_set():
            if self._pool_busy():
                self._stop.wait(self._busy_wait_s)
                continue
            self._wake.clear()          # 처리하는 동안 온 notify는 남겨 두어 다음 대기를 바로 끝낸다
            try:
                outcome = self._process_next()
            except Exception:
                # 연결 실패 등 건을 잡기 전 오류. 서버 실패와 같이 백오프한다.
                logger.exception("사후 검증 대기열을 읽지 못했습니다")
                outcome = _Outcome.RETRY
            wait = self._wait_after(outcome)
            if self._stop.is_set() or wait <= 0:
                continue
            if outcome is _Outcome.EMPTY:
                self._wake.wait(wait)
            else:
                self._stop.wait(wait)    # 백오프는 notify로 줄이지 않고 stop만 확인한다

    def notify(self) -> None:
        """새 이력이 들어왔음을 알린다(접수기의 on_queued). 쉬고 있으면 바로 깨운다."""
        self._wake.set()

    def start(self) -> None:
        """워커 스레드를 띄운다(두 번 불러도 하나)."""
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop.clear()
            self._thread = threading.Thread(target=self._run, name="post-verification-worker", daemon=True)
            self._thread.start()

    def stop(self, timeout: float | None = 5.0) -> None:
        """멈추라고 알리고 기다린다. 처리 중인 건은 끝까지 하거나, 끝나지 않으면 RUNNING으로 남아 다음 시작 때 되돌린다."""
        with self._lock:
            thread = self._thread
            self._stop.set()
            self._wake.set()
        if thread is not None:
            thread.join(timeout)
            if thread.is_alive():
                logger.warning("사후 검증 워커가 %s초 안에 멈추지 않았습니다", timeout)
            else:
                with self._lock:
                    if self._thread is thread:
                        self._thread = None

    def is_alive(self) -> bool:
        """스레드가 돌고 있으면 True(상태 확인·시험용)."""
        thread = self._thread
        return thread is not None and thread.is_alive()
