"""QueryProgress 시험 (체크리스트 D-38)."""
from __future__ import annotations

import threading

import pytest

from ondevice_rag.device.query.query_progress import (
    STAGE_LABELS,
    UNKNOWN_STAGE_LABEL,
    ProgressSnapshot,
    QueryProgress,
    stage_label,
)


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        self.t += 1.0
        return self.t


def test_처리_로그의_단계_키를_화면_문구로_묶는다():
    expected = {
        "analyze": "검색 중", "embed": "검색 중", "risk": "검색 중", "retrieve_1": "검색 중",
        "confidence": "검색 중", "decide": "검색 중",
        "expand_retrieve_2": "검증 중", "consistency": "검증 중",
        "generate": "답변 생성 중", "answer_check": "다시 확인 중",
    }
    for key, label in expected.items():
        assert stage_label(key) == label
    assert set(expected) <= set(STAGE_LABELS)


def test_모르는_키는_처리_중_없으면_None():
    assert stage_label("ensemble_vote") == UNKNOWN_STAGE_LABEL
    assert stage_label(None) is None


def test_단계와_알림을_스냅샷으로_준다():
    p = QueryProgress(clock=Clock())
    p.set_stage("generate")
    p.notify("서버 연결이 끊겨 단말기에서 답변합니다")
    snap = p.snapshot()
    assert snap == ProgressSnapshot(stage="generate", label="답변 생성 중",
                                    notice="서버 연결이 끊겨 단말기에서 답변합니다", updated_at=3.0)
    with pytest.raises(AttributeError):
        snap.stage = "x"


def test_None_단계는_앞_단계를_유지한다():
    p = QueryProgress(clock=Clock())
    p.set_stage("retrieve_1")
    before = p.snapshot()
    p.set_stage(None)
    assert p.snapshot() == before


def test_reset은_단계와_알림을_지운다():
    p = QueryProgress()
    p.set_stage("generate")
    p.notify("안내")
    p.reset()
    snap = p.snapshot()
    assert snap.stage is None and snap.label is None and snap.notice is None


@pytest.mark.parametrize("bad", [3, b"generate"])
def test_단계_키는_문자열(bad):
    with pytest.raises(TypeError):
        QueryProgress().set_stage(bad)


@pytest.mark.parametrize("bad", ["", None])
def test_빈_알림은_ValueError(bad):
    with pytest.raises(ValueError):
        QueryProgress().notify(bad)


def test_여러_스레드에서_써도_스냅샷은_한_시점_값이다():
    p = QueryProgress()
    stop = threading.Event()
    keys = ["analyze", "generate"]

    def writer():
        i = 0
        while not stop.is_set():
            p.set_stage(keys[i % 2])
            i += 1

    t = threading.Thread(target=writer)
    t.start()
    try:
        for _ in range(2000):
            snap = p.snapshot()
            assert snap.label == stage_label(snap.stage)
    finally:
        stop.set()
        t.join(5)
