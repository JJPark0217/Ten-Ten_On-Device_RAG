"""LocalIndexSwitcher.stage_document(D-24) 테스트. 실제 schema.sql을 적용한 파일 DB와 FakeVectorStore를 쓴다."""
from __future__ import annotations

import base64

import numpy as np
import pytest

from ondevice_rag.device.storage.device_settings_repository import DeviceSettingsRepository
from ondevice_rag.device.storage.local_catalog_repository import LocalCatalogRepository
from ondevice_rag.device.sync.local_index_switcher import LocalIndexSwitcher
from ondevice_rag.ragcore.domain.api_schemas import ChunkItem, ChunkPage, SyncDocEntry

from .fake_vector_store import FakeVectorStore

ACTIVE_COLLECTION = "chunks_3_20261101T000000"
NEW_COLLECTION = "chunks_4_20261110T090000"


@pytest.fixture
def store() -> FakeVectorStore:
    return FakeVectorStore()


@pytest.fixture
def switcher(connect, store) -> LocalIndexSwitcher:
    with connect() as conn:
        DeviceSettingsRepository().set_many(conn, {"active_collection": ACTIVE_COLLECTION, "db_version": 3})
    return LocalIndexSwitcher(connect, vector_store=store)


def vec(values=(0.1, 0.2, 0.3, 0.4)) -> str:
    return base64.b64encode(np.array(values, dtype="<f4").tobytes()).decode()


def item(doc_id=1, seq=0, equipment="공통", embedding=None, chunk_id=None, version="2", access_level=1,
         doc_name="매뉴얼") -> ChunkItem:
    return ChunkItem(
        chunk_id=chunk_id or f"{doc_id}-{seq:05d}", text="본문", doc_id=doc_id, doc_name=doc_name, version=version,
        page=1, section="s", access_level=access_level, equipment=equipment, chunk_seq=seq,
        embedding=embedding if embedding is not None else vec(),
    )


def page(items, doc_id=1, offset=0, total=2) -> ChunkPage:
    """total 기본값 2는 entry()의 chunk_count 기본값과 같다(계약: total = 계획의 chunk_count)."""
    return ChunkPage(doc_id=doc_id, offset=offset, total=total, items=items)


def entry(doc_id=1, chunk_count=2, version="2") -> SyncDocEntry:
    return SyncDocEntry(doc_id=doc_id, doc_name="매뉴얼", version=version, access_level=1, chunk_count=chunk_count)


def rows(connect, collection=None):
    with connect() as conn:
        return LocalCatalogRepository().list_docs(conn, collection)


def test_chunk를_넣고_STAGED_행을_만든다(switcher, connect, store):
    switcher.stage_document(entry(), [page([item(seq=0, equipment="펌프"), item(seq=1)])])
    assert store.count_chunks_of_document(1, ACTIVE_COLLECTION) == 2
    [row] = rows(connect)
    assert (row.doc_id, row.collection, row.status, row.chunk_count, row.version) == (1, ACTIVE_COLLECTION, "STAGED", 2, "2")
    assert row.equipment == "펌프" and row.staged_at and row.activated_at is None


def test_장비명은_chunk_seq가_가장_작은_chunk에서_꺼낸다(switcher, connect):
    switcher.stage_document(entry(), [page([item(seq=1, equipment="뒤"), item(seq=0, equipment="앞")])])
    assert rows(connect)[0].equipment == "앞"


def test_여러_페이지를_넘길_수_있다(switcher, connect, store):
    pages = iter([page([item(seq=0)], total=2), page([item(seq=1)], offset=1, total=2)])
    switcher.stage_document(entry(), pages)
    assert store.count_chunks_of_document(1, ACTIVE_COLLECTION) == 2


def test_chunk가_0개인_문서는_공통이다(switcher, connect):
    switcher.stage_document(entry(chunk_count=0), [])
    assert rows(connect)[0].equipment == "공통"


def test_collection을_넘기면_그_컬렉션에_넣는다(switcher, connect, store):
    switcher.stage_document(entry(), [page([item(seq=0), item(seq=1)])], collection=NEW_COLLECTION)
    assert store.count_chunks_of_document(1, NEW_COLLECTION) == 2
    assert store.count_chunks_of_document(1, ACTIVE_COLLECTION) == 0
    assert rows(connect)[0].collection == NEW_COLLECTION


def test_활성_컬렉션이_없고_collection도_없으면_ValueError(connect, store):
    s = LocalIndexSwitcher(connect, vector_store=store)
    with pytest.raises(ValueError, match="활성 컬렉션"):
        s.stage_document(entry(), [page([item(seq=0), item(seq=1)])])
    assert store.list_collections() == []


@pytest.mark.parametrize("bad", ["", " 2", "1_0", "+3", "v2", "1.", "2.x"])
def test_버전_형식이_아니면_Vector_DB를_건드리지_않고_거절한다(switcher, connect, store, bad):
    with pytest.raises(ValueError, match="버전"):
        switcher.stage_document(entry(version=bad), [page([item(seq=0), item(seq=1)])])
    assert store.list_collections() == [] and rows(connect) == []


@pytest.mark.parametrize("good", ["3", "01", "1.2", "1.2.0"])
def test_정상_버전은_받는다(switcher, connect, good):
    switcher.stage_document(entry(version=good), [page([item(seq=0, version=good), item(seq=1, version=good)])])
    assert rows(connect)[0].version == good


@pytest.mark.parametrize(
    "override",
    [{"version": " 9"}, {"version": "3"}, {"access_level": 5}, {"doc_name": "다른이름"}],
)
def test_chunk의_문서명_버전_등급이_계획과_다르면_실패한다(switcher, connect, store, override):
    with pytest.raises(ValueError, match="계획의"):
        switcher.stage_document(entry(), [page([item(seq=0), item(seq=1, **override)])])
    assert_clean(connect, store)


def test_음수_chunk_count는_거절한다(switcher, store):
    with pytest.raises(ValueError, match="음수"):
        switcher.stage_document(entry(chunk_count=-1), [])
    assert store.list_collections() == []


@pytest.mark.parametrize("status", ["ACTIVE", "REMOVING", "STAGED"])
def test_같은_행이_이미_있으면_거절하고_기존_chunk를_건드리지_않는다(switcher, connect, store, status):
    switcher.stage_document(entry(), [page([item(seq=0), item(seq=1)])])
    with connect() as conn:
        conn.execute("UPDATE local_documents SET status = ?", (status,))
    with pytest.raises(ValueError, match="이미"):
        switcher.stage_document(entry(), [page([item(seq=0), item(seq=1)])])
    assert store.count_chunks_of_document(1, ACTIVE_COLLECTION) == 2
    assert len(rows(connect)) == 1


def test_다른_컬렉션의_같은_doc_id는_충돌이_아니다(switcher, connect, store):
    switcher.stage_document(entry(), [page([item(seq=0), item(seq=1)])])
    switcher.stage_document(entry(), [page([item(seq=0), item(seq=1)])], collection=NEW_COLLECTION)
    assert {r.collection for r in rows(connect)} == {ACTIVE_COLLECTION, NEW_COLLECTION}


def test_행_없는_잔여_chunk는_지우고_다시_받는다(switcher, connect, store):
    switcher.stage_document(entry(), [page([item(seq=0), item(seq=1)])])
    with connect() as conn:
        conn.execute("DELETE FROM local_documents")   # 행만 사라진 중단 상태
    switcher.stage_document(entry(), [page([item(seq=0, equipment="새"), item(seq=1)])])
    assert store.count_chunks_of_document(1, ACTIVE_COLLECTION) == 2
    assert rows(connect)[0].equipment == "새"


# ------------------------------------------------------------ 실패하면 chunk도 행도 남기지 않는다


def assert_clean(connect, store):
    assert rows(connect) == []
    assert store.count_chunks_of_document(1, ACTIVE_COLLECTION) == 0


def test_받은_개수가_모자라면_실패하고_넣은_chunk를_지운다(switcher, connect, store):
    with pytest.raises(ValueError, match="다릅니다"):
        switcher.stage_document(entry(chunk_count=3), [page([item(seq=0), item(seq=1)], total=3)])
    assert_clean(connect, store)


def test_받은_개수가_많으면_실패한다(switcher, connect, store):
    with pytest.raises(ValueError, match="많습니다"):
        switcher.stage_document(entry(chunk_count=1), [page([item(seq=0), item(seq=1)], total=1)])
    assert_clean(connect, store)


def test_chunk_count가_양수인데_0개를_받으면_실패한다(switcher, connect, store):
    with pytest.raises(ValueError):
        switcher.stage_document(entry(chunk_count=2), [])
    assert_clean(connect, store)


def test_다른_doc_id의_chunk가_섞이면_실패한다(switcher, connect, store):
    with pytest.raises(ValueError, match="doc_id=2"):
        switcher.stage_document(entry(), [page([item(seq=0), item(doc_id=2, seq=1)])])
    assert_clean(connect, store)


def test_chunk_id가_중복이면_실패한다(switcher, connect, store):
    with pytest.raises(ValueError, match="중복"):
        switcher.stage_document(entry(), [page([item(seq=0), item(seq=1, chunk_id="1-00000")])])
    assert_clean(connect, store)


@pytest.mark.parametrize(
    "bad",
    ["not base64!!", "", base64.b64encode(b"abc").decode(),
     base64.b64encode(np.array([np.nan, 1, 2, 3], dtype="<f4").tobytes()).decode(),
     base64.b64encode(np.array([np.inf, 1, 2, 3], dtype="<f4").tobytes()).decode()],
)
def test_벡터가_깨졌으면_실패한다(switcher, connect, store, bad):
    with pytest.raises(ValueError, match="벡터"):
        switcher.stage_document(entry(), [page([item(seq=0), item(seq=1, embedding=bad)])])
    assert_clean(connect, store)


def test_벡터_차원이_다르면_실패한다(switcher, connect, store):
    with pytest.raises(ValueError, match="차원"):
        switcher.stage_document(entry(), [page([item(seq=0)]), page([item(seq=1, embedding=vec((1, 2)))], offset=1)])
    assert_clean(connect, store)


# ------------------------------------------------------------ 페이지 계약(팀 통보 261111)


def test_페이지_doc_id가_다르면_실패한다(switcher, connect, store):
    with pytest.raises(ValueError, match="페이지"):
        switcher.stage_document(entry(), [page([item(seq=0)]), page([item(seq=1)], doc_id=9, offset=1)])
    assert_clean(connect, store)


def test_페이지_total이_계획의_chunk_count와_다르면_Vector_DB를_건드리지_않는다(switcher, connect, store):
    with pytest.raises(ValueError, match="total"):
        switcher.stage_document(entry(), [page([item(seq=0), item(seq=1)], total=5)])
    assert_clean(connect, store)


def test_페이지를_건너뛰거나_겹치면_offset으로_실패한다(switcher, connect, store):
    with pytest.raises(ValueError, match="offset"):
        switcher.stage_document(entry(chunk_count=3), [page([item(seq=0)], total=3), page([item(seq=2)], offset=2, total=3)])
    assert_clean(connect, store)


def test_끝나기_전에_빈_페이지가_오면_실패한다(switcher, connect, store):
    def endless():
        yield page([item(seq=0)])
        while True:
            yield page([], offset=1)

    with pytest.raises(ValueError, match="빈 페이지"):
        switcher.stage_document(entry(), endless())
    assert_clean(connect, store)


def test_서버가_404로_거절하면_넣은_chunk를_지우고_예외를_올린다(switcher, connect, store):
    from ondevice_rag.device.models import ServerApiError

    def pages():
        yield page([item(seq=0)])
        raise ServerApiError(404, None, "not found")

    with pytest.raises(ServerApiError):
        switcher.stage_document(entry(), pages())
    assert_clean(connect, store)


def test_페이지를_받다가_예외가_나면_넣은_chunk를_지운다(switcher, connect, store):
    def pages():
        yield page([item(seq=0)], total=2)
        raise ConnectionError("서버 끊김")

    with pytest.raises(ConnectionError):
        switcher.stage_document(entry(), pages())
    assert_clean(connect, store)


def test_Vector_DB가_chunk를_무시하면_RuntimeError(switcher, connect, store, monkeypatch):
    monkeypatch.setattr(store, "count_chunks_of_document", lambda doc_id, collection=None: 1)
    with pytest.raises(RuntimeError, match="Vector DB"):
        switcher.stage_document(entry(), [page([item(seq=0), item(seq=1)])])
    assert rows(connect) == []


def test_행_완료가_실패하면_chunk와_수신_중_행을_지운다(switcher, connect, store, monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("insert 실패")

    monkeypatch.setattr(LocalCatalogRepository, "complete_staged", boom)
    with pytest.raises(RuntimeError, match="insert"):
        switcher.stage_document(entry(), [page([item(seq=0), item(seq=1)])])
    assert_clean(connect, store)


def test_정리_중_Vector_DB_오류는_원래_예외를_가리지_않는다(switcher, connect, store, monkeypatch):
    calls = []
    original = store.delete_chunks_of_document

    def flaky(doc_id, collection=None):
        calls.append(1)
        if len(calls) > 1:     # 첫 호출은 잔여 정리, 이후가 실패 뒤 정리
            raise OSError("정리 실패")
        return original(doc_id, collection)

    monkeypatch.setattr(store, "delete_chunks_of_document", flaky)
    with pytest.raises(ValueError, match="다릅니다"):
        switcher.stage_document(entry(chunk_count=3), [page([item(seq=0)], total=3)])


def test_STAGED_행은_검색_범위와_무결성_검사에_보이지_않는다(switcher, connect, store):
    switcher.stage_document(entry(), [page([item(seq=0), item(seq=1)])])
    assert switcher.current_scope(5).doc_ids == frozenset()
    assert switcher.check_integrity() is False


def test_vector_store_없이는_RuntimeError(connect):
    s = LocalIndexSwitcher(connect)
    with pytest.raises(RuntimeError, match="vector_store"):
        s.stage_document(entry(), [])


# ------------------------------------------------------------ 독립 검증에서 추가(변형 시험이 살아남은 빈틈)


def test_넣은_chunk의_메타데이터와_벡터가_받은_그대로다(switcher, store):
    it = ChunkItem(
        chunk_id="1-a", text="본문A", doc_id=1, doc_name="매뉴얼", version="2", page=7, section="3.1",
        access_level=1, equipment="펌프", chunk_seq=0, embedding=vec((0.5, -1.25, 2.0, 3.5)),
    )
    switcher.stage_document(entry(chunk_count=1), [page([it], total=1)])
    [got] = store.export_chunks_of_document(1, 0, 10, ACTIVE_COLLECTION)
    assert (got.chunk_id, got.text, got.doc_id, got.doc_name, got.version, got.page, got.section,
            got.access_level, got.equipment, got.chunk_seq) == (
        "1-a", "본문A", 1, "매뉴얼", "2", 7, "3.1", 1, "펌프", 0)
    assert np.array_equal(got.embedding, np.array([0.5, -1.25, 2.0, 3.5], dtype=np.float32))


def test_계약대로_온_chunk_0개_문서의_빈_페이지를_받는다(switcher, connect, store):
    switcher.stage_document(entry(chunk_count=0), [page([], total=0)])
    [row] = rows(connect)
    assert (row.chunk_count, row.equipment, row.status) == (0, "공통", "STAGED")


def test_행_없는_잔여_chunk는_id가_달라도_지운다(switcher, connect, store):
    switcher.stage_document(entry(chunk_count=3), [page([item(seq=0), item(seq=1), item(seq=2)], total=3)])
    with connect() as conn:
        conn.execute("DELETE FROM local_documents")   # 3개를 넣고 행만 사라진 중단 상태
    switcher.stage_document(entry(), [page([item(seq=0), item(seq=1)])])
    assert store.count_chunks_of_document(1, ACTIVE_COLLECTION) == 2
    assert len(rows(connect)) == 1


class IgnoringVectorStore(FakeVectorStore):
    """실제 Chroma처럼 이미 있는 chunk_id의 add를 조용히 무시한다."""

    def add_chunks(self, chunks, vectors, collection=None):
        existing = self._collections.get(self._name(collection), {})
        keep = [i for i, c in enumerate(chunks) if c.chunk_id not in existing]
        super().add_chunks([chunks[i] for i in keep], np.asarray(vectors)[keep], collection)


def test_같은_id_add를_무시하는_저장소에서도_잔여_chunk를_새_내용으로_바꾼다(connect):
    store = IgnoringVectorStore()
    with connect() as conn:
        DeviceSettingsRepository().set_many(conn, {"active_collection": ACTIVE_COLLECTION})
    s = LocalIndexSwitcher(connect, vector_store=store)
    s.stage_document(entry(), [page([item(seq=0, embedding=vec((9, 9, 9, 9))), item(seq=1)])])
    with connect() as conn:
        conn.execute("DELETE FROM local_documents")
    s.stage_document(entry(), [page([item(seq=0), item(seq=1)])])
    first = store.export_chunks_of_document(1, 0, 1, ACTIVE_COLLECTION)[0]
    assert np.allclose(first.embedding, [0.1, 0.2, 0.3, 0.4])


def test_새_컬렉션_스테이징은_활성_컬렉션의_같은_문서_chunk를_건드리지_않는다(switcher, connect, store):
    switcher.stage_document(entry(), [page([item(seq=0), item(seq=1)])])
    with connect() as conn:
        conn.execute("UPDATE local_documents SET status = 'ACTIVE'")
    switcher.stage_document(entry(), [page([item(seq=0), item(seq=1)])], collection=NEW_COLLECTION)
    assert store.count_chunks_of_document(1, ACTIVE_COLLECTION) == 2
    with pytest.raises(ValueError):   # 실패한 정리도 활성 컬렉션을 건드리지 않는다
        switcher.stage_document(entry(doc_id=1, chunk_count=3), [page([item(seq=0)], total=3)],
                                collection="chunks_5_20261111T000000")
    assert store.count_chunks_of_document(1, ACTIVE_COLLECTION) == 2
    assert store.count_chunks_of_document(1, NEW_COLLECTION) == 2


def test_Vector_DB가_더_많이_세면_RuntimeError(switcher, connect, store, monkeypatch):
    monkeypatch.setattr(store, "count_chunks_of_document", lambda doc_id, collection=None: 3)
    with pytest.raises(RuntimeError, match="Vector DB"):
        switcher.stage_document(entry(), [page([item(seq=0), item(seq=1)])])
    assert rows(connect) == []


def test_KeyboardInterrupt에도_넣은_chunk를_지우고_그대로_올린다(switcher, connect, store):
    def pages():
        yield page([item(seq=0)])
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        switcher.stage_document(entry(), pages())
    assert_clean(connect, store)


def test_행이_커밋된_뒤_예외가_나면_chunk를_지우지_않는다(connect, store):
    """커밋 직후(연결을 닫는 근처) KeyboardInterrupt가 꽂혀도 chunk 없는 STAGED 행이 남지 않는다."""
    from contextlib import contextmanager

    with connect() as conn:
        DeviceSettingsRepository().set_many(conn, {"active_collection": ACTIVE_COLLECTION})
    calls = []

    @contextmanager
    def interrupting_connect():
        calls.append(1)
        with connect() as conn:
            yield conn
        # connect()가 commit·close를 끝낸 뒤다. 스테이징의 3번째 연결(행 insert)에서만 끊는다
        if len(calls) == 2:
            raise KeyboardInterrupt

    s = LocalIndexSwitcher(interrupting_connect, vector_store=store)
    with pytest.raises(KeyboardInterrupt):
        s.stage_document(entry(), [page([item(seq=0), item(seq=1)])])
    assert [r.status for r in rows(connect)] == ["STAGED"]
    assert store.count_chunks_of_document(1, ACTIVE_COLLECTION) == 2


@pytest.mark.parametrize("bad", ["", vec() + "!", vec()[:-4] + "\n" + vec()[-4:]])
def test_빈_벡터나_Base64_밖의_문자는_첫_chunk부터_거절한다(switcher, connect, store, bad):
    with pytest.raises(ValueError, match="벡터"):
        switcher.stage_document(entry(), [page([item(seq=0, embedding=bad), item(seq=1, embedding=bad)])])
    assert_clean(connect, store)
