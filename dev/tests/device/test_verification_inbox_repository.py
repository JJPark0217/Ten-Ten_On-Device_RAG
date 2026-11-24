"""VerificationInboxRepository(P-13) 테스트: 알림 계산·중복·없는 이력·배지·목록 순서·확인·숨김."""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

import pytest

from ondevice_rag.device.storage.verification_inbox_repository import (
    ANSWER_VERDICTS,
    NOTIFY_VERDICTS,
    VerificationInboxRepository,
)
from ondevice_rag.ragcore.domain.enums import RiskLevel, Verdict

from .post_verification_helpers import BASE, SOURCE, history, put_history, verdict

V = Verdict


@pytest.fixture
def repo() -> VerificationInboxRepository:
    return VerificationInboxRepository()


def row(conn, record_id):
    return tuple(conn.execute("SELECT * FROM verification_inbox WHERE record_id = ?", (record_id,)).fetchone())


@pytest.mark.parametrize("kind", list(Verdict))
def test_notify는_판정으로_정한다(repo, conn, kind):
    put_history(conn, history("r1"))
    assert repo.save(conn, verdict("r1", kind, answer=None if kind not in ANSWER_VERDICTS else "답"))
    assert row(conn, "r1")[5] == (1 if kind in NOTIFY_VERDICTS else 0)
    assert NOTIFY_VERDICTS == {V.MISMATCH, V.NEW_ANSWER, V.SERVER_UNCONFIRMED}


def test_저장한_값과_시각_형식(repo, conn):
    put_history(conn, history("r1"))
    kst = timezone(timedelta(hours=9))
    result = verdict("r1", V.MISMATCH).model_copy(update={"verified_at": datetime(2026, 11, 21, 18, 0, tzinfo=kst)})
    assert repo.save(conn, result) is True
    record_id, kind, answer, sources, verified_at, notify, ack = row(conn, "r1")
    assert (record_id, kind, answer, notify, ack) == ("r1", "MISMATCH", "서버 답변", 1, 0)
    assert verified_at == "2026-11-21T09:00:00.000000+00:00"   # offline_history.asked_at과 같은 형식(UTC)
    assert '"doc_name": "정비 매뉴얼"' in sources


def test_시간대_없는_verified_at은_ValueError(repo, conn):
    put_history(conn, history("r1"))
    result = verdict("r1").model_copy(update={"verified_at": datetime(2026, 11, 21, 9, 0)})
    with pytest.raises(ValueError):
        repo.save(conn, result)


def test_같은_record_id가_다시_오면_무시하고_확인_상태와_처음_답변을_지킨다(repo, conn):
    put_history(conn, history("r1"))
    assert repo.save(conn, verdict("r1", V.MISMATCH, answer="처음"))
    assert repo.acknowledge(conn, "r1")
    assert repo.save(conn, verdict("r1", V.NEW_ANSWER, answer="나중")) is False
    assert row(conn, "r1")[1:3] == ("MISMATCH", "처음") and row(conn, "r1")[6] == 1


def test_offline_history에_없는_id는_저장하지_않는다(repo, conn):
    assert repo.has_history(conn, "없음") is False
    assert repo.save(conn, verdict("없음", V.MISMATCH)) is False
    assert conn.execute("SELECT COUNT(*) FROM verification_inbox").fetchone()[0] == 0


def test_unread_count는_알림_대상_중_확인하지_않은_것(repo, conn):
    put_history(conn, *(history(f"r{i}", minutes=i) for i in range(5)))
    for i, kind in enumerate([V.MATCH, V.MISMATCH, V.NEW_ANSWER, V.SERVER_UNCONFIRMED, V.BOTH_ABSTAINED]):
        repo.save(conn, verdict(f"r{i}", kind, answer=None if kind not in ANSWER_VERDICTS else "답"))
    assert repo.unread_count(conn) == 3
    assert repo.acknowledge(conn, "r1") is True
    assert repo.unread_count(conn) == 2
    assert repo.acknowledge(conn, "r0") is True        # MATCH도 확인할 수 있지만 배지는 그대로
    assert repo.unread_count(conn) == 2


def test_acknowledge는_없거나_이미_확인했으면_False(repo, conn):
    put_history(conn, history("r1"))
    repo.save(conn, verdict("r1", V.MISMATCH))
    assert repo.acknowledge(conn, "r1") is True
    assert repo.acknowledge(conn, "r1") is False
    assert repo.acknowledge(conn, "없음") is False


def test_목록은_확인_안_한_HIGH_MISMATCH가_먼저_나머지는_질문_시각_최신순(repo, conn):
    put_history(
        conn,
        history("old_high", minutes=0, risk=RiskLevel.HIGH),
        history("new_high", minutes=5, risk=RiskLevel.HIGH),
        history("acked_high", minutes=9, risk=RiskLevel.HIGH),
        history("mid_mismatch", minutes=6, risk=RiskLevel.MEDIUM),
        history("high_match", minutes=8, risk=RiskLevel.HIGH),
        history("latest", minutes=10),
        history("early", minutes=1),
    )
    for rid, kind in [("old_high", V.MISMATCH), ("new_high", V.MISMATCH), ("acked_high", V.MISMATCH),
                      ("mid_mismatch", V.MISMATCH), ("high_match", V.MATCH), ("latest", V.NEW_ANSWER),
                      ("early", V.MATCH)]:
        repo.save(conn, verdict(rid, kind))
    repo.acknowledge(conn, "acked_high")
    ids = [e.record_id for e in repo.list_for_review(conn)]
    assert ids == ["new_high", "old_high", "latest", "acked_high", "high_match", "mid_mismatch", "early"]
    assert [e.record_id for e in repo.list_for_review(conn, limit=3)] == ids[:3]


def test_목록_항목은_원래_이력과_함께_나온다(repo, conn):
    put_history(conn, history("r1", minutes=3, risk=RiskLevel.HIGH), history("r2", minutes=4, answer=None))
    repo.save(conn, verdict("r1", V.MISMATCH))
    repo.save(conn, verdict("r2", V.SERVER_UNCONFIRMED, answer=None))
    by_id = {e.record_id: e for e in repo.list_for_review(conn)}
    e1 = by_id["r1"]
    assert e1.verdict is V.MISMATCH and e1.notify and not e1.acknowledged and not e1.withheld
    assert e1.verified_at == BASE + timedelta(minutes=60) and e1.asked_at == BASE + timedelta(minutes=3)
    assert e1.server_answer == "서버 답변" and e1.server_sources == (SOURCE,)
    assert e1.question == "질문 r1" and e1.risk_level == "HIGH" and e1.offline_answer == "오프라인 답변"
    assert e1.offline_sources == (SOURCE,) and e1.offline_abstain_reason is None
    e2 = by_id["r2"]
    assert e2.offline_answer is None and e2.offline_abstain_reason == "NO_RESULT" and e2.risk_level is None
    assert e2.server_answer is None and e2.server_sources == () and e2.withheld is False   # 서버 확인 불가는 숨김이 아니다


@pytest.mark.parametrize("kind, withheld", [(V.MATCH, True), (V.MISMATCH, True), (V.NEW_ANSWER, True),
                                            (V.BOTH_ABSTAINED, False), (V.SERVER_UNCONFIRMED, False)])
def test_숨김은_답변이_있어야_할_판정인데_서버_답변이_없는_것(repo, conn, kind, withheld):
    put_history(conn, history("r1"))
    repo.save(conn, verdict("r1", kind, answer=None))
    [entry] = repo.list_for_review(conn)
    assert entry.withheld is withheld and entry.server_sources == ()


def test_깨진_행은_경고를_남기고_건너뛴다(repo, conn, caplog):
    put_history(conn, history("ok", minutes=1), history("bad", minutes=2))
    repo.save(conn, verdict("ok"))
    repo.save(conn, verdict("bad"))
    conn.execute("UPDATE verification_inbox SET server_sources_json = 'not json' WHERE record_id = 'bad'")
    with caplog.at_level(logging.WARNING):
        assert [e.record_id for e in repo.list_for_review(conn)] == ["ok"]
    assert "bad" in caplog.text


@pytest.mark.parametrize("bad", [0, -1, True, 1.5])
def test_limit이_잘못되면_ValueError(repo, conn, bad):
    with pytest.raises(ValueError):
        repo.list_for_review(conn, limit=bad)


def test_commit은_호출_쪽이_한다(repo, connect):
    with connect() as conn:
        put_history(conn, history("r1"))
    with connect() as conn:
        repo.save(conn, verdict("r1"))
        conn.rollback()
    with connect() as conn:
        assert repo.list_for_review(conn) == []


def test_같은_질문_시각이면_record_id_순(repo, conn):
    put_history(conn, *(history(rid, minutes=3) for rid in ("r-c", "r-a", "r-b")))
    for rid in ("r-c", "r-a", "r-b"):            # 저장 순서와 다른 순서가 나와야 한다
        assert repo.save(conn, verdict(rid))
    assert [e.record_id for e in repo.list_for_review(conn)] == ["r-a", "r-b", "r-c"]
