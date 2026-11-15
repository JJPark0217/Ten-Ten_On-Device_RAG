"""ChunkPackageExporter.export_page 시험(S-34). 실제 schema.sql + 가짜 VectorStore. 설계: docs/S-34_export_page_구현_설계.md."""
from __future__ import annotations

import base64
import gzip
import logging
import sqlite3

import numpy as np
import pytest

from ondevice_rag.ragcore.database import connect_database
from ondevice_rag.ragcore.domain.api_schemas import ChunkPage
from ondevice_rag.ragcore.domain.enums import DeviceStatus
from ondevice_rag.ragcore.domain.objects import ChunkWithVector
from ondevice_rag.server.devices.device_registry_service import DeviceNotRegistered, DeviceRegistryService
from ondevice_rag.server.devices.device_token_verifier import DeviceIdentity, DeviceSuspended
from ondevice_rag.server.sync import chunk_package_exporter as module
from ondevice_rag.server.sync.chunk_package_exporter import (
    MAX_PAGE_LIMIT,
    ChunkDataInvalid,
    ChunkNotAvailable,
    ChunkPackageExporter,
    encode_page_gzip,
)

DID = "123e4567-e89b-42d3-a456-426614174000"
SECRET = "a" * 64
LOGGER = "ondevice_rag.server.sync.chunk_package_exporter"
DIM = 8


class OkVerifier:
    def verify_password(self, password: str) -> bool:
        return True


def unit_vec(seed: int, dim: int = DIM) -> np.ndarray:
    rng = np.random.default_rng(seed)
    v = rng.normal(size=dim).astype(np.float32)
    return (v / np.linalg.norm(v)).astype(np.float32)


class FakeStore:
    """VectorStore 포트의 export_chunks_of_document만 가진 가짜. on_export는 호출 순간 실행된다."""

    def __init__(self, conn=None) -> None:
        self.docs: dict[int, list[ChunkWithVector]] = {}
        self.calls: list[tuple] = []
        self.on_export = None
        self.conn = conn
        self.in_tx_at_call: list[bool] = []

    def export_chunks_of_document(self, doc_id, offset, limit, collection=None):
        self.calls.append((doc_id, offset, limit, collection))
        if self.conn is not None:
            self.in_tx_at_call.append(self.conn.in_transaction)
        if self.on_export:
            self.on_export()
        return list(self.docs.get(doc_id, []))[offset:offset + limit]


@pytest.fixture
def conn(tmp_path, schema_sql):
    """다른 연결(재확인·잠금 시험)이 필요해 메모리 DB 대신 파일 DB를 쓴다."""
    connection = connect_database(str(tmp_path / "server.db"))
    connection.executescript(schema_sql)
    yield connection
    connection.close()


@pytest.fixture
def store(conn) -> FakeStore:
    return FakeStore(conn)


@pytest.fixture
def exporter(conn, store) -> ChunkPackageExporter:
    return ChunkPackageExporter(conn, store)


@pytest.fixture
def registry(conn) -> DeviceRegistryService:
    return DeviceRegistryService(conn, admin_verifier=OkVerifier())


def _active(registry, level=2, did=DID) -> None:
    registry.request_registration(did, "단말", SECRET)
    registry.approve(did, "승인", level, "pw")
    registry.issue_credential(did, SECRET)


def _doc(conn, store=None, level=1, status="REGISTERED", chunks=3, name=None, version="1", fill=True) -> int:
    n = conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0]
    name = name or f"문서{n}"
    cur = conn.execute(
        """INSERT INTO documents(doc_name, version, access_level, status, chunk_count, original_path, file_hash, uploaded_at)
           VALUES (?, ?, ?, ?, ?, 'p', 'h', '2026-01-01T00:00:00')""",
        (name, version, level, status, chunks),
    )
    conn.commit()
    doc_id = cur.lastrowid
    if store is not None and fill:
        store.docs[doc_id] = [
            ChunkWithVector(
                chunk_id=f"{doc_id}-{i:05d}", doc_id=doc_id, doc_name=name, version=version, page=i + 1,
                section=f"섹션{i}", access_level=level, equipment="공통", text=f"본문 {i}", chunk_seq=i,
                embedding=unit_vec(doc_id * 1000 + i),
            )
            for i in range(chunks)
        ]
    return doc_id


def _ident(did=DID, level=2) -> DeviceIdentity:
    return DeviceIdentity(did, DeviceStatus.ACTIVE, level, None, False, 0)


def _set_level(conn, level, did=DID) -> None:
    conn.execute("UPDATE devices SET access_level = ? WHERE device_id = ?", (level, did))
    conn.commit()


@pytest.fixture
def ready(conn, registry):
    _active(registry, level=2)


# ---------------------------------------------------------------- 1~3 정상·필드·빈 문서

def test_pages_cover_all_chunks_in_order(conn, store, exporter, ready):
    d = _doc(conn, store, level=1, chunks=450)
    pages = [exporter.export_page(_ident(), d, off, 200) for off in (0, 200, 400)]
    assert [len(p.items) for p in pages] == [200, 200, 50]
    assert all(p.total == 450 and p.doc_id == d for p in pages)
    assert [p.offset for p in pages] == [0, 200, 400]
    assert [i.chunk_seq for p in pages for i in p.items] == list(range(450))
    assert store.calls[0] == (d, 0, 200, "manual_chunks")


def test_item_fields_and_embedding_roundtrip(conn, store, exporter, ready):
    d = _doc(conn, store, level=1, chunks=2, name="매뉴얼", version="1.2")
    page = exporter.export_page(_ident(), d, 0, 10)
    src = store.docs[d]
    for item, s in zip(page.items, src):
        assert (item.chunk_id, item.text, item.doc_id, item.doc_name, item.version, item.page, item.section,
                item.access_level, item.equipment, item.chunk_seq) == (
            s.chunk_id, s.text, s.doc_id, s.doc_name, s.version, s.page, s.section, s.access_level,
            s.equipment, s.chunk_seq)
        raw = base64.b64decode(item.embedding)
        assert raw == s.embedding.astype("<f4").tobytes()
        assert np.array_equal(np.frombuffer(raw, dtype="<f4"), s.embedding)


def test_zero_chunk_document_and_offset_past_end(conn, store, exporter, ready):
    d = _doc(conn, store, level=1, chunks=0)
    assert exporter.export_page(_ident(), d, 0, 200) == ChunkPage(doc_id=d, offset=0, total=0, items=[])
    d2 = _doc(conn, store, level=1, chunks=3)
    page = exporter.export_page(_ident(), d2, 3, 200)
    assert page.items == [] and page.total == 3 and page.offset == 3
    assert exporter.export_page(_ident(), d2, 99, 200).items == []
    assert store.calls == []


# ---------------------------------------------------------------- 4~5 권한·상태

def test_access_level_boundary(conn, store, exporter, ready):
    high = _doc(conn, store, level=3)
    same = _doc(conn, store, level=2)
    low = _doc(conn, store, level=1)
    with pytest.raises(ChunkNotAvailable):
        exporter.export_page(_ident(), high, 0, 10)
    assert store.calls == []
    assert len(exporter.export_page(_ident(), same, 0, 10).items) == 3
    assert len(exporter.export_page(_ident(), low, 0, 10).items) == 3


def test_uses_current_record_level_not_identity(conn, store, exporter, ready):
    d3 = _doc(conn, store, level=3)
    d1 = _doc(conn, store, level=1)
    # 인증 시점 값이 높아도 레코드의 낮은 값이 이긴다
    with pytest.raises(ChunkNotAvailable):
        exporter.export_page(_ident(level=3), d3, 0, 10)
    # 인증 시점 값이 낮아도 레코드가 높으면 통과
    _set_level(conn, 3)
    assert len(exporter.export_page(_ident(level=1), d3, 0, 10).items) == 3
    # 하향 뒤에는 다시 막힌다
    _set_level(conn, 1)
    with pytest.raises(ChunkNotAvailable):
        exporter.export_page(_ident(level=3), d3, 0, 10)
    assert len(exporter.export_page(_ident(), d1, 0, 10).items) == 3


def test_applied_level_is_ignored(conn, store, exporter, ready):
    d = _doc(conn, store, level=2)
    conn.execute("UPDATE devices SET applied_level = 1 WHERE device_id = ?", (DID,))
    conn.commit()
    ident = DeviceIdentity(DID, DeviceStatus.ACTIVE, 2, 1, False, 0)
    assert len(exporter.export_page(ident, d, 0, 10).items) == 3


def test_document_states_are_indistinguishable(conn, store, exporter, ready):
    ids = [
        _doc(conn, store, level=3),
        _doc(conn, store, level=1, status="PROCESSING"),
        _doc(conn, store, level=1, status="DELETING"),
        9999,
    ]
    messages = set()
    for d in ids:
        with pytest.raises(ChunkNotAvailable) as e:
            exporter.export_page(_ident(), d, 0, 10)
        messages.add(str(e.value))
    assert len(messages) == 1
    assert str(next(iter(messages))) == module.NOT_AVAILABLE_MESSAGE
    assert store.calls == []


def test_device_states(conn, store, exporter, registry, ready):
    d = _doc(conn, store, level=1)
    with pytest.raises(DeviceNotRegistered):
        exporter.export_page(_ident("other-device"), d, 0, 10)
    conn.execute("UPDATE devices SET wipe_required = 1, wipe_seq = 1 WHERE device_id = ?", (DID,))
    conn.commit()
    assert len(exporter.export_page(_ident(), d, 0, 10).items) == 3   # wipe 중에도 정상
    conn.execute("UPDATE devices SET status = 'SUSPENDED' WHERE device_id = ?", (DID,))
    conn.commit()
    with pytest.raises(DeviceSuspended):
        exporter.export_page(_ident(), d, 0, 10)


# ---------------------------------------------------------------- 6 재확인

def test_recheck_blocks_when_deleting_during_export(conn, store, exporter, ready, tmp_path):
    d = _doc(conn, store, level=1)
    other = connect_database(conn_path(conn))

    def delete_midway():
        other.execute("UPDATE documents SET status='DELETING' WHERE doc_id=?", (d,))
        other.commit()

    store.on_export = delete_midway
    with pytest.raises(ChunkNotAvailable):
        exporter.export_page(_ident(), d, 0, 10)
    other.close()


def test_recheck_blocks_when_level_lowered_during_export(conn, store, exporter, ready):
    d = _doc(conn, store, level=2)
    other = connect_database(conn_path(conn))

    def lower():
        other.execute("UPDATE devices SET access_level=1 WHERE device_id=?", (DID,))
        other.commit()

    store.on_export = lower
    with pytest.raises(ChunkNotAvailable):
        exporter.export_page(_ident(), d, 0, 10)
    other.close()


def test_recheck_wins_over_short_page(conn, store, exporter, ready):
    """삭제 중 chunk가 모자라게 돌아와도 ChunkDataInvalid가 아니라 ChunkNotAvailable(재확인이 먼저)."""
    d = _doc(conn, store, level=1, chunks=5)
    other = connect_database(conn_path(conn))

    def delete_and_shrink():
        other.execute("UPDATE documents SET status='DELETING' WHERE doc_id=?", (d,))
        other.commit()
        store.docs[d] = store.docs[d][:1]

    store.on_export = delete_and_shrink
    with pytest.raises(ChunkNotAvailable):
        exporter.export_page(_ident(), d, 0, 10)
    other.close()


def conn_path(conn) -> str:
    return conn.execute("PRAGMA database_list").fetchone()["file"]


# ---------------------------------------------------------------- 7 데이터 이상

def _mutate(store, d, i, **changes):
    from dataclasses import replace
    store.docs[d][i] = replace(store.docs[d][i], **changes)


def _expect_invalid(exporter, d, caplog, offset=0, limit=10):
    with caplog.at_level(logging.ERROR, logger=LOGGER):
        with pytest.raises(ChunkDataInvalid):
            exporter.export_page(_ident(), d, offset, limit)
    assert any(r.levelno == logging.ERROR for r in caplog.records)


def test_short_and_long_pages_are_invalid(conn, store, exporter, ready, caplog):
    d = _doc(conn, store, level=1, chunks=5)
    store.docs[d] = store.docs[d][:3]
    _expect_invalid(exporter, d, caplog)
    d2 = _doc(conn, store, level=1, chunks=2)
    store.docs[d2] = store.docs[d2] + store.docs[d2]
    caplog.clear()
    with pytest.raises(ChunkDataInvalid):
        exporter.export_page(_ident(), d2, 0, 10)


@pytest.mark.parametrize("field,value", [
    ("doc_id", 777), ("doc_name", "다른이름"), ("version", "9"), ("access_level", 1),
])
def test_item_metadata_mismatch_is_invalid(conn, store, exporter, ready, caplog, field, value):
    d = _doc(conn, store, level=2, chunks=2, name="이름", version="1")
    _mutate(store, d, 1, **{field: value})
    _expect_invalid(exporter, d, caplog)


def test_chunk_seq_must_equal_offset_plus_index(conn, store, exporter, ready, caplog):
    d = _doc(conn, store, level=1, chunks=6)
    _mutate(store, d, 3, chunk_seq=2)           # 중복
    _expect_invalid(exporter, d, caplog, limit=6)
    d2 = _doc(conn, store, level=1, chunks=6)
    store.docs[d2][0], store.docs[d2][1] = store.docs[d2][1], store.docs[d2][0]   # 역순
    with pytest.raises(ChunkDataInvalid):
        exporter.export_page(_ident(), d2, 0, 6)
    d3 = _doc(conn, store, level=1, chunks=6)
    for i in range(6):                           # 0부터가 아니라 1부터 번호가 붙은 문서
        _mutate(store, d3, i, chunk_seq=i + 1)
    with pytest.raises(ChunkDataInvalid):
        exporter.export_page(_ident(), d3, 0, 6)
    # 두 번째 페이지도 offset 기준
    d4 = _doc(conn, store, level=1, chunks=6)
    assert [i.chunk_seq for i in exporter.export_page(_ident(), d4, 3, 3).items] == [3, 4, 5]


@pytest.mark.parametrize("bad", [
    np.array([np.nan] + [0.0] * (DIM - 1), dtype=np.float32),
    np.array([np.inf] + [0.0] * (DIM - 1), dtype=np.float32),
    np.zeros(DIM, dtype=np.float32),
    (unit_vec(1) * 2).astype(np.float32),
    np.zeros(0, dtype=np.float32),
    np.ones((2, 2), dtype=np.float32) / 2,
])
def test_bad_embedding_is_invalid(conn, store, exporter, ready, caplog, bad):
    d = _doc(conn, store, level=1, chunks=2)
    _mutate(store, d, 1, embedding=bad)
    _expect_invalid(exporter, d, caplog)


def test_dimension_mismatch_within_page_is_invalid(conn, store, exporter, ready, caplog):
    d = _doc(conn, store, level=1, chunks=2)
    _mutate(store, d, 1, embedding=unit_vec(5, dim=DIM + 4))
    _expect_invalid(exporter, d, caplog)


def test_invalid_version_document_is_invalid(conn, store, exporter, ready, caplog):
    d = _doc(conn, store, level=1, chunks=2, version="v1.2")
    _expect_invalid(exporter, d, caplog)


def test_invalid_data_sends_nothing_even_if_other_items_ok(conn, store, exporter, ready):
    d = _doc(conn, store, level=1, chunks=3)
    _mutate(store, d, 2, embedding=np.zeros(DIM, dtype=np.float32))
    with pytest.raises(ChunkDataInvalid):
        exporter.export_page(_ident(), d, 0, 3)


# ---------------------------------------------------------------- 8 입력 검사·limit 상한

@pytest.mark.parametrize("args", [
    (1, 0, 0), (1, 0, -1), (1, 0, True), (1, 0, 1.5), (1, -1, 10), (1, True, 10), (0, 0, 10), (-1, 0, 10),
    ("1", 0, 10), (True, 0, 10),
])
def test_bad_arguments(conn, store, exporter, ready, args):
    _doc(conn, store, level=1)
    with pytest.raises(ValueError):
        exporter.export_page(_ident(), *args)
    assert store.calls == []


@pytest.mark.parametrize("did", ["", None, 5])
def test_bad_device_id(conn, store, exporter, ready, did):
    d = _doc(conn, store, level=1)
    with pytest.raises(ValueError):
        exporter.export_page(DeviceIdentity(did, DeviceStatus.ACTIVE, 2, None, False, 0), d, 0, 10)


def test_limit_above_max_is_clamped_not_rejected(conn, store, ready):
    d = _doc(conn, store, level=1, chunks=12)
    exporter = ChunkPackageExporter(conn, store, max_limit=5)
    page = exporter.export_page(_ident(), d, 4, 100)
    assert page.offset == 4 and page.total == 12 and len(page.items) == 5
    assert [i.chunk_seq for i in page.items] == [4, 5, 6, 7, 8]
    assert store.calls[-1] == (d, 4, 5, "manual_chunks")
    assert len(exporter.export_page(_ident(), d, 0, 5).items) == 5      # 상한과 같으면 그대로
    assert MAX_PAGE_LIMIT == 1000


def test_custom_collection(conn, store, ready):
    d = _doc(conn, store, level=1)
    ChunkPackageExporter(conn, store, collection="abc").export_page(_ident(), d, 0, 10)
    assert store.calls[0][3] == "abc"


# ---------------------------------------------------------------- 9~11 연결·읽기 전용

def test_open_transaction_rejected(conn, store, exporter, ready):
    d = _doc(conn, store, level=1)
    conn.execute("BEGIN")
    with pytest.raises(RuntimeError):
        exporter.export_page(_ident(), d, 0, 10)
    conn.rollback()


def test_no_open_transaction_after_calls(conn, store, exporter, ready):
    d = _doc(conn, store, level=1)
    exporter.export_page(_ident(), d, 0, 10)
    assert not conn.in_transaction
    for args in [(9999, 0, 10), (d, 0, 0)]:
        with pytest.raises((ChunkNotAvailable, ValueError)):
            exporter.export_page(_ident(), *args)
        assert not conn.in_transaction
    with pytest.raises(DeviceNotRegistered):
        exporter.export_page(_ident("nobody"), d, 0, 10)
    assert not conn.in_transaction
    _mutate(store, d, 0, embedding=np.zeros(DIM, dtype=np.float32))
    with pytest.raises(ChunkDataInvalid):
        exporter.export_page(_ident(), d, 0, 10)
    assert not conn.in_transaction


def test_vector_store_called_outside_transaction(conn, store, exporter, ready):
    d = _doc(conn, store, level=1)
    exporter.export_page(_ident(), d, 0, 10)
    assert store.in_tx_at_call == [False]


def test_read_only(conn, store, exporter, ready):
    d = _doc(conn, store, level=1)
    snap = lambda: [conn.execute(f"SELECT * FROM {t}").fetchall() for t in ("devices", "documents", "db_versions")]
    before = [[tuple(r) for r in rows] for rows in snap()]
    changes = conn.total_changes
    exporter.export_page(_ident(), d, 0, 10)
    assert conn.total_changes == changes
    assert [[tuple(r) for r in rows] for rows in snap()] == before


def test_works_while_other_connection_holds_write_lock(conn, store, exporter, ready):
    d = _doc(conn, store, level=1)
    other = connect_database(conn_path(conn))
    other.execute("BEGIN IMMEDIATE")
    try:
        assert len(exporter.export_page(_ident(), d, 0, 10).items) == 3
    finally:
        other.rollback()
        other.close()


# ---------------------------------------------------------------- 12~13 gzip·모델

def test_gzip_roundtrip_and_determinism(conn, store, exporter, ready):
    d = _doc(conn, store, level=1, chunks=200)
    page = exporter.export_page(_ident(), d, 0, 200)
    body = encode_page_gzip(page)
    assert body[:2] == b"\x1f\x8b"
    assert ChunkPage.model_validate_json(gzip.decompress(body)) == page
    assert encode_page_gzip(page) == body
    assert len(body) < len(page.model_dump_json().encode())


def test_empty_page_gzip(conn, store, exporter, ready):
    d = _doc(conn, store, level=1, chunks=0)
    page = exporter.export_page(_ident(), d, 0, 200)
    assert ChunkPage.model_validate_json(gzip.decompress(encode_page_gzip(page))) == page


def test_gzip_header_mtime_is_zero_so_bytes_do_not_depend_on_time(monkeypatch):
    import time

    page = ChunkPage(doc_id=1, offset=0, total=0, items=[])
    monkeypatch.setattr(time, "time", lambda: 1_000_000_000.0)
    a = encode_page_gzip(page)
    monkeypatch.setattr(time, "time", lambda: 2_000_000_000.0)
    b = encode_page_gzip(page)
    assert a == b
    assert a[4:8] == b"\x00\x00\x00\x00"      # gzip 헤더 MTIME
