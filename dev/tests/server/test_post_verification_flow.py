"""사후 검증 조립 시험(P-11 조립, 9.2절 3·6·7번).

create_app이 질의 파이프라인과 판정기로 PostVerificationWorker를 만들어 lifespan에서 띄우는지, 그리고 한 단말기의
흐름 업로드 → 워커 판정 → heartbeat results_ready → 결과 수신 → 다음 커서로 확인 → results_ready 거짓이 이어지는지
본다. 파이프라인은 가짜(정해진 서버 답변), 판정기는 실제 AnswerAgreementJudge다. 질의 풀 사용 수(pool_count)도 본다.
"""
from __future__ import annotations

import threading
import time
from datetime import datetime, timezone

import pytest

fastapi = pytest.importorskip("fastapi")
httpx = pytest.importorskip("httpx")

from fastapi.testclient import TestClient  # noqa: E402

from ondevice_rag.ragcore.domain import api_paths  # noqa: E402
from ondevice_rag.ragcore.domain.enums import (  # noqa: E402
    FinalProcessingMode,
    OperatingMode,
    ProcessedBy,
    QueryStatus,
)
from ondevice_rag.ragcore.domain.objects import QueryResult, SourceRef  # noqa: E402
from ondevice_rag.ragcore.verification.answer_agreement_judge import AnswerAgreementJudge  # noqa: E402
from ondevice_rag.server.devices.device_registry_service import DeviceRegistryService  # noqa: E402
from ondevice_rag.server.main import create_app  # noqa: E402
from ondevice_rag.server.query.query_job_board import QueryJobBoard  # noqa: E402
from ondevice_rag.server.verification.post_verification_worker import PostVerificationWorker  # noqa: E402

DEVICE_ID = "123e4567-e89b-42d3-a456-426614174011"
SECRET = "b" * 64


class OkVerifier:
    def verify_password(self, password: str) -> bool:
        return True


class FakePipeline:
    """질문마다 정해진 서버 답변을 돌려준다. 검색 범위 등급을 남긴다."""

    def __init__(self, answers):
        self.answers = answers
        self.levels = []

    def run(self, question, scope, resource, **kwargs):
        self.levels.append(getattr(scope, "access_level", None))
        text = self.answers[question]
        if text is None:
            return QueryResult(query_id="s", status=QueryStatus.ABSTAINED, processing_mode=FinalProcessingMode.ABSTAIN,
                               processed_by=ProcessedBy.SERVER, operating_mode=OperatingMode.INTERNAL, db_version=1)
        return QueryResult(query_id="s", status=QueryStatus.ANSWERED, processing_mode=FinalProcessingMode.NORMAL,
                           processed_by=ProcessedBy.SERVER, operating_mode=OperatingMode.INTERNAL, db_version=1,
                           answer=text, sources=())


def _app(tmp_path, pipeline, judge, **extra):
    cfg = tmp_path / "config"
    cfg.mkdir(parents=True)
    (cfg / "config.yaml").write_text(
        "paths:\n  data_root: var/\nserver:\n  cookie_secure: false\ningest:\n  min_chars_per_page: 20\n",
        encoding="utf-8",
    )
    return create_app(config_dir=cfg, database_path=tmp_path / "var" / "db" / "server.sqlite3",
                      data_root=tmp_path / "var", query_pipeline=pipeline, post_verification_judge=judge, **extra)


def _record(record_id, question, answer, abstain_reason=None):
    return {
        "record_id": record_id, "asked_at": "2026-11-24T01:00:00+00:00", "question": question,
        "risk_level": "LOW", "processing_mode": "NORMAL" if answer is not None else "ABSTAIN",
        "answer_text": answer, "abstain_reason": abstain_reason,
        "evidence": [], "answer_confidence": None, "regenerations": 0, "db_version": 1,
        "access_level_at_query": 3,
    }


def _wait(predicate, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return predicate()


def test_create_app_builds_worker_only_with_pipeline_and_judge(tmp_path):
    judge = AnswerAgreementJudge()
    with_both = _app(tmp_path / "a", FakePipeline({}), judge)
    assert isinstance(with_both.state.post_verification_worker, PostVerificationWorker)
    without_judge = _app(tmp_path / "b", FakePipeline({}), None)
    assert without_judge.state.post_verification_worker is None
    without_pipeline = _app(tmp_path / "c", None, judge)
    assert without_pipeline.state.post_verification_worker is None


def test_upload_verify_deliver_and_acknowledge(tmp_path):
    pipeline = FakePipeline({
        "펌프 정지 순서": "1. 전원을 차단한다\n2. 밸브를 확인한다\n3. 배관을 분리한다",
        "새 질문": "서버 답변",
        "서버 보류": None,
    })
    app = _app(tmp_path, pipeline, AnswerAgreementJudge())
    with TestClient(app) as client:
        conn = app.state.db_connection()
        try:
            service = DeviceRegistryService(conn, admin_verifier=OkVerifier())
            service.request_registration(DEVICE_ID, "단말", SECRET)
            service.approve(DEVICE_ID, "승인", 1, "pw")      # 현재 등급 1, 질문 때 등급 3 → 재처리는 1
            token = service.issue_credential(DEVICE_ID, SECRET).device_token
        finally:
            conn.close()
        headers = {"Authorization": f"Bearer {token}"}

        def results_ready():
            reply = client.get(api_paths.DEVICE_HEARTBEAT, params={"db_version": 0}, headers=headers)
            assert reply.status_code == 200, reply.text
            return reply.json()["results_ready"]

        assert results_ready() is False
        body = {"records": [
            _record("r-match", "펌프 정지 순서", "1. 전원을 차단한다\n2. 밸브를 확인한다\n3. 배관을 분리한다"),
            _record("r-new", "새 질문", None, "NO_RESULT"),
            _record("r-unconfirmed", "서버 보류", "오프라인 답변"),
        ]}
        reply = client.post(api_paths.OFFLINE_RECORDS, json=body, headers=headers)
        assert reply.status_code == 200, reply.text
        assert sorted(reply.json()["accepted"]) == ["r-match", "r-new", "r-unconfirmed"]
        again = client.post(api_paths.OFFLINE_RECORDS, json=body, headers=headers)
        assert again.json()["accepted"] == [] and len(again.json()["duplicates"]) == 3

        assert _wait(results_ready), "워커가 판정을 저장하지 않았다"
        assert _wait(lambda: len(pipeline.levels) >= 3)
        assert set(pipeline.levels) == {1}

        def fetch(cursor=None):
            params = {"cursor": cursor} if cursor is not None else None
            reply = client.get(api_paths.POST_VERIFICATIONS, params=params, headers=headers)
            assert reply.status_code == 200, reply.text
            return reply.json()

        collected = {}
        cursor = None
        assert _wait(lambda: len(fetch()["results"]) == 3)
        while True:
            page = fetch(cursor)
            if not page["results"]:
                break
            collected.update({r["record_id"]: r["verdict"] for r in page["results"]})
            cursor = page["next_cursor"]
        assert collected == {"r-match": "MATCH", "r-new": "NEW_ANSWER", "r-unconfirmed": "SERVER_UNCONFIRMED"}
        assert results_ready() is False     # 빈 페이지 요청이 앞의 결과를 모두 확인했다


def test_pool_count_counts_only_queued_and_running_jobs():
    release = threading.Event()
    started = threading.Event()

    def runner(device, question, *, on_stage=None, cancel_requested=None):
        started.set()
        release.wait(5)
        return QueryResult(query_id="q", status=QueryStatus.ANSWERED, processing_mode=FinalProcessingMode.NORMAL,
                           processed_by=ProcessedBy.SERVER, operating_mode=OperatingMode.INTERNAL, db_version=1,
                           answer="답", sources=(SourceRef(1, "m", "1", 1, "s", "1-00000"),))

    class Device:
        device_id = DEVICE_ID
        access_level = 1

    board = QueryJobBoard(runner, workers=1)
    try:
        assert board.pool_count() == 0
        job_id = board.submit(Device(), "질문")
        assert started.wait(5)
        assert board.pool_count() == 1
        release.set()
        assert _wait(lambda: board.status(job_id, Device()).result is not None)
        assert _wait(lambda: board.pool_count() == 0)
        assert board.active_count() == 1    # 결과는 보관 중이지만 풀은 비었다
    finally:
        release.set()
        board.shutdown()


def test_shutdown_stops_worker_before_query_pool_and_engines(tmp_path, monkeypatch):
    """워커는 질의 풀·엔진을 쓰므로 종료 때 그것들보다 먼저 멈춘다(처리 중인 건이 엔진 종료 예외로 끊기지 않게)."""
    order: list[str] = []

    class RecordingWorker:
        def start(self):
            order.append("worker.start")

        def stop(self, timeout=5.0):
            order.append("worker.stop")

        def notify(self):
            pass

    class Engine:
        def close(self):
            order.append("engine.close")

    monkeypatch.setattr(QueryJobBoard, "shutdown", lambda self, wait=False: order.append("jobs.shutdown"))
    app = _app(tmp_path, FakePipeline({}), None, post_verification_worker=RecordingWorker())
    app.state.runtime_engines = [Engine()]
    with TestClient(app):
        pass
    assert order[0] == "worker.start"
    assert order[1:] == ["worker.stop", "jobs.shutdown", "engine.close"]
