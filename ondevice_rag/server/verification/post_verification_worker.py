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
- 서버 결과가 FAILED이거나 처리 모드가 ERROR(Ollama 꺼짐 등 기반 문제): 그 건을 QUEUED로 되돌리고 지수 백오프
  (failure_backoff_s에서 시작해 두 배씩, 최대 max_backoff_s)로 쉰다. warning 로그는 연속 실패의 처음 한 번만 남긴다.
  성공하면 백오프를 처음 값으로 되돌린다. 시도 상한은 두지 않는다(상한을 두면 서버가 멈춘 동안 정상 이력이 줄줄이
  FAILED가 되어 잃는다). 늘 ERROR가 나는 이력 하나가 대기열 맨 앞을 막을 수 있는 것은 알려진 한계다.
- 예상하지 못한 예외(빈 질문 같은 데이터 이상, 버그): FAILED로 두고 판정 행은 만들지 않으며 로그를 남긴다.
  FAILED는 다시 시도하지 않고 단말기에 전달하지 않는다. 관리 화면은 '검증 실패'로 따로 센다(일치율에서 뺀다).
- 질의 처리 풀이 바쁘면 busy_wait_s마다 다시 본다. 기다리는 동안에도 stop을 확인한다.

post_verifications는 일반 INSERT로만 쓴다(INSERT OR REPLACE·VACUUM 금지). 전달 커서가 rowid라서다
(post_verification_repository.py).
"""
from __future__ import annotations

import sqlite3
from collections.abc import Callable
from datetime import datetime

from ondevice_rag.ragcore.domain.enums import Verdict
from ondevice_rag.ragcore.domain.objects import QueryResult
from ondevice_rag.ragcore.verification.answer_agreement_judge import AnswerAgreementJudge
from ondevice_rag.server.storage.offline_record_repository import StoredOfflineRecord

AnswerWithLevel = Callable[[str, int], QueryResult]   # ServerQueryService.answer_with_level(question, access_level)


def decide_verdict(
    offline_answer: str | None, server_result: QueryResult, judge: AnswerAgreementJudge
) -> Verdict:
    """판정표대로 5종 중 하나를 고른다. 서버 결과가 ANSWERED·ABSTAINED가 아니면 ValueError(판정하지 않는다).

    두 답변이 모두 있을 때만 judge.agrees를 부른다. 비교용 GeneratedAnswer는 text만 의미가 있다.
    """
    raise NotImplementedError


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
        now: Callable[[], datetime] | None = None,
    ) -> None:
        """db_connect는 호출마다 새 연결을 돌려준다(워커 스레드 전용). is_busy는 QueryJobBoard.active_count() > 0."""
        raise NotImplementedError

    def judge(self, record: StoredOfflineRecord, server_result: QueryResult) -> Verdict:
        """P-05. decide_verdict(record.answer_text, server_result, 판정기)."""
        raise NotImplementedError

    def verify_next(self) -> bool:
        """P-04. QUEUED 한 건을 처리했으면 True, 처리할 건이 없으면 False.

        한 건의 흐름: claim_next(RUNNING, commit) → 단말기의 현재 access_level 읽기 → 등급 = min(등급들) →
        answer_with_level → judge → post_verifications 저장과 DONE을 한 트랜잭션으로 commit.
        실패 처리는 모듈 머리말을 따른다.
        """
        raise NotImplementedError

    def notify(self) -> None:
        """새 이력이 들어왔음을 알린다(접수기의 on_queued). 쉬고 있으면 바로 깨운다."""
        raise NotImplementedError

    def start(self) -> None:
        """워커 스레드를 띄운다(두 번 불러도 하나)."""
        raise NotImplementedError

    def stop(self, timeout: float | None = 5.0) -> None:
        """멈추라고 알리고 기다린다. 처리 중인 건은 끝까지 하거나, 끝나지 않으면 RUNNING으로 남아 다음 시작 때 되돌린다."""
        raise NotImplementedError
