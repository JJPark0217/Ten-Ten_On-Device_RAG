"""오프라인 이력 접수기(P-03)와 업로드 API(P-14 POST /api/v1/offline-records) 시험.

접수기는 실제 schema.sql을 적용한 메모리 DB로, 라우트는 파일 DB(요청마다 연결을 새로 연다)에 라우터만 올린 앱과 실제
PerRequestDeviceTokenVerifier로 본다. 단말기 준비는 test_device_sync_complete_routes.py와 같다(서비스로 등록·승인·수령).
"""
from __future__ import annotations

import logging
import sqlite3
import uuid
from datetime import datetime, timezone

import pytest

fastapi = pytest.importorskip("fastapi")
httpx = pytest.importorskip("httpx")

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from ondevice_rag.ragcore.database import connect_database  # noqa: E402
from ondevice_rag.ragcore.domain import api_paths  # noqa: E402
from ondevice_rag.ragcore.domain.api_schemas import OFFLINE_UPLOAD_MAX, OfflineRecord  # noqa: E402
from ondevice_rag.ragcore.domain.enums import DeviceStatus, ErrorCode  # noqa: E402
from ondevice_rag.server.api import device_routes  # noqa: E402
from ondevice_rag.server.api.device_routes import OFFLINE_UPLOAD_DB_WAIT_S, router  # noqa: E402
from ondevice_rag.server.devices.device_registry_service import DeviceRegistryService  # noqa: E402
from ondevice_rag.server.devices.device_token_verifier import (  # noqa: E402
    DeviceIdentity,
    PerRequestDeviceTokenVerifier,
)
from ondevice_rag.server.storage.offline_record_repository import OfflineRecordRepository, utc_text  # noqa: E402
from ondevice_rag.server.verification.offline_record_receiver import OfflineRecordReceiver  # noqa: E402

from .conftest import SCHEMA_PATH  # noqa: E402

DEVICE_ID = "123e4567-e89b-42d3-a456-426614174001"
SECRET = "a" * 64
T0 = datetime(2026, 11, 1, 9, 0, tzinfo=timezone.utc)
NOW = datetime(2026, 11, 2, 0, 0, tzinfo=timezone.utc)


def wire(record_id: str | None = None, *, answer: str | None = "답", **kw) -> dict:
    data = dict(
        record_id=record_id or str(uuid.uuid4()), asked_at=T0.isoformat(), question="질문?",
        processing_mode="NORMAL" if answer is not None else "ABSTAIN", answer_text=answer,
        abstain_reason=None if answer is not None else "NO_RESULT",
        evidence=[{"no": 1, "doc_name": "지침", "version": "v1", "page": 1, "section": "1", "chunk_id": "c"}],
        db_version=3, access_level_at_query=2,
    )
    data.update(kw)
    return data


def rec(record_id: str | None = None, **kw) -> OfflineRecord:
    return OfflineRecord.model_validate(wire(record_id, **kw))


# ---------------------------------------------------------------- 접수기

IDENTITY = DeviceIdentity(device_id=DEVICE_ID, status=DeviceStatus.ACTIVE, access_level=2, applied_level=2,
                          wipe_required=False, wipe_seq=0)


@pytest.fixture
def db(conn: sqlite3.Connection) -> sqlite3.Connection:
    conn.execute(
        "INSERT INTO devices (device_id, status, access_level, reg_secret_hash, registered_at) "
        "VALUES (?, 'ACTIVE', 2, 'h', ?)",
        (DEVICE_ID, utc_text(T0)),
    )
    conn.commit()
    return conn


def _count(conn) -> int:
    return conn.execute("SELECT COUNT(*) FROM offline_records").fetchone()[0]


def test_receive_batch_accepts_then_duplicates_and_commits(db):
    calls = []
    receiver = OfflineRecordReceiver(db, on_queued=lambda: calls.append(1), now=lambda: NOW)
    receipt = receiver.receive_batch(IDENTITY, [rec("r1"), rec("r2", answer=None)])
    assert receipt.accepted == ("r1", "r2") and receipt.duplicates == ()
    assert not db.in_transaction
    assert OfflineRecordRepository(db).get("r1").received_at == utc_text(NOW)
    assert calls == [1]
    again = receiver.receive_batch(IDENTITY, [rec("r1"), rec("r3")])
    assert again.accepted == ("r3",) and again.duplicates == ("r1",)
    assert calls == [1, 1]
    only_dups = receiver.receive_batch(IDENTITY, [rec("r1"), rec("r3")])
    assert only_dups.accepted == () and only_dups.duplicates == ("r1", "r3")
    assert calls == [1, 1]          # 새 건이 없으면 부르지 않는다


def test_receive_batch_empty_is_noop(db):
    calls = []
    receipt = OfflineRecordReceiver(db, on_queued=lambda: calls.append(1)).receive_batch(IDENTITY, [])
    assert receipt.accepted == () and receipt.duplicates == () and calls == []


def test_receive_batch_default_now_is_utc(db):
    before = datetime.now(timezone.utc)
    OfflineRecordReceiver(db).receive_batch(IDENTITY, [rec("r1")])
    stored = datetime.fromisoformat(OfflineRecordRepository(db).get("r1").received_at)
    assert stored.utcoffset().total_seconds() == 0 and stored >= before.replace(microsecond=0)


@pytest.mark.parametrize(
    "bad",
    [
        dict(processing_mode="ERROR"),
        dict(abstain_reason="LOW_CONFIDENCE"),                 # 답변인데 보류 사유
        dict(answer=None, abstain_reason=None),                # 보류인데 사유 없음
        dict(access_level_at_query=0),
        dict(access_level_at_query=4),
        dict(question="   "),
        dict(question=""),
        dict(answer=""),                                       # 답변인데 본문이 비었다
        dict(answer="  	 "),
        dict(regenerations=-1),                                # ISS-219: CHECK 위반이 중복으로 숨지 않게
    ],
)
def test_receive_batch_rejects_whole_batch(db, bad):
    calls = []
    receiver = OfflineRecordReceiver(db, on_queued=lambda: calls.append(1))
    with pytest.raises(ValueError, match=r"records\[1\]"):
        receiver.receive_batch(IDENTITY, [rec("ok"), rec("bad", **bad)])
    assert _count(db) == 0 and calls == []


def test_receive_batch_rejects_over_max(db):
    with pytest.raises(ValueError):
        OfflineRecordReceiver(db).receive_batch(IDENTITY, [rec() for _ in range(OFFLINE_UPLOAD_MAX + 1)])
    assert _count(db) == 0
    receipt = OfflineRecordReceiver(db).receive_batch(IDENTITY, [rec() for _ in range(OFFLINE_UPLOAD_MAX)])
    assert len(receipt.accepted) == OFFLINE_UPLOAD_MAX


def test_receive_batch_rolls_back_on_db_error(db):
    unknown = DeviceIdentity(device_id="없는-단말기", status=DeviceStatus.ACTIVE, access_level=2, applied_level=None,
                             wipe_required=False, wipe_seq=0)
    calls = []
    with pytest.raises(sqlite3.IntegrityError):
        OfflineRecordReceiver(db, on_queued=lambda: calls.append(1)).receive_batch(unknown, [rec("r1")])
    assert not db.in_transaction and _count(db) == 0 and calls == []


def test_on_queued_error_is_logged_not_raised(db, caplog):
    def boom():
        raise RuntimeError("워커 꺼짐")

    with caplog.at_level(logging.ERROR):
        receipt = OfflineRecordReceiver(db, on_queued=boom).receive_batch(IDENTITY, [rec("r1")])
    assert receipt.accepted == ("r1",)
    assert OfflineRecordRepository(db).get("r1") is not None
    assert "알림에 실패" in caplog.text


OTHER_ID = "123e4567-e89b-42d3-a456-426614174002"
OTHER = DeviceIdentity(device_id=OTHER_ID, status=DeviceStatus.ACTIVE, access_level=2, applied_level=2,
                       wipe_required=False, wipe_seq=0)
RECEIVER_LOGGER = "ondevice_rag.server.verification.offline_record_receiver"


def _add_other_device(conn):
    conn.execute(
        "INSERT INTO devices (device_id, status, access_level, reg_secret_hash, registered_at) "
        "VALUES (?, 'ACTIVE', 2, 'h', ?)",
        (OTHER_ID, utc_text(T0)),
    )
    conn.commit()


def test_duplicate_from_other_device_logs_warning_without_changing_receipt(db, caplog):
    """다른 단말기가 먼저 올린 record_id는 응답은 그대로(duplicates)이고 서버에 경고가 한 번 남는다. 본문은 로그에 없다."""
    _add_other_device(db)
    receiver = OfflineRecordReceiver(db, now=lambda: NOW)
    receiver.receive_batch(IDENTITY, [rec("r1", question="비밀질문"), rec("r2")])
    with caplog.at_level(logging.WARNING, logger=RECEIVER_LOGGER):
        receipt = receiver.receive_batch(OTHER, [rec("r1"), rec("r2"), rec("r3")])
    assert receipt.accepted == ("r3",) and receipt.duplicates == ("r1", "r2")
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    text = warnings[0].getMessage()
    assert DEVICE_ID in text and OTHER_ID in text and "2" in text and "r1" in text and "r2" in text
    assert "비밀질문" not in text
    assert OfflineRecordRepository(db).get("r1").device_id == DEVICE_ID      # 덮어쓰지 않는다


def test_duplicate_from_same_device_logs_no_warning(db, caplog):
    receiver = OfflineRecordReceiver(db, now=lambda: NOW)
    receiver.receive_batch(IDENTITY, [rec("r1")])
    with caplog.at_level(logging.WARNING, logger=RECEIVER_LOGGER):
        receipt = receiver.receive_batch(IDENTITY, [rec("r1"), rec("r1")])
    assert receipt.duplicates == ("r1", "r1")
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


def test_duplicate_ids_in_log_are_capped_to_first_few(db, caplog):
    _add_other_device(db)
    receiver = OfflineRecordReceiver(db, now=lambda: NOW)
    ids = [f"id{n:02d}" for n in range(10)]
    receiver.receive_batch(IDENTITY, [rec(i) for i in ids])
    with caplog.at_level(logging.WARNING, logger=RECEIVER_LOGGER):
        receiver.receive_batch(OTHER, [rec(i) for i in ids])
    text = [r for r in caplog.records if r.levelno == logging.WARNING][0].getMessage()
    assert "10" in text and "id00" in text and "id09" not in text


# ---------------------------------------------------------------- 라우트

class OkVerifier:
    def verify_password(self, password: str) -> bool:
        return True


class FakeWorker:
    def __init__(self):
        self.notified = 0

    def notify(self):
        self.notified += 1


class Env:
    def __init__(self, db_path, monkeypatch):
        self.db_path = db_path
        self.timeouts: list[float] = []
        self.closed = 0
        self.fail_on_connect = None
        monkeypatch.setattr(device_routes, "connect_database", self._route_connect)
        self.app = FastAPI()
        self.app.include_router(router)
        self.app.state.database_path = db_path
        self.app.state.device_token_verifier = PerRequestDeviceTokenVerifier(self._raw_connect)
        self.client = TestClient(self.app, raise_server_exceptions=False)

    def _raw_connect(self):
        return connect_database(self.db_path, timeout=10.0, check_same_thread=False)

    def _route_connect(self, database_path, *, timeout, check_same_thread):
        if self.fail_on_connect is not None:
            raise self.fail_on_connect
        self.timeouts.append(timeout)
        return connect_database(database_path, timeout=timeout, check_same_thread=check_same_thread)

    def service(self, action):
        conn = self._raw_connect()
        try:
            result = action(DeviceRegistryService(conn, admin_verifier=OkVerifier()))
            conn.commit()
            return result
        finally:
            conn.close()

    def active(self, device_id=DEVICE_ID, level=2):
        def build(service):
            service.request_registration(device_id, "단말", SECRET)
            service.approve(device_id, "승인", level, "pw")
            return service.issue_credential(device_id, SECRET).device_token

        return self.service(build)

    def stored(self):
        conn = self._raw_connect()
        try:
            return [tuple(r) for r in conn.execute(
                "SELECT record_id, device_id, verify_status FROM offline_records ORDER BY rowid")]
        finally:
            conn.close()

    def post(self, records, token=None, body=None):
        headers = {"Authorization": f"Bearer {token}"} if token is not None else {}
        return self.client.post(api_paths.OFFLINE_RECORDS, json=body if body is not None else {"records": records},
                                headers=headers)


@pytest.fixture
def env(tmp_path, monkeypatch):
    db_path = tmp_path / "server.db"
    conn = connect_database(db_path)
    conn.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))
    conn.commit()
    conn.close()
    return Env(db_path, monkeypatch)


def test_upload_accepts_then_reports_duplicates(env):
    token = env.active()
    worker = FakeWorker()
    env.app.state.post_verification_worker = worker
    first = env.post([wire("r1"), wire("r2", answer=None)], token)
    assert first.status_code == 200
    assert first.json() == {"accepted": ["r1", "r2"], "duplicates": []}
    assert env.stored() == [("r1", DEVICE_ID, "QUEUED"), ("r2", DEVICE_ID, "QUEUED")]
    assert worker.notified == 1
    assert env.timeouts == [OFFLINE_UPLOAD_DB_WAIT_S]
    again = env.post([wire("r1"), wire("r2", answer=None), wire("r3")], token)
    assert again.status_code == 200
    assert again.json() == {"accepted": ["r3"], "duplicates": ["r1", "r2"]}
    assert worker.notified == 2
    resend = env.post([wire("r3")], token)
    assert resend.json() == {"accepted": [], "duplicates": ["r3"]}
    assert worker.notified == 2         # 새 건이 없으면 깨우지 않는다


def test_upload_without_worker_still_accepts(env):
    token = env.active()
    res = env.post([wire("r1")], token)
    assert res.status_code == 200 and res.json()["accepted"] == ["r1"]


def test_upload_empty_batch(env):
    token = env.active()
    worker = FakeWorker()
    env.app.state.post_verification_worker = worker
    res = env.post([], token)
    assert res.status_code == 200 and res.json() == {"accepted": [], "duplicates": []}
    assert worker.notified == 0


def test_upload_over_max_is_422(env):
    token = env.active()
    res = env.post([wire() for _ in range(OFFLINE_UPLOAD_MAX + 1)], token)
    assert res.status_code == 422
    assert res.json()["code"] == ErrorCode.INVALID_INPUT.value
    assert env.stored() == []


@pytest.mark.parametrize(
    "bad",
    [
        dict(processing_mode="ERROR"),
        dict(abstain_reason="LOW_CONFIDENCE"),
        dict(answer=None, abstain_reason=None),
        dict(access_level_at_query=5),
        dict(question=" "),
        dict(answer=""),
        dict(answer="   "),
        dict(regenerations=-1),
    ],
)
def test_upload_rule_violation_is_422_and_stores_nothing(env, bad):
    token = env.active()
    worker = FakeWorker()
    env.app.state.post_verification_worker = worker
    res = env.post([wire("ok"), wire("bad", **bad)], token)
    assert res.status_code == 422
    assert res.json()["code"] == ErrorCode.INVALID_INPUT.value
    assert env.stored() == [] and worker.notified == 0


@pytest.mark.parametrize("body", [{"records": [{"record_id": "x"}]}, {"records": [], "extra": 1}, {}])
def test_upload_malformed_body_is_422(env, body):
    token = env.active()
    res = env.post(None, token, body=body)
    assert res.status_code == 422
    assert res.json()["code"] == ErrorCode.INVALID_INPUT.value


def test_upload_without_token_is_401(env):
    env.active()
    res = env.post([wire("r1")])
    assert res.status_code == 401
    assert res.json()["code"] == ErrorCode.TOKEN_INVALID.value
    wrong = env.post([wire("r1")], "wrong-token")
    assert wrong.status_code == 401
    assert env.stored() == []


def test_upload_401_before_body_check(env):
    res = env.post(None, None, body={"records": "아님"})
    assert res.status_code == 401


def test_upload_suspended_is_403(env):
    token = env.active()
    env.service(lambda s: s.suspend(DEVICE_ID, "pw"))
    res = env.post([wire("r1")], token)
    assert res.status_code == 403
    assert res.json()["code"] == ErrorCode.DEVICE_SUSPENDED.value
    assert env.stored() == []


def test_upload_without_database_is_503(env):
    token = env.active()
    env.app.state.database_path = None
    res = env.post([wire("r1")], token)
    assert res.status_code == 503


def test_upload_db_busy_is_503(env):
    token = env.active()
    busy = sqlite3.OperationalError("database is locked")
    busy.sqlite_errorcode = 5
    env.fail_on_connect = busy
    res = env.post([wire("r1")], token)
    assert res.status_code == 503
    assert "바빠" in res.json()["detail"]


def test_upload_other_operational_error_is_500(env):
    token = env.active()
    env.fail_on_connect = sqlite3.OperationalError("disk I/O error")
    res = env.post([wire("r1")], token)
    assert res.status_code == 500


# ---- 변이 시험 보강 ----
def test_upload_closes_connection_on_success_and_on_422(env, monkeypatch):
    token = env.active()
    closed = []

    class Tracked:
        def __init__(self, inner):
            self._inner = inner

        def __getattr__(self, name):
            return getattr(self._inner, name)

        def close(self):
            closed.append(1)
            self._inner.close()

    def connect(database_path, *, timeout, check_same_thread):
        return Tracked(connect_database(database_path, timeout=timeout, check_same_thread=check_same_thread))

    monkeypatch.setattr(device_routes, "connect_database", connect)
    assert env.post([wire()], token).status_code == 200
    assert closed == [1]
    assert env.post([wire(processing_mode="ERROR")], token).status_code == 422
    assert closed == [1, 1]


def test_owners_of_returns_stored_device_ids_only_for_existing(db):
    _add_other_device(db)
    OfflineRecordReceiver(db, now=lambda: NOW).receive_batch(IDENTITY, [rec("r1")])
    OfflineRecordReceiver(db, now=lambda: NOW).receive_batch(OTHER, [rec("r2")])
    repository = OfflineRecordRepository(db)
    assert repository.owners_of(["r1", "r2", "없음", "r1"]) == {"r1": DEVICE_ID, "r2": OTHER_ID}
    assert repository.owners_of([]) == {}
