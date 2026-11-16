"""chunk 내려받기 API 시험 (I-09 GET /api/v1/sync/documents/{doc_id}/chunks).

파일 DB에 실제 schema.sql을 적용하고, 라우터만 올린 앱에 실제 PerRequestDeviceTokenVerifier와 가짜 VectorStore를 붙여
인증·입력 검사·오류 변환·gzip 응답·연결 관리를 본다. chunk 페이지 계산(S-34)은 test_chunk_package_exporter.py가 맡는다.
설계: docs/I-09_chunks_라우트_구현_설계.md.
"""
from __future__ import annotations

import gzip
import logging
import sqlite3
import threading
import time

import numpy as np
import pytest

fastapi = pytest.importorskip("fastapi")
httpx = pytest.importorskip("httpx")

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from ondevice_rag.device.models import DeviceRejected, ServerApiError  # noqa: E402
from ondevice_rag.device.remote.server_api_client import TIMEOUT_CHUNK, ServerApiClient  # noqa: E402
from ondevice_rag.ragcore.database import connect_database  # noqa: E402
from ondevice_rag.ragcore.domain import api_paths  # noqa: E402
from ondevice_rag.ragcore.domain.api_schemas import ChunkPage  # noqa: E402
from ondevice_rag.ragcore.domain.enums import ErrorCode  # noqa: E402
from ondevice_rag.ragcore.domain.objects import ChunkWithVector  # noqa: E402
from ondevice_rag.server.api import device_auth, device_routes  # noqa: E402
from ondevice_rag.server.api.device_routes import SYNC_CHUNK_DB_WAIT_S, router  # noqa: E402
from ondevice_rag.server.devices.device_registry_service import DeviceNotRegistered, DeviceRegistryService  # noqa: E402
from ondevice_rag.server.devices.device_token_verifier import (  # noqa: E402
    DeviceSuspended,
    PerRequestDeviceTokenVerifier,
)
from ondevice_rag.server.storage.device_repository import DeviceRepository  # noqa: E402
from ondevice_rag.server.storage.server_settings_repository import ServerSettingsRepository  # noqa: E402
from ondevice_rag.server.sync import chunk_package_exporter  # noqa: E402
from ondevice_rag.server.sync.chunk_package_exporter import (  # noqa: E402
    NOT_AVAILABLE_MESSAGE,
    ChunkDataInvalid,
    ChunkNotAvailable,
    ChunkPackageExporter,
)
from ondevice_rag.server.sync.db_version_ledger import DbVersionLedger  # noqa: E402

from .conftest import SCHEMA_PATH  # noqa: E402

DEVICE_ID = "123e4567-e89b-42d3-a456-426614174001"
OTHER_ID = "123e4567-e89b-42d3-a456-426614174002"
SECRET = "a" * 64
MODEL = "multilingual-e5-small"
DIM = 8
SUSPENDED_MESSAGE = device_auth._AUTH_ERROR_MESSAGES[ErrorCode.DEVICE_SUSPENDED]
TOKEN_REJECT_MESSAGE = device_auth._AUTH_ERROR_MESSAGES[ErrorCode.TOKEN_INVALID]
ROUTE_LOG = "ondevice_rag.server.api.device_routes"


class OkVerifier:
    def verify_password(self, password: str) -> bool:
        return True


def unit_vec(seed: int) -> np.ndarray:
    v = np.random.default_rng(seed).normal(size=DIM).astype(np.float32)
    return (v / np.linalg.norm(v)).astype(np.float32)


class FakeStore:
    """VectorStore 포트의 export_chunks_of_document만 가진 가짜. 호출 순간 열려 있는 연결의 in_transaction을 기록한다."""

    def __init__(self):
        self.docs: dict[int, list[ChunkWithVector]] = {}
        self.calls: list[tuple] = []
        self.in_tx_at_call: list[bool] = []
        self.spy_connections: list = []
        self.raises: Exception | None = None

    def export_chunks_of_document(self, doc_id, offset, limit, collection=None):
        self.calls.append((doc_id, offset, limit, collection))
        self.in_tx_at_call.extend(c._inner.in_transaction for c in self.spy_connections if not c.closed)
        if self.raises is not None:
            raise self.raises
        return list(self.docs.get(doc_id, []))[offset:offset + limit]


class SpyConnection:
    def __init__(self, inner, fail_on_begin=None):
        self._inner, self._fail_on_begin = inner, fail_on_begin
        self.closed = False
        self.in_transaction_at_close = None

    def execute(self, sql, *args):
        if self._fail_on_begin is not None and sql.strip().upper() == "BEGIN":
            raise self._fail_on_begin
        return self._inner.execute(sql, *args)

    def close(self):
        self.closed = True
        self.in_transaction_at_close = self._inner.in_transaction
        self._inner.close()

    def __getattr__(self, name):
        return getattr(self._inner, name)


class Env:
    def __init__(self, db_path, monkeypatch):
        self.db_path = db_path
        self.opened: list[SpyConnection] = []
        self.timeouts: list[float] = []
        self.fail_on_begin = None
        self.fail_on_connect = None
        self.store = FakeStore()
        monkeypatch.setattr(device_routes, "connect_database", self._route_connect)
        self.app = FastAPI()
        self.app.include_router(router)
        self.app.state.database_path = db_path
        self.app.state.vector_store = self.store
        self.app.state.device_token_verifier = PerRequestDeviceTokenVerifier(self._raw_connect)
        self.client = TestClient(self.app, raise_server_exceptions=False)

    def _raw_connect(self):
        return connect_database(self.db_path, timeout=10.0, check_same_thread=False)

    def _route_connect(self, database_path, *, timeout, check_same_thread):
        if self.fail_on_connect is not None:
            raise self.fail_on_connect
        self.timeouts.append(timeout)
        spy = SpyConnection(connect_database(database_path, timeout=timeout, check_same_thread=check_same_thread),
                            self.fail_on_begin)
        self.opened.append(spy)
        self.store.spy_connections.append(spy)
        return spy

    def run(self, action):
        conn = self._raw_connect()
        try:
            result = action(conn)
            conn.commit()
            return result
        finally:
            conn.close()

    def service(self, action):
        return self.run(lambda conn: action(DeviceRegistryService(conn, admin_verifier=OkVerifier())))

    def active(self, device_id=DEVICE_ID, level=2, secret=SECRET):
        def build(service):
            service.request_registration(device_id, "단말", secret)
            service.approve(device_id, "승인", level, "pw")
            return service.issue_credential(device_id, secret).device_token

        return self.service(build)

    def doc(self, level=1, chunks=3, status="REGISTERED", name=None, version="1"):
        def insert(conn):
            n = conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0]
            nm = name or f"문서{n}"
            cur = conn.execute(
                """INSERT INTO documents(doc_name, version, access_level, status, chunk_count, original_path, file_hash,
                   uploaded_at) VALUES (?, ?, ?, ?, ?, 'p', 'h', '2026-01-01T00:00:00')""",
                (nm, version, level, status, chunks),
            )
            if status == "REGISTERED":
                DbVersionLedger.bump(conn, "DOC_ADDED", doc_id=cur.lastrowid)
            return cur.lastrowid, nm

        doc_id, nm = self.run(insert)
        self.store.docs[doc_id] = [
            ChunkWithVector(
                chunk_id=f"{doc_id}-{i:05d}", doc_id=doc_id, doc_name=nm, version=version, page=i + 1,
                section=f"섹션{i}", access_level=level, equipment="공통", text=f"본문 {i}", chunk_seq=i,
                embedding=unit_vec(doc_id * 1000 + i),
            )
            for i in range(chunks)
        ]
        return doc_id

    def snapshot(self):
        conn = self._raw_connect()
        try:
            return {
                t: [tuple(r) for r in conn.execute(f"SELECT * FROM {t} ORDER BY 1").fetchall()]
                for t in ("devices", "documents", "db_versions", "server_settings")
            }
        finally:
            conn.close()

    def chunks(self, token, doc_id, offset=0, limit=200, query=None, **kwargs):
        headers = {"Authorization": f"Bearer {token}"} if token is not None else {}
        q = query if query is not None else f"offset={offset}&limit={limit}"
        return self.client.get(f"/api/v1/sync/documents/{doc_id}/chunks?{q}", headers=headers, **kwargs)


@pytest.fixture
def env(tmp_path, monkeypatch):
    db_path = tmp_path / "server.sqlite3"
    conn = connect_database(db_path)
    conn.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))
    conn.close()
    return Env(db_path, monkeypatch)


def _assert_error(response, status, code):
    assert response.status_code == status, response.text
    body = response.json()
    assert body["code"] == code.value
    assert isinstance(body["message"], str) and body["message"]
    return body["message"]


def _assert_detail_503(response):
    assert response.status_code == 503, response.text
    body = response.json()
    assert body["detail"] and "code" not in body
    return body["detail"]


# ---------------------------------------------------------------- 정상 응답

def test_pages_are_gzip_json_with_headers(env, monkeypatch):
    token = env.active(level=2)
    d = env.doc(level=1, chunks=450)
    spy_calls = []
    original = device_routes.encode_page_gzip
    monkeypatch.setattr(device_routes, "encode_page_gzip", lambda page: spy_calls.append(page) or original(page))
    pages = []
    for off in (0, 200, 400):
        response = env.chunks(token, d, off, 200)
        assert response.status_code == 200, response.text
        assert response.headers["content-encoding"] == "gzip"
        assert response.headers["content-type"].startswith("application/json")
        assert response.headers["cache-control"] == "no-store"
        pages.append(ChunkPage.model_validate_json(response.content))     # httpx가 gzip을 풀어 준 본문
    assert len(spy_calls) == 3
    assert [len(p.items) for p in pages] == [200, 200, 50]
    assert all(p.total == 450 and p.doc_id == d for p in pages)
    assert [i.chunk_seq for p in pages for i in p.items] == list(range(450))


def test_empty_cases_do_not_call_the_vector_store(env):
    token = env.active()
    d = env.doc(level=1, chunks=0)
    page = ChunkPage.model_validate_json(env.chunks(token, d, 0, 200).content)
    assert (page.total, page.items) == (0, [])
    full = env.doc(level=1, chunks=3)
    past = ChunkPage.model_validate_json(env.chunks(token, full, 3, 200).content)
    assert (past.total, past.offset, past.items) == (3, 3, [])
    assert env.store.calls == []


def test_oversized_limit_is_cut_not_rejected(env):
    token = env.active()
    d = env.doc(level=1, chunks=1200)
    response = env.chunks(token, d, 5, 5000)
    assert response.status_code == 200
    page = ChunkPage.model_validate_json(response.content)
    assert page.offset == 5 and len(page.items) == chunk_package_exporter.MAX_PAGE_LIMIT


# ---------------------------------------------------------------- 입력 검사

@pytest.mark.parametrize("doc_id", [
    "0", "-1", "abc", str(2**63), "１２", "+5", "1_000", "%2012", "1.5",
    "1" * 5000,                       # int()의 4300자리 한도가 ValueError→500이 되지 않는다
    "0" * 5000, "9" * 20,             # 길이 상한 밖
    "007", "0" * 19 + "7", "0" * 20 + "7",   # 선행 0은 길이와 무관하게 모두 거절(정규형만)
    "²",                              # isdigit()는 참이지만 ASCII 숫자가 아니다
])
def test_bad_doc_id_is_422_without_touching_anything(env, doc_id):
    token = env.active()
    env.doc(level=1)
    response = env.chunks(token, doc_id, 0, 10)
    _assert_error(response, 422, ErrorCode.INVALID_INPUT)
    assert env.opened == [] and env.store.calls == []


def test_doc_id_upper_bound_is_a_valid_form_and_a_missing_document_is_404(env):
    # 정규형 상한(2**63-1)은 형식 검사를 통과한다. 없는 문서라 404(422가 아님).
    token = env.active()
    _assert_error(env.chunks(token, str(2**63 - 1), 0, 10), 404, ErrorCode.NOT_FOUND)


@pytest.mark.parametrize("query", [
    f"offset={2**63}&limit=10", "offset=" + "9" * 5000 + "&limit=10", "offset=0&limit=" + "9" * 5000,
])
def test_huge_numbers_in_query_are_422_without_touching_anything(env, query):
    token = env.active()
    d = env.doc(level=1)
    _assert_error(env.chunks(token, d, query=query), 422, ErrorCode.INVALID_INPUT)
    assert env.opened == [] and env.store.calls == []


def test_offset_upper_bound_gives_an_empty_page_and_a_huge_limit_is_clipped(env):
    token = env.active()
    d = env.doc(level=1, chunks=3)
    page = env.chunks(token, d, query=f"offset={2**63 - 1}&limit=10")
    assert page.status_code == 200 and page.json()["items"] == [] and page.json()["total"] == 3
    clipped = env.chunks(token, d, query=f"offset=0&limit={2**63}")
    assert clipped.status_code == 200 and len(clipped.json()["items"]) == 3


@pytest.mark.parametrize("query", [
    "limit=10", "offset=0", "offset=-1&limit=10", "offset=x&limit=10", "offset=1.5&limit=10",
    "offset=0&limit=0", "offset=0&limit=-3", "offset=0&limit=x", "offset=0&limit=10&extra=1", "",
])
def test_bad_query_is_422_without_touching_anything(env, query):
    token = env.active()
    d = env.doc(level=1)
    response = env.chunks(token, d, query=query)
    _assert_error(response, 422, ErrorCode.INVALID_INPUT)
    assert env.opened == [] and env.store.calls == []


# ---------------------------------------------------------------- 인증

@pytest.mark.parametrize("header", [None, "Basic abc", "Bearer", "Bearer wrong-token"])
def test_missing_and_wrong_tokens_get_401_and_authentication_comes_first(env, header):
    env.active()
    d = env.doc(level=1)
    before = env.snapshot()
    headers = {"Authorization": header} if header else {}
    for path in (f"{d}/chunks?offset=0&limit=10", "abc/chunks?offset=x"):
        response = env.client.get(f"/api/v1/sync/documents/{path}", headers=headers)
        _assert_error(response, 401, ErrorCode.TOKEN_INVALID)
    assert env.snapshot() == before and env.opened == [] and env.store.calls == []


def test_pending_device_has_no_token_so_401(env):
    env.service(lambda s: s.request_registration(DEVICE_ID, "단말", SECRET))
    d = env.doc(level=1)
    _assert_error(env.chunks("anything", d), 401, ErrorCode.TOKEN_INVALID)


def test_suspended_token_gets_403_with_code(env):
    token = env.active()
    d = env.doc(level=1)
    env.service(lambda s: s.suspend(DEVICE_ID, "pw"))
    assert _assert_error(env.chunks(token, d), 403, ErrorCode.DEVICE_SUSPENDED) == SUSPENDED_MESSAGE
    assert env.opened == [] and env.store.calls == []


def test_missing_verifier_database_and_vector_store_are_503_detail(env):
    token = env.active()
    d = env.doc(level=1)
    env.app.state.vector_store = None
    detail_store = _assert_detail_503(env.chunks(token, d))
    env.app.state.database_path = None
    detail_db = _assert_detail_503(env.chunks(token, d))
    assert detail_store != detail_db and env.opened == []
    env.app.state.device_token_verifier = None
    _assert_detail_503(env.chunks(token, d))


def test_missing_components_are_logged_with_which_one(env, caplog):
    token = env.active()
    d = env.doc(level=1)
    env.app.state.vector_store = None
    with caplog.at_level(logging.WARNING, logger=ROUTE_LOG):
        env.chunks(token, d)
    assert any("vector_store" in r.getMessage() for r in caplog.records)


# ---------------------------------------------------------------- 거절은 404 하나

def test_unavailable_documents_all_answer_the_same_404(env, caplog):
    token = env.active(level=2)
    docs = [env.doc(level=1, status="PROCESSING"), env.doc(level=1, status="DELETING"), env.doc(level=3), 9999]
    messages = set()
    with caplog.at_level(logging.INFO, logger=ROUTE_LOG):
        for doc_id in docs:
            messages.add(_assert_error(env.chunks(token, doc_id), 404, ErrorCode.NOT_FOUND))
    assert messages == {NOT_AVAILABLE_MESSAGE}
    assert env.store.calls == []
    infos = [r for r in caplog.records if r.levelno == logging.INFO and r.name == ROUTE_LOG]
    assert len(infos) == 4 and all(DEVICE_ID in r.getMessage() for r in infos)


def test_same_and_lower_level_documents_are_served_and_downgrade_is_404(env):
    token = env.active(level=2)
    same, lower = env.doc(level=2), env.doc(level=1)
    assert env.chunks(token, same).status_code == 200 and env.chunks(token, lower).status_code == 200
    env.run(lambda c: c.execute("UPDATE devices SET access_level=1 WHERE device_id=?", (DEVICE_ID,)))
    _assert_error(env.chunks(token, same), 404, ErrorCode.NOT_FOUND)
    assert env.chunks(token, lower).status_code == 200


def _before_export(monkeypatch, action):
    original = ChunkPackageExporter.export_page

    def wrapped(self, device, doc_id, offset, limit):
        action()
        return original(self, device, doc_id, offset, limit)

    monkeypatch.setattr(ChunkPackageExporter, "export_page", wrapped)


def test_device_removed_after_authentication_gets_401_not_404(env, monkeypatch):
    token = env.active()
    d = env.doc(level=1)
    _before_export(monkeypatch, lambda: env.run(
        lambda c: c.execute("DELETE FROM devices WHERE device_id=?", (DEVICE_ID,))))
    assert _assert_error(env.chunks(token, d), 401, ErrorCode.TOKEN_INVALID) == TOKEN_REJECT_MESSAGE


def test_device_suspended_after_authentication_gets_403(env, monkeypatch):
    token = env.active()
    d = env.doc(level=1)
    _before_export(monkeypatch, lambda: env.service(lambda s: s.suspend(DEVICE_ID, "pw")))
    assert _assert_error(env.chunks(token, d), 403, ErrorCode.DEVICE_SUSPENDED) == SUSPENDED_MESSAGE


def test_exception_translation(env, monkeypatch):
    token = env.active()
    d = env.doc(level=1)
    for error, check in (
        (ChunkNotAvailable("x"), lambda r: _assert_error(r, 404, ErrorCode.NOT_FOUND)),
        (DeviceNotRegistered("x"), lambda r: _assert_error(r, 401, ErrorCode.TOKEN_INVALID)),
        (DeviceSuspended("x"), lambda r: _assert_error(r, 403, ErrorCode.DEVICE_SUSPENDED)),
    ):
        def boom(self, device, doc_id, offset, limit, _e=error):
            raise _e

        monkeypatch.setattr(ChunkPackageExporter, "export_page", boom)
        check(env.chunks(token, d))


# ---------------------------------------------------------------- 서버 쪽 오류

def test_data_violation_is_500_without_chunk_data(env):
    token = env.active()
    d = env.doc(level=1, chunks=3)
    env.store.docs[d][1].embedding[:] = 5.0          # 정규화 안 됨
    response = env.chunks(token, d, 0, 3)
    assert response.status_code == 500
    assert "본문" not in response.text and "embedding" not in response.text
    short = env.doc(level=1, chunks=3)
    env.store.docs[short] = env.store.docs[short][:1]
    assert env.chunks(token, short, 0, 3).status_code == 500


@pytest.mark.parametrize("error", [ValueError("등급 이상"), RuntimeError("x"), KeyError("k"), OSError("disk")])
def test_unexpected_errors_are_500_not_422(env, monkeypatch, error, caplog):
    token = env.active()
    d = env.doc(level=1)

    def boom(self, device, doc_id, offset, limit):
        raise error

    monkeypatch.setattr(ChunkPackageExporter, "export_page", boom)
    with caplog.at_level(logging.ERROR, logger=ROUTE_LOG):
        response = env.chunks(token, d)
    assert response.status_code == 500
    if isinstance(error, (ValueError, RuntimeError)):
        assert any(r.levelno == logging.ERROR and DEVICE_ID in r.getMessage() and str(d) in r.getMessage()
                   for r in caplog.records)


def test_vector_store_exception_is_500(env):
    token = env.active()
    d = env.doc(level=1)
    env.store.raises = RuntimeError("chroma down")
    assert env.chunks(token, d).status_code == 500


def test_chunk_data_invalid_is_not_logged_by_the_route(env, monkeypatch, caplog):
    token = env.active()
    d = env.doc(level=1)

    def boom(self, device, doc_id, offset, limit):
        raise ChunkDataInvalid("x")

    monkeypatch.setattr(ChunkPackageExporter, "export_page", boom)
    with caplog.at_level(logging.ERROR, logger=ROUTE_LOG):
        assert env.chunks(token, d).status_code == 500
    assert not [r for r in caplog.records if r.name == ROUTE_LOG]


def _busy():
    error = sqlite3.OperationalError("database is locked")
    error.sqlite_errorcode = sqlite3.SQLITE_BUSY
    return error


def test_busy_everywhere_is_503_other_operational_errors_500(env):
    token = env.active()
    d = env.doc(level=1)
    env.fail_on_connect = _busy()
    _assert_detail_503(env.chunks(token, d))
    env.fail_on_connect = sqlite3.OperationalError("unable to open database file")
    assert env.chunks(token, d).status_code == 500
    env.fail_on_connect = None
    env.fail_on_begin = _busy()            # export_page 안의 BEGIN
    _assert_detail_503(env.chunks(token, d))
    env.fail_on_begin = sqlite3.OperationalError("disk I/O error")
    assert env.chunks(token, d).status_code == 500


def test_write_lock_elsewhere_does_not_block_and_wait_is_below_device_timeout(env):
    token = env.active()
    d = env.doc(level=1)
    holder = env._raw_connect()
    holder.execute("BEGIN IMMEDIATE")
    try:
        started = time.monotonic()
        assert env.chunks(token, d).status_code == 200
        assert time.monotonic() - started < SYNC_CHUNK_DB_WAIT_S
    finally:
        holder.rollback()
        holder.close()
    assert env.timeouts == [SYNC_CHUNK_DB_WAIT_S] and SYNC_CHUNK_DB_WAIT_S < TIMEOUT_CHUNK


# ---------------------------------------------------------------- 연결·읽기 전용·로그

def test_connections_are_per_request_closed_and_vector_read_has_no_transaction(env):
    token = env.active()
    d = env.doc(level=1, chunks=5)
    for _ in range(2):
        assert env.chunks(token, d).status_code == 200
    _assert_error(env.chunks(token, 9999), 404, ErrorCode.NOT_FOUND)
    env.store.raises = RuntimeError("x")
    assert env.chunks(token, d).status_code == 500
    assert len(env.opened) == 4 and len({id(c) for c in env.opened}) == 4
    assert all(c.closed and c.in_transaction_at_close is False for c in env.opened)
    assert env.store.in_tx_at_call == [False, False, False]


def test_route_is_read_only_and_leaves_other_devices_alone(env):
    token = env.active(DEVICE_ID, level=2)
    env.active(OTHER_ID, level=1, secret="b" * 64)
    d = env.doc(level=1, chunks=5)
    before = env.snapshot()
    assert env.chunks(token, d).status_code == 200
    assert env.snapshot() == before


def test_logs_have_no_token_or_chunk_text_and_success_is_quiet(env, caplog):
    token = env.active()
    d = env.doc(level=1, chunks=5)
    with caplog.at_level(logging.DEBUG):
        assert env.chunks(token, d).status_code == 200
    assert token not in caplog.text and "본문 0" not in caplog.text
    assert not [r for r in caplog.records if r.name.startswith("ondevice_rag.server.api") and r.levelno >= logging.INFO]


def test_concurrent_requests_judge_each_device_by_its_own_level(env):
    high = env.active(DEVICE_ID, level=3)
    low = env.active(OTHER_ID, level=1, secret="b" * 64)
    d = env.doc(level=3, chunks=10)
    results: dict[str, int] = {}

    def go(name, token):
        results[name] = env.chunks(token, d).status_code

    threads = [threading.Thread(target=go, args=(n, t)) for n, t in (("high", high), ("low", low))]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert results == {"high": 200, "low": 404}


# ---------------------------------------------------------------- 단말기 ServerApiClient와의 계약

def _device_client(env, token):
    def forward(request: httpx.Request) -> httpx.Response:
        response = env.client.request(
            request.method, request.url.raw_path.decode("ascii"),
            headers={k: v for k, v in request.headers.items() if k.lower() != "host"},
            content=request.content,
        )
        headers = {k: v for k, v in response.headers.items() if k.lower() != "content-length"}
        content = response.content
        if headers.get("content-encoding") == "gzip":    # TestClient가 이미 푼 본문을 다시 gzip으로 되돌려 실제 전송을 흉내
            content = gzip.compress(content)
        return httpx.Response(response.status_code, headers=headers, content=content)

    return ServerApiClient("https://server.test", lambda: token, transport=httpx.MockTransport(forward))


def test_server_api_client_downloads_all_pages_and_maps_errors(env):
    token = env.active(level=2)
    d = env.doc(level=1, chunks=450)
    with _device_client(env, token) as api:
        items, offset = [], 0
        while True:
            page = api.download_chunk_page(d, offset, 200)
            items += page.items
            offset += len(page.items)
            if offset >= page.total:
                break
        assert [i.chunk_seq for i in items] == list(range(450))
        with pytest.raises(ServerApiError) as missing:
            api.download_chunk_page(9999, 0, 200)
        assert (missing.value.status, missing.value.code) == (404, ErrorCode.NOT_FOUND)
        env.store.raises = RuntimeError("x")
        with pytest.raises(ServerApiError) as broken:
            api.download_chunk_page(d, 0, 200)
        assert broken.value.status == 500
        env.store.raises = None
        env.app.state.vector_store = None
        with pytest.raises(ServerApiError) as unavailable:
            api.download_chunk_page(d, 0, 200)
        assert (unavailable.value.status, unavailable.value.code) == (503, None)
    with _device_client(env, "wrong-token") as api:
        with pytest.raises(ServerApiError) as rejected:
            api.download_chunk_page(d, 0, 200)
        assert (rejected.value.status, rejected.value.code) == (401, ErrorCode.TOKEN_INVALID)
    env.service(lambda s: s.suspend(DEVICE_ID, "pw"))
    with _device_client(env, token) as api:
        with pytest.raises(DeviceRejected):
            api.download_chunk_page(d, 0, 200)


def test_plan_chunk_count_matches_page_total_and_out_of_level_docs_are_404(env):
    from ondevice_rag.server.api.device_routes import router as _router  # noqa: F401  (I-08 라우트도 같은 router)

    token = env.active(level=2)
    env.run(lambda c: ServerSettingsRepository(c).set("embedding_model_id", MODEL))
    ok = env.doc(level=1, chunks=7)
    high = env.doc(level=3, chunks=4)
    plan = env.client.post(api_paths.SYNC_PLAN, headers={"Authorization": f"Bearer {token}"}, json={
        "db_version": 0, "doc_ids": [], "applied_level": 2, "rules_version": None, "embedding_model_id": MODEL,
    })
    assert plan.status_code == 200
    entries = {e["doc_id"]: e for e in plan.json()["add"]}
    assert set(entries) == {ok}
    page = ChunkPage.model_validate_json(env.chunks(token, ok, 0, 200).content)
    assert page.total == entries[ok]["chunk_count"] == 7
    assert [i.chunk_seq for i in page.items] == list(range(7))
    _assert_error(env.chunks(token, high), 404, ErrorCode.NOT_FOUND)


# ---------------------------------------------------------------- 라우트 등록·조립

def test_route_is_registered_as_get_only_on_the_authenticated_router():
    routes = [r for r in router.routes if getattr(r, "path", None) == api_paths.SYNC_CHUNKS]
    assert len(routes) == 1 and routes[0].methods == {"GET"}
    assert type(routes[0]).__name__ == "APIRoute"


def _has_multipart() -> bool:
    try:
        import python_multipart  # noqa: F401
    except ImportError:
        try:
            from multipart.multipart import parse_options_header  # noqa: F401
        except ImportError:
            return False
    return True


@pytest.mark.skipif(not _has_multipart(), reason="python-multipart 미설치(server.main import 불가)")
def test_create_app_serves_chunks(tmp_path):
    from ondevice_rag.server.main import create_app

    cfg = tmp_path / "config"
    cfg.mkdir()
    (cfg / "config.yaml").write_text(
        "paths:\n  data_root: var/\nserver:\n  cookie_secure: false\ningest:\n  min_chars_per_page: 20\n",
        encoding="utf-8",
    )
    db_path = tmp_path / "var" / "db" / "server.sqlite3"
    verifier = PerRequestDeviceTokenVerifier(lambda: connect_database(db_path, timeout=10.0, check_same_thread=False))
    store = FakeStore()
    app = create_app(config_dir=cfg, database_path=db_path, data_root=tmp_path / "var",
                     device_token_verifier=verifier, vector_store=store)
    with TestClient(app) as client:
        body = {"device_id": DEVICE_ID, "device_name": "단말", "reg_secret": SECRET}
        assert client.post(api_paths.DEVICE_REGISTER, json=body).status_code == 200
        conn = connect_database(db_path)
        DeviceRepository(conn).approve(DEVICE_ID, "승인", 2)
        cur = conn.execute(
            """INSERT INTO documents(doc_name, version, access_level, status, chunk_count, original_path, file_hash,
               uploaded_at) VALUES ('문서', '1', 1, 'REGISTERED', 2, 'p', 'h', '2026-01-01T00:00:00')""")
        doc_id = cur.lastrowid
        conn.commit()
        conn.close()
        store.docs[doc_id] = [
            ChunkWithVector(chunk_id=f"{doc_id}-{i:05d}", doc_id=doc_id, doc_name="문서", version="1", page=1,
                            section="s", access_level=1, equipment="공통", text="t", chunk_seq=i,
                            embedding=unit_vec(i))
            for i in range(2)
        ]
        token = client.post(api_paths.DEVICE_CREDENTIAL.format(device_id=DEVICE_ID),
                            json={"reg_secret": SECRET}).json()["device_token"]
        url = f"/api/v1/sync/documents/{doc_id}/chunks?offset=0&limit=10"
        response = client.get(url, headers={"Authorization": f"Bearer {token}"})
        assert response.status_code == 200 and response.headers["content-encoding"] == "gzip"
        assert len(ChunkPage.model_validate_json(response.content).items) == 2
        assert client.get(url).status_code == 401
