"""check_store_consistency.py(E-07) 테스트. 대조 규칙은 순수 함수로, 입출력은 임시 SQLite·Chroma로 확인한다."""
from __future__ import annotations

import importlib.util
import json
import sqlite3
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "check_store_consistency.py"
_spec = importlib.util.spec_from_file_location("check_store_consistency", SCRIPT)
csc = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = csc   # dataclass 가 모듈을 sys.modules 에서 찾는다
_spec.loader.exec_module(csc)


def doc(doc_id, status="REGISTERED", chunk_count=3):
    return {"doc_id": doc_id, "status": status, "chunk_count": chunk_count}


def row(doc_id, collection="chunks_1_a", status="ACTIVE", chunk_count=3):
    return {"doc_id": doc_id, "collection": collection, "status": status, "chunk_count": chunk_count}


def kinds(report):
    return sorted((m.doc_id is None, m.doc_id or 0, m.kind) for m in report.mismatches)


def k(doc_id, kind):
    return (doc_id is None, doc_id or 0, kind)


# ---------------------------------------------------------------- 서버 대조


def test_서버_일치하면_0건():
    r = csc.compare_server([doc(1), doc(2, chunk_count=5)], {1: 3, 2: 5})
    assert r.m9 == 0 and r.documents_checked == 2


def test_서버_chunk_수가_다르면_불일치():
    r = csc.compare_server([doc(1), doc(2)], {1: 3, 2: 1})
    assert kinds(r) == [k(2, "count_mismatch")]


def test_서버_REGISTERED인데_chunk가_없으면_불일치():
    assert kinds(csc.compare_server([doc(1)], {})) == [k(1, "count_mismatch")]


def test_서버_chunk_0개_문서가_chunk도_0개면_일치():
    assert csc.compare_server([doc(1, chunk_count=0)], {}).m9 == 0


@pytest.mark.parametrize("status", ["PROCESSING", "DELETING"])
def test_서버_중간_상태가_남아_있으면_엄격할_때_불일치(status):
    docs = [doc(1, status=status, chunk_count=0)]
    assert kinds(csc.compare_server(docs, {1: 2})) == [k(1, "unfinished")]
    assert csc.compare_server(docs, {1: 2}, allow_inflight=True).m9 == 0


def test_서버_고아_chunk는_문서_하나로_센다():
    r = csc.compare_server([doc(1)], {1: 3, 9: 4})
    assert kinds(r) == [k(9, "orphan_chunks")]


def test_서버_doc_id_없는_chunk():
    r = csc.compare_server([], {None: 2})
    assert kinds(r) == [k(None, "chunk_without_doc_id")]


def test_서버_문서_하나는_한_번만_센다():
    # 중간 상태이면서 chunk도 남은 문서는 unfinished 하나뿐이다(count_mismatch 와 겹쳐 세지 않는다)
    r = csc.compare_server([doc(1, status="DELETING")], {1: 2})
    assert r.m9 == 1


# ---------------------------------------------------------------- 단말기 대조


def test_단말기_일치하면_0건():
    r = csc.compare_device([row(1), row(2)], "chunks_1_a", {"chunks_1_a": {1: 3, 2: 3}})
    assert r.m9 == 0


def test_단말기_chunk_수가_다르면_불일치():
    r = csc.compare_device([row(1)], "chunks_1_a", {"chunks_1_a": {1: 2}})
    assert kinds(r) == [k(1, "count_mismatch")]


def test_단말기_문서_0개_활성_컬렉션이_Vector_DB에_없어도_일치():
    assert csc.compare_device([], "chunks_5_x", {}).m9 == 0


def test_단말기_ACTIVE_문서가_활성_컬렉션이_아닌_곳에_있으면_불일치():
    r = csc.compare_device([row(1, collection="chunks_0_old")], "chunks_1_a", {"chunks_0_old": {1: 3}})
    assert kinds(r) == [k(1, "wrong_collection")]


@pytest.mark.parametrize("status", ["STAGED", "REMOVING"])
def test_단말기_중간_상태가_남아_있으면_엄격할_때_불일치(status):
    rows = [row(1, status=status)]
    counts = {"chunks_1_a": {1: 3}}
    assert kinds(csc.compare_device(rows, "chunks_1_a", counts)) == [k(1, "unfinished")]
    assert csc.compare_device(rows, "chunks_1_a", counts, allow_inflight=True).m9 == 0


def test_단말기_활성_컬렉션의_고아_chunk():
    r = csc.compare_device([row(1)], "chunks_1_a", {"chunks_1_a": {1: 3, 7: 2}})
    assert kinds(r) == [k(7, "orphan_chunks")]


def test_단말기_이전_컬렉션_잔여물은_문서마다_센다():
    counts = {"chunks_1_a": {1: 3}, "chunks_0_old": {1: 3, 2: 4}}
    r = csc.compare_device([row(1)], "chunks_1_a", counts)
    assert kinds(r) == [k(1, "stale_collection"), k(2, "stale_collection")]


def test_단말기_빈_잔여_컬렉션은_경고만():
    r = csc.compare_device([], "chunks_1_a", {"chunks_0_old": {}})
    assert r.m9 == 0 and any("chunks_0_old" in w for w in r.warnings)


def test_단말기_전체_재동기화_중_STAGED는_엄격하면_불일치_허용하면_0건():
    rows = [row(1), row(1, collection="chunks_2_b", status="STAGED")]
    counts = {"chunks_1_a": {1: 3}, "chunks_2_b": {1: 3}}
    assert kinds(csc.compare_device(rows, "chunks_1_a", counts)) == [k(1, "unfinished")]
    assert csc.compare_device(rows, "chunks_1_a", counts, allow_inflight=True).m9 == 0


# ---------------------------------------------------------------- 실제 SQLite·Chroma


def make_chroma(chroma_dir: Path, collections: dict[str, list]):
    import chromadb

    client = chromadb.PersistentClient(path=str(chroma_dir))
    for name, doc_ids in collections.items():
        col = client.get_or_create_collection(name, embedding_function=None)
        if not doc_ids:
            continue
        col.add(
            ids=[f"{name}-{i}" for i in range(len(doc_ids))],
            embeddings=[[0.1, 0.2, 0.3]] * len(doc_ids),
            metadatas=[({"doc_id": d} if d is not None else {"page": 1}) for d in doc_ids],
        )


def make_server(root: Path, docs: list[tuple[int, str, int]]):
    (root / "db").mkdir(parents=True)
    with sqlite3.connect(root / "db" / "server.sqlite3") as c:
        c.execute("CREATE TABLE documents (doc_id INTEGER PRIMARY KEY, status TEXT, chunk_count INTEGER)")
        c.executemany("INSERT INTO documents VALUES (?, ?, ?)", docs)


def make_device(root: Path, rows: list[tuple[int, str, str, int]], active: str | None):
    (root / "db").mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(root / "db" / "device.sqlite3") as c:
        c.execute("CREATE TABLE local_documents (doc_id INTEGER, collection TEXT, status TEXT, chunk_count INTEGER)")
        c.execute("CREATE TABLE device_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        c.executemany("INSERT INTO local_documents VALUES (?, ?, ?, ?)", rows)
        if active is not None:
            c.execute("INSERT INTO device_settings VALUES ('active_collection', ?)", (active,))


def test_서버_실제_저장소_일치(tmp_path):
    make_server(tmp_path, [(1, "REGISTERED", 2), (2, "REGISTERED", 1)])
    make_chroma(tmp_path / "chroma", {"manual_chunks": [1, 1, 2]})
    r = csc.check_server(tmp_path)
    assert r.m9 == 0 and r.documents_checked == 2


def test_서버_실제_저장소_불일치와_고아(tmp_path):
    make_server(tmp_path, [(1, "REGISTERED", 2), (2, "DELETING", 0)])
    make_chroma(tmp_path / "chroma", {"manual_chunks": [1, 2, 2, 5, None]})
    r = csc.check_server(tmp_path)
    assert kinds(r) == sorted([
        k(None, "chunk_without_doc_id"), k(1, "count_mismatch"), k(2, "unfinished"), k(5, "orphan_chunks"),
    ])


def test_서버_Chroma_폴더가_없으면_chunk_0개로_본다(tmp_path):
    make_server(tmp_path, [(1, "REGISTERED", 2)])
    assert kinds(csc.check_server(tmp_path)) == [k(1, "count_mismatch")]
    assert not (tmp_path / "chroma").exists()   # 검사가 저장소를 만들지 않는다


def test_서버_DB가_없으면_경고만(tmp_path):
    r = csc.check_server(tmp_path)
    assert r.m9 == 0 and r.warnings


def test_단말기_실제_저장소(tmp_path):
    make_device(tmp_path, [(1, "chunks_1_a", "ACTIVE", 2)], "chunks_1_a")
    make_chroma(tmp_path / "chroma", {"chunks_1_a": [1, 1], "chunks_0_old": [1]})
    assert kinds(csc.check_device(tmp_path)) == [k(1, "stale_collection")]


def test_단말기_active_collection_설정이_없으면_빈_문자열로_본다(tmp_path):
    make_device(tmp_path, [(1, "chunks_1_a", "ACTIVE", 2)], None)
    make_chroma(tmp_path / "chroma", {"chunks_1_a": [1, 1]})
    assert kinds(csc.check_device(tmp_path)) == [k(1, "wrong_collection")]


def test_깨진_DB는_StoreUnreadable(tmp_path):
    (tmp_path / "db").mkdir()
    (tmp_path / "db" / "server.sqlite3").write_bytes(b"not a database" * 50)
    with pytest.raises(csc.StoreUnreadable):
        csc.check_server(tmp_path)


def test_Chroma_페이지_경계를_넘어도_센다(tmp_path, monkeypatch):
    monkeypatch.setattr(csc, "_PAGE", 4)
    make_server(tmp_path, [(1, "REGISTERED", 9)])
    make_chroma(tmp_path / "chroma", {"manual_chunks": [1] * 9})
    assert csc.check_server(tmp_path).m9 == 0


# ---------------------------------------------------------------- 명령줄


def test_main_종료_코드와_JSON(tmp_path, capsys):
    make_server(tmp_path, [(1, "REGISTERED", 1)])
    make_chroma(tmp_path / "chroma", {"manual_chunks": [1]})
    assert csc.main(["server", "--data-root", str(tmp_path), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["m9"] == 0

    make_chroma(tmp_path / "chroma", {"manual_chunks": [1, 9]})   # 같은 컬렉션에 id 가 겹치지 않게 다시 넣는다
    assert csc.main(["server", "--data-root", str(tmp_path)]) == 1
    assert "불합격" in capsys.readouterr().out


def test_main_both는_서버와_단말기_폴더를_따로_받는다(tmp_path):
    server, device = tmp_path / "s", tmp_path / "d"
    make_server(server, [(1, "REGISTERED", 1)])
    make_chroma(server / "chroma", {"manual_chunks": [1]})
    make_device(device, [(1, "chunks_1_a", "ACTIVE", 1)], "chunks_1_a")
    make_chroma(device / "chroma", {"chunks_1_a": [1]})
    assert csc.main(["both", "--server-root", str(server), "--device-root", str(device)]) == 0


def test_main_저장소를_못_읽으면_2(tmp_path):
    (tmp_path / "db").mkdir()
    (tmp_path / "db" / "device.sqlite3").write_bytes(b"x" * 500)
    assert csc.main(["device", "--data-root", str(tmp_path)]) == 2
