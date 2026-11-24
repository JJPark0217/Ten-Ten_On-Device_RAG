"""사후 검증 결과 리포터 PostVerificationReporter (상세설계서 5.8절, 9.2절 7번, 12장 34·37번, 체크리스트 P-07·P-08).

두 가지를 한다.
- summarize: 관리 화면(SCR-A06, GET /admin/api/post-verifications)의 판정별 건수·일치율·불일치 상세.
- results_for: 단말기 전달(GET /api/v1/post-verifications). 커서 이후 판정을 돌려주고 전달 기록을 남긴다.

공개 메서드 하나가 트랜잭션 하나다(성공하면 commit, 예외면 rollback). 연결은 생성자로 받는다(요청마다 새 연결).

일치율(5.8절, NFR-16): MATCH ÷ (MATCH + MISMATCH + SERVER_UNCONFIRMED). 분모가 0이면 None.
BOTH_ABSTAINED·NEW_ANSWER와 검증 실패(FAILED)·대기(QUEUED·RUNNING)는 분모에 넣지 않는다.

summarize의 기간(2026-11-24 결정): offline_records.asked_at(질문 시각) 기준. date_from·date_to는 서버 현지 시간의
날짜이고 둘 다 포함한다. 내부에서는 [date_from 00:00, date_to+1일 00:00)을 UTC로 바꿔 비교한다. device_id가 None이면
전체 단말기. 불일치 상세는 MISMATCH와 SERVER_UNCONFIRMED(질문 시각 최신순).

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
    access_level보다 높거나 ② 문서 행이 없거나(삭제됨) ③ DELETING이면, 판정(verdict·verified_at)은 그대로 보내고
    server_answer=None, server_sources=[]로 비운다(숨김). 숨긴 것도 전달된 것으로 센다(results_ready가 되풀이되지 않게).
    응답 필드는 더하지 않는다. 단말기는 'MATCH·MISMATCH·NEW_ANSWER인데 server_answer가 None'을 숨김으로 본다.
    하향 전에 단말기가 이미 받은 수신함·이력은 이 규칙으로 지워지지 않는다(알려진 한계).
"""
from __future__ import annotations

import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime

from ondevice_rag.ragcore.domain.api_schemas import PostVerificationPage
from ondevice_rag.ragcore.domain.enums import Verdict
from ondevice_rag.server.devices.device_token_verifier import DeviceIdentity

POST_VERIFICATION_PAGE_MAX = 50       # GET /post-verifications 한 페이지 최대 건수
VERIFICATION_DB_ID_KEY = "verification_db_id"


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
    mismatches: tuple[MismatchDetail, ...]

    def to_json(self) -> dict:
        """GET /admin/api/post-verifications 응답 본문.

        {"counts": {"MATCH": n, ...}, "agreement_rate": 0.75 | null, "failed": n, "pending": n,
         "mismatches": [{record_id, device_id, verdict, asked_at, question, risk_level, offline_answer,
                         server_answer, verified_at}, ...]}
        """
        raise NotImplementedError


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
        raise NotImplementedError

    def results_for(
        self, device: DeviceIdentity, cursor: str | None, limit: int = POST_VERIFICATION_PAGE_MAX
    ) -> PostVerificationPage:
        """P-08. 모듈 머리말의 커서·권한 재확인 규칙대로 한 페이지를 돌려준다. device.access_level이 현재 등급이다."""
        raise NotImplementedError
