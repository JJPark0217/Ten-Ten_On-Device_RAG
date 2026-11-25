"""사후 검증 결과 리포터 PostVerificationReporter (상세설계서 5.8절, 9.2절 7번, 12장 34·37번, 체크리스트 P-07·P-08).

두 가지를 한다.
- summarize: 관리 화면(SCR-A06, GET /admin/api/post-verifications)의 판정별 건수·일치율·불일치 상세.
- results_for: 단말기 전달(GET /api/v1/post-verifications). 커서 이후 판정을 돌려주고 전달 기록을 남긴다.

공개 메서드 하나가 트랜잭션 하나다(성공하면 commit, 예외면 rollback). 연결은 생성자로 받는다(요청마다 새 연결).

일치율(5.8절, NFR-16): MATCH ÷ (MATCH + MISMATCH + SERVER_UNCONFIRMED). 분모가 0이면 None.
BOTH_ABSTAINED·NEW_ANSWER와 검증 실패(FAILED)·대기(QUEUED·RUNNING)는 분모에 넣지 않는다.

summarize의 기간(2026-11-24 결정): offline_records.asked_at(질문 시각) 기준. date_from·date_to는 서버 현지 시간의
날짜이고 둘 다 포함한다. 내부에서는 [date_from 00:00, date_to+1일 00:00)을 UTC로 바꿔 비교한다. device_id가 None이면
전체 단말기. 불일치 상세는 MISMATCH와 SERVER_UNCONFIRMED(질문 시각 최신순, 최대 MISMATCH_DETAIL_MAX건).
건수·일치율·mismatches_total은 상세 상한과 무관하게 전체로 센다.

전달 커서(12장 37번, 2026-11-24 결정):
- 커서는 "<서버 DB 식별값>:<seq>" 문자열이다. 식별값은 server_settings의 verification_db_id(없으면 처음 쓸 때
  무작위 값을 넣는다)다. 서버 DB를 새로 만들면 식별값이 바뀌어 옛 커서가 새 행을 가리키지 않는다.
- results_for(device, cursor)는 한 트랜잭션에서 ① 그 단말기의 seq <= 커서인 판정에 delivered_at을 찍고(다음 커서를
  보낸 것을 받았다는 확인으로 본다) ② seq > 커서인 판정을 seq 순으로 최대 limit개 돌려준다. next_cursor는 돌려준
  마지막 seq(없으면 받은 커서 그대로, 커서가 없었으면 None)다.
- 커서가 None이거나, 깨졌거나, 식별값이 다르면 '커서 없음'으로 본다: 처음부터 돌려주고 ①은 하지 않는다(깨진 것·
  식별값이 다른 것은 로그를 남긴다).
- 단말기는 빈 페이지가 올 때까지 되풀이하므로 마지막 요청이 앞의 것을 모두 확인한다. 응답이 유실되면 delivered_at이
  비어 남아 heartbeat의 results_ready가 참으로 남고, 단말기가 옛 커서로 다시 받는다(수신함은 INSERT OR IGNORE).
- results_ready(heartbeat) = PostVerificationRepository.has_undelivered(device_id).

권한 재확인(12장 34번, 2026-11-15 결정 ①, 세부는 2026-11-24 결정):
    전달할 때 서버 근거(server_sources)마다 (doc_name, version)으로 documents를 찾는다. 하나라도 ① 등급이 단말기의 현재
    access_level보다 높거나 ② 문서 행이 없거나(삭제됨) ③ 등록 완료(REGISTERED)가 아니면(DELETING·PROCESSING), 판정(verdict·verified_at)은 그대로 보내고
    server_answer=None, server_sources=[]로 비운다(숨김). 숨긴 것도 전달된 것으로 센다(results_ready가 되풀이되지 않게).
    응답 필드는 더하지 않는다. 단말기는 'MATCH·MISMATCH·NEW_ANSWER인데 server_answer가 None'을 숨김으로 본다.
    하향 전에 단말기가 이미 받은 수신함·이력은 이 규칙으로 지워지지 않는다(알려진 한계).
"""
from __future__ import annotations

import logging
import sqlite3
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone, tzinfo

from ondevice_rag.ragcore.domain.api_schemas import PostVerificationPage, PostVerificationResult
from ondevice_rag.ragcore.domain.enums import Verdict
from ondevice_rag.server.devices.device_token_verifier import DeviceIdentity
from ondevice_rag.server.storage.offline_record_repository import OfflineRecordRepository, utc_text
from ondevice_rag.server.storage.post_verification_repository import (
    PostVerificationRepository,
    VerificationJoin,
)

logger = logging.getLogger(__name__)

POST_VERIFICATION_PAGE_MAX = 50       # GET /post-verifications 한 페이지 최대 건수
VERIFICATION_DB_ID_KEY = "verification_db_id"

# 일치율 분모에 들어가는 판정(모듈 머리말)
_RATE_DENOMINATOR = (Verdict.MATCH, Verdict.MISMATCH, Verdict.SERVER_UNCONFIRMED)
# 관리 화면 불일치 상세에 싣는 판정
_DETAIL_VERDICTS = frozenset({Verdict.MISMATCH, Verdict.SERVER_UNCONFIRMED})
MISMATCH_DETAIL_MAX = 500   # 관리 화면 불일치 상세의 최대 건수(최신순). 건수·일치율은 이 상한과 무관한 전체 기준
_MAX_SEQ = 2**63 - 1      # SQLite rowid 상한


def _local_tz() -> tzinfo:
    """서버 현지 시간대(기간 날짜를 해석하는 기준). 시험에서 바꿔 끼울 수 있게 함수로 둔다."""
    return datetime.now().astimezone().tzinfo


def _day_start_utc(day: date, tz: tzinfo) -> str:
    return utc_text(datetime.combine(day, time(0), tzinfo=tz))


def _day_start_or_none(day: date, tz: tzinfo) -> str | None:
    """날짜 시작 시각(UTC 문자열). 시간대 변환이 날짜 범위를 넘으면(0001-01-01 등) None: 그쪽 끝 제한을 두지 않는다."""
    try:
        return _day_start_utc(day, tz)
    except OverflowError:
        return None


@dataclass(frozen=True)
class MismatchDetail:
    record_id: str
    device_id: str
    verdict: Verdict                 # MISMATCH 또는 SERVER_UNCONFIRMED
    asked_at: str                    # UTC ISO-8601
    question: str
    risk_level: str | None
    offline_answer: str | None
    server_answer: str | None
    verified_at: str


@dataclass(frozen=True)
class AgreementSummary:
    counts: dict[str, int]           # Verdict 값 5종 모두(없으면 0)
    agreement_rate: float | None     # 0~1. 분모 0이면 None
    failed: int                      # verify_status FAILED 건수(같은 단말기·기간)
    pending: int                     # QUEUED + RUNNING 건수(같은 단말기·기간)
    mismatches: tuple[MismatchDetail, ...]       # 최신순 최대 MISMATCH_DETAIL_MAX건
    mismatches_total: int = 0        # 상한과 무관한 전체 불일치·서버 미확인 건수

    def to_json(self) -> dict:
        """GET /admin/api/post-verifications 응답 본문.

        {"counts": {"MATCH": n, ...}, "agreement_rate": 0.75 | null, "failed": n, "pending": n,
         "mismatches": [{record_id, device_id, verdict, asked_at, question, risk_level, offline_answer,
                         server_answer, verified_at}, ...], "mismatches_total": n}
        """
        return {
            "counts": {v.value: int(self.counts.get(v.value, 0)) for v in Verdict},
            "agreement_rate": self.agreement_rate,
            "failed": self.failed,
            "pending": self.pending,
            "mismatches": [
                {
                    "record_id": m.record_id, "device_id": m.device_id, "verdict": Verdict(m.verdict).value,
                    "asked_at": m.asked_at, "question": m.question, "risk_level": m.risk_level,
                    "offline_answer": m.offline_answer, "server_answer": m.server_answer,
                    "verified_at": m.verified_at,
                }
                for m in self.mismatches
            ],
            "mismatches_total": self.mismatches_total,
        }


class PostVerificationReporter:
    def __init__(
        self, connection: sqlite3.Connection, *, now: Callable[[], datetime] | None = None
    ) -> None:
        self._connection = connection
        self._now = now

    def summarize(
        self, device_id: str | None, date_from: date | None, date_to: date | None
    ) -> AgreementSummary:
        """P-07. date_from > date_to면 ValueError."""
        if date_from is not None and date_to is not None and date_from > date_to:
            raise ValueError("시작 날짜가 끝 날짜보다 늦습니다.")
        tz = _local_tz()
        # 아주 이른 시작 날짜 등 시간대 변환이 범위를 넘는 쪽은 제한을 두지 않는다(None)
        asked_from = None if date_from is None else _day_start_or_none(date_from, tz)
        # date_to가 date.max면 다음 날이 없으므로 끝 제한을 두지 않는다
        asked_to = (None if date_to is None or date_to == date.max
                    else _day_start_or_none(date_to + timedelta(days=1), tz))
        self._require_clean_connection()
        try:
            # 이 연결 설정(DEFERRED)에서는 SELECT가 트랜잭션을 열지 않는다. 두 조회가 같은 스냅샷을 보도록 직접 연다.
            self._connection.execute("BEGIN")
            repository = PostVerificationRepository(self._connection)
            verdict_counts = repository.count_by_verdict(device_id, asked_from, asked_to)
            joins = repository.list_for_summary_verdicts(
                device_id, asked_from, asked_to, tuple(_DETAIL_VERDICTS), MISMATCH_DETAIL_MAX
            )
            statuses = OfflineRecordRepository(self._connection).count_by_status(device_id, asked_from, asked_to)
            self._connection.commit()
        except BaseException:
            self._connection.rollback()
            raise
        counts = {v.value: int(verdict_counts.get(v.value, 0)) for v in Verdict}
        denominator = sum(counts[v.value] for v in _RATE_DENOMINATOR)
        rate = None if denominator == 0 else counts[Verdict.MATCH.value] / denominator
        mismatches = tuple(
            MismatchDetail(
                record_id=j.record.record_id, device_id=j.record.device_id, verdict=j.result.verdict,
                asked_at=j.record.asked_at, question=j.record.question, risk_level=j.record.risk_level,
                offline_answer=j.record.answer_text, server_answer=j.result.server_answer,
                verified_at=j.result.verified_at,
            )
            for j in joins                       # 저장소가 질문 시각 최신순으로 준다
        )
        mismatches_total = sum(counts[v.value] for v in _DETAIL_VERDICTS)
        return AgreementSummary(
            counts=counts, agreement_rate=rate, failed=statuses["FAILED"],
            pending=statuses["QUEUED"] + statuses["RUNNING"], mismatches=mismatches,
            mismatches_total=mismatches_total,
        )

    def results_for(
        self, device: DeviceIdentity, cursor: str | None, limit: int = POST_VERIFICATION_PAGE_MAX
    ) -> PostVerificationPage:
        """P-08. 모듈 머리말의 커서·권한 재확인 규칙대로 한 페이지를 돌려준다. device.access_level이 현재 등급이다.

        식별값을 처음 넣을 수도 있고 전달 확인을 찍으므로 BEGIN IMMEDIATE로 쓰기 잠금을 먼저 잡는다(읽기 스냅샷에서
        쓰기로 올리다 BUSY가 나지 않게). 잠금 대기 초과는 sqlite3.OperationalError로 올라온다(라우트가 503).
        커서의 seq가 지금 가장 큰 seq보다 크면 깨진 커서로 본다(그대로 확인하면 앞으로 생길 판정까지 전달로 찍힌다).
        커서를 '없음'으로 본 경우 결과가 없으면 next_cursor는 None이다(깨진 커서를 다시 받지 않게).
        """
        if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
            raise ValueError(f"limit은 1 이상의 정수여야 합니다: {limit!r}")
        self._require_clean_connection()
        repository = PostVerificationRepository(self._connection)
        try:
            self._connection.execute("BEGIN IMMEDIATE")
            db_id = self._verification_db_id()
            acked = self._parse_cursor(cursor, db_id, repository.max_seq(), device.device_id)
            if acked is not None:
                repository.mark_delivered(device.device_id, acked, self._clock())
            joins = repository.list_after(device.device_id, 0 if acked is None else acked, limit)
            results = [self._deliverable(j, device.access_level) for j in joins]
            self._connection.commit()
        except BaseException:
            self._connection.rollback()
            raise
        if joins:
            next_cursor = f"{db_id}:{joins[-1].result.seq}"
        else:
            next_cursor = None if acked is None else f"{db_id}:{acked}"
        return PostVerificationPage(results=results, next_cursor=next_cursor)

    # ------------------------------------------------------------ 내부

    def _require_clean_connection(self) -> None:
        if self._connection.in_transaction:
            raise RuntimeError("열린 트랜잭션이 있는 연결로는 호출할 수 없습니다.")

    def _clock(self) -> datetime:
        return self._now() if self._now is not None else datetime.now(timezone.utc)

    def _read_setting(self) -> str | None:
        row = self._connection.execute(
            "SELECT value FROM server_settings WHERE key = ?", (VERIFICATION_DB_ID_KEY,)
        ).fetchone()
        return None if row is None else str(row[0])

    def _verification_db_id(self) -> str:
        """server_settings의 서버 DB 식별값. 없으면 무작위 값을 INSERT OR IGNORE로 넣고 다시 읽는다."""
        value = self._read_setting()
        if value is None:
            self._connection.execute(
                "INSERT OR IGNORE INTO server_settings(key, value) VALUES (?, ?)",
                (VERIFICATION_DB_ID_KEY, uuid.uuid4().hex),
            )
            value = self._read_setting()
            if value is None:       # INSERT OR IGNORE 직후라 있어야 한다
                raise RuntimeError("서버 DB 식별값을 만들지 못했습니다.")
        return value

    @staticmethod
    def _parse_cursor(cursor: str | None, db_id: str, max_seq: int, device_id: str) -> int | None:
        """확인할 seq. 커서가 없거나 깨졌거나 식별값이 다르면 None('커서 없음')."""
        if cursor is None:
            return None
        prefix, sep, seq_text = cursor.rpartition(":")
        if not sep or not prefix or not (seq_text.isascii() and seq_text.isdigit()) or len(seq_text) > 19:
            logger.warning("판정 결과 커서 형식이 깨져 처음부터 보냅니다: device_id=%s", device_id)
            return None
        if prefix != db_id:
            logger.info("판정 결과 커서가 다른 서버 DB의 것이라 처음부터 보냅니다: device_id=%s", device_id)
            return None
        seq = int(seq_text)
        if seq > min(max_seq, _MAX_SEQ):
            logger.warning("판정 결과 커서가 아직 없는 순번을 가리켜 처음부터 보냅니다: device_id=%s", device_id)
            return None
        return seq

    def _deliverable(self, join: VerificationJoin, access_level: int) -> PostVerificationResult:
        """전달할 한 건. 서버 근거 중 하나라도 지금 볼 수 없으면 답변·근거를 비운다(모듈 머리말 권한 재확인)."""
        result = join.result
        hidden = any(not self._source_visible(s.doc_name, s.version, access_level) for s in result.server_sources)
        return PostVerificationResult(
            record_id=result.record_id,
            verdict=result.verdict,
            server_answer=None if hidden else result.server_answer,
            server_sources=[] if hidden else list(result.server_sources),
            verified_at=datetime.fromisoformat(result.verified_at),
        )

    def _source_visible(self, doc_name: str, version: str, access_level: int) -> bool:
        row = self._connection.execute(
            "SELECT access_level, status FROM documents WHERE doc_name = ? AND version = ?", (doc_name, version)
        ).fetchone()
        if row is None:                        # 삭제된 문서
            return False
        level, status = int(row[0]), str(row[1])
        # 등록 완료(REGISTERED)만 보인다. DELETING은 삭제 중, PROCESSING은 지웠다가 같은 이름·버전으로 다시 올리는
        # 중이라 서버 답변이 가리킨 내용과 같다고 볼 수 없다(검색 범위와 같은 기준)
        return status == "REGISTERED" and level <= access_level
