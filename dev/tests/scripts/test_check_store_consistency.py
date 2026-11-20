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
    chromadb = pytest.importorskip("chromadb")   # 없는 환경에서는 건너뛴다(ISS-165)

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


def test_서버_DB가_없으면_검사하지_못한_것이다(tmp_path):
    # 경고만 내고 0건을 돌려주면 데이터 폴더를 잘못 가리킨 실행이 합격(M9 0건)으로 보인다
    with pytest.raises(csc.StoreUnreadable, match="서버 DB 가 없습니다"):
        csc.check_server(tmp_path)
    assert not (tmp_path / "db").exists()   # 검사가 폴더나 DB 를 만들지 않는다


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


# ---------------------------------------------------------------- 보강 (변이 시험에서 살아남은 구멍)


def test_서버_REGISTERED_chunk_0개는_세지_않고_경고():
    r = csc.compare_server([doc(1, chunk_count=0)], {})
    assert r.m9 == 0 and any("chunk 가 0개" in w for w in r.warnings)


def test_서버_chunk_수가_0인_항목은_고아가_아니다():
    assert csc.compare_server([doc(1)], {1: 3, 5: 0}).m9 == 0


def test_서버_알_수_없는_상태는_경고만():
    r = csc.compare_server([doc(1, status="WEIRD")], {})
    assert r.m9 == 0 and any("알 수 없는 상태" in w for w in r.warnings)


def test_단말기_알_수_없는_상태는_경고만():
    r = csc.compare_device([row(1, status="WEIRD")], "chunks_1_a", {})
    assert r.m9 == 0 and any("알 수 없는 상태" in w for w in r.warnings)


def test_단말기_documents_checked():
    assert csc.compare_device([row(1), row(2)], "chunks_1_a", {"chunks_1_a": {1: 3, 2: 3}}).documents_checked == 2


def test_단말기_활성_컬렉션의_chunk_수_0인_항목은_고아가_아니다():
    assert csc.compare_device([row(1)], "chunks_1_a", {"chunks_1_a": {1: 3, 5: 0}}).m9 == 0


def test_단말기_활성_컬렉션에_chunk_1개짜리_고아도_센다():
    r = csc.compare_device([row(1)], "chunks_1_a", {"chunks_1_a": {1: 3, 5: 1}})
    assert kinds(r) == [k(5, "orphan_chunks")]


def test_단말기_다른_컬렉션의_inflight_행은_활성_컬렉션의_고아를_가리지_못한다():
    rows = [row(1), row(7, collection="chunks_2_b", status="STAGED")]
    counts = {"chunks_1_a": {1: 3, 7: 2}, "chunks_2_b": {7: 2}}
    r = csc.compare_device(rows, "chunks_1_a", counts, allow_inflight=True)
    assert kinds(r) == [k(7, "orphan_chunks")]


def test_단말기_활성_컬렉션의_inflight_행은_allow_inflight이면_고아로_세지_않는다():
    rows = [row(1), row(7, status="REMOVING")]
    counts = {"chunks_1_a": {1: 3, 7: 2}}
    assert csc.compare_device(rows, "chunks_1_a", counts, allow_inflight=True).m9 == 0
    assert kinds(csc.compare_device(rows, "chunks_1_a", counts)) == [k(7, "unfinished")]


def test_단말기_ACTIVE_행이_있는데_컬렉션에_항목이_없으면_불일치():
    r = csc.compare_device([row(1, chunk_count=1)], "chunks_1_a", {"chunks_1_a": {}})
    assert kinds(r) == [k(1, "count_mismatch")]


def test_단말기_unfinished_메시지는_chunk_수를_적는다():
    r = csc.compare_device([row(1, status="STAGED")], "chunks_1_a", {})
    assert "chunk 0개" in r.mismatches[0].detail


def test_단말기_같은_문서의_여러_문제는_한_건():
    rows = [row(1, chunk_count=5), row(1, status="REMOVING")]   # 같은 컬렉션에서 개수 불일치 + 제거 대기
    assert csc.compare_device(rows, "chunks_1_a", {"chunks_1_a": {1: 3}}).m9 == 1


def test_단말기_같은_doc_id가_여러_이전_컬렉션에_있어도_한_건():
    counts = {"chunks_1_a": {}, "chunks_0_x": {4: 1}, "chunks_0_y": {4: 1}}
    r = csc.compare_device([], "chunks_1_a", counts)
    assert kinds(r) == [k(4, "stale_collection")]


def test_단말기_서로_다른_문서는_각각_센다():
    counts = {"chunks_1_a": {1: 3}, "chunks_0_x": {4: 1, 5: 1}}
    assert csc.compare_device([row(1)], "chunks_1_a", counts).m9 == 2


def test_단말기_doc_id_없는_chunk는_컬렉션마다_센다():
    counts = {"chunks_1_a": {None: 1}, "chunks_0_x": {None: 1}}
    assert csc.compare_device([], "chunks_1_a", counts).m9 == 2


def test_단말기_빈_컬렉션_이름의_detail은_하이픈():
    r = csc.compare_device([row(1, collection="", chunk_count=2)], "", {"": {1: 1}})
    assert r.mismatches[0].detail.startswith("[-]")


def test_단말기_접두어_없는_컬렉션은_세지_않고_경고():
    r = csc.compare_device([], "chunks_1_a", {"someone_elses": {9: 3}})
    assert r.m9 == 0 and any("someone_elses" in w for w in r.warnings)


def test_출력_정렬과_내용():
    r = csc.compare_server([doc(1)], {1: 3, 9: 1, 4: 1, None: 2})
    assert [m.doc_id for m in r.mismatches] == [4, 9, None]   # doc_id 오름차순, None 은 마지막
    text = csc.format_report(r)
    assert "M9(불일치 문서) = 3" in text and "doc_id=4" in text and "doc_id 없음" in text
    r.warnings.append("경고 하나")
    assert "! 경고 하나" in csc.format_report(r)


# ---- Chroma 읽기(가짜 chromadb)


class _FakeCollection:
    def __init__(self, metadatas):
        self._metadatas = metadatas

    def get(self, include, limit, offset):
        page = self._metadatas[offset: offset + limit]
        return {"metadatas": page if page else None}   # 빈 페이지는 None 으로 오는 경우를 흉내 낸다


class _FakeClient:
    def __init__(self, collections, as_objects=False):
        self._collections = collections
        self._as_objects = as_objects

    def list_collections(self):
        if not self._as_objects:
            return list(self._collections)
        return [type("C", (), {"name": n})() for n in self._collections]

    def get_collection(self, name):
        return _FakeCollection(self._collections[name])


def _install_fake_chromadb(monkeypatch, collections, as_objects=False):
    import types

    module = types.ModuleType("chromadb")
    module.PersistentClient = lambda path: _FakeClient(collections, as_objects)
    monkeypatch.setitem(sys.modules, "chromadb", module)


@pytest.mark.parametrize("as_objects", [False, True])
def test_Chroma_읽기_doc_id_0_None_문자열(tmp_path, monkeypatch, as_objects):
    metas = [{"doc_id": 0}, None, {"doc_id": "7"}, {"page": 1}, {"doc_id": 7}]
    _install_fake_chromadb(monkeypatch, {"manual_chunks": metas, "empty": []}, as_objects)
    counts = csc.read_chroma_counts(tmp_path)
    assert counts == {"manual_chunks": {0: 1, None: 2, 7: 2}, "empty": {}}


def test_Chroma_읽기_페이지_크기의_배수에서도_합계가_맞다(tmp_path, monkeypatch):
    monkeypatch.setattr(csc, "_PAGE", 3)
    metas = [{"doc_id": 1}] * 3 + [{"doc_id": 2}] * 3   # 정확히 페이지 크기의 배수
    _install_fake_chromadb(monkeypatch, {"manual_chunks": metas})
    assert csc.read_chroma_counts(tmp_path) == {"manual_chunks": {1: 3, 2: 3}}


def test_Chroma_폴더가_없으면_빈_딕셔너리(tmp_path):
    assert csc.read_chroma_counts(tmp_path / "none") == {}


def test_chromadb가_없으면_StoreUnreadable_종료_코드_2(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "chromadb", None)   # import chromadb -> ImportError
    (tmp_path / "chroma").mkdir()
    with pytest.raises(csc.StoreUnreadable, match="chromadb"):
        csc.read_chroma_counts(tmp_path / "chroma")
    make_server(tmp_path, [(1, "REGISTERED", 1)])
    assert csc.main(["server", "--data-root", str(tmp_path)]) == 2


def test_Chroma_읽기_실패는_StoreUnreadable로_감싼다(tmp_path, monkeypatch):
    import types

    module = types.ModuleType("chromadb")

    def boom(path):
        raise RuntimeError("corrupt")

    module.PersistentClient = boom
    monkeypatch.setitem(sys.modules, "chromadb", module)
    with pytest.raises(csc.StoreUnreadable, match="Vector DB"):
        csc.read_chroma_counts(tmp_path)


# ---- SQLite 열기·분기


def test_SQLite는_읽기_전용으로_연다(tmp_path):
    make_server(tmp_path, [(1, "REGISTERED", 1)])
    with csc._open_readonly(tmp_path / "db" / "server.sqlite3") as conn:
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("INSERT INTO documents VALUES (9, 'REGISTERED', 1)")


def test_단말기_DB가_없으면_검사하지_못한_것이다(tmp_path):
    with pytest.raises(csc.StoreUnreadable, match="단말기 DB 가 없습니다"):
        csc.check_device(tmp_path)
    assert not (tmp_path / "db").exists()


@pytest.mark.parametrize("target", ["server", "device", "both"])
@pytest.mark.parametrize("as_json", [False, True])
def test_main_DB가_없으면_합격이_아니라_2(tmp_path, capsys, target, as_json):
    # 잘못된 --data-root 로 돌린 E4 가 "M9 0건(합격)"으로 끝나지 않는다. 결과(합격 줄·JSON)를 내지 않고 경로를 알린다
    args = [target, "--data-root", str(tmp_path / "wrong")] + (["--json"] if as_json else [])
    assert csc.main(args) == 2
    out, err = capsys.readouterr()
    assert out == "" and "DB 가 없습니다" in err and "wrong" in err


def test_main_DB_자리에_폴더가_있어도_2(tmp_path, capsys):
    # 파일이 아니라 같은 이름의 폴더여도 검사하지 못한 것이다(합격이 아니다)
    (tmp_path / "db" / "server.sqlite3").mkdir(parents=True)
    assert csc.main(["server", "--data-root", str(tmp_path)]) == 2
    assert capsys.readouterr().out == ""


def test_main_both에서_한쪽_DB만_없어도_2(tmp_path, capsys):
    server, device = tmp_path / "s", tmp_path / "d"
    make_server(server, [(1, "REGISTERED", 1)])
    make_chroma(server / "chroma", {"manual_chunks": [1]})
    assert csc.main(["both", "--server-root", str(server), "--device-root", str(device)]) == 2
    out, err = capsys.readouterr()
    assert out == "" and "단말기 DB 가 없습니다" in err
    make_device(device, [], "")
    assert csc.main(["both", "--server-root", str(server), "--device-root", str(device)]) == 0


def test_DB에_문서가_없으면_Chroma_폴더가_없어도_0건이다(tmp_path):
    # DB 파일이 있으면 검사한 것이다: 문서 0개와 chunk 0개는 실제로 맞는 상태다(설치 직후)
    make_server(tmp_path, [])
    make_device(tmp_path, [], None)
    assert csc.main(["both", "--data-root", str(tmp_path)]) == 0


def test_단말기_active_collection_값이_빈_문자열이면_활성_컬렉션_없음(tmp_path):
    make_device(tmp_path, [], "")
    make_chroma(tmp_path / "chroma", {"chunks_1_a": []})
    assert csc.check_device(tmp_path).m9 == 0   # 빈 잔여 컬렉션은 경고만


# ---- 명령줄


def test_main_both_합계와_보고서별_m9(tmp_path, capsys):
    server, device = tmp_path / "s", tmp_path / "d"
    make_server(server, [(1, "REGISTERED", 5), (2, "REGISTERED", 5)])           # 서버 2건 불일치
    make_chroma(server / "chroma", {"manual_chunks": [1, 2]})
    make_device(device, [(1, "chunks_1_a", "ACTIVE", 5)], "chunks_1_a")        # 단말기 1건 불일치
    make_chroma(device / "chroma", {"chunks_1_a": [1]})
    empty = tmp_path / "empty"   # --data-root 는 일부러 빈 폴더. --server-root·--device-root 가 우선해야 한다
    empty.mkdir()
    code = csc.main(["both", "--data-root", str(empty), "--server-root", str(server),
                     "--device-root", str(device), "--json"])
    payload = json.loads(capsys.readouterr().out)
    assert code == 1 and payload["m9"] == 3 and len(payload["reports"]) == 2
    assert [(r["role"], r["m9"]) for r in payload["reports"]] == [("server", 2), ("device", 1)]


def test_main_allow_inflight_옵션(tmp_path):
    make_server(tmp_path, [(1, "PROCESSING", 0)])
    assert csc.main(["server", "--data-root", str(tmp_path)]) == 1
    assert csc.main(["server", "--data-root", str(tmp_path), "--allow-inflight"]) == 0


def test_main_target별로_해당_보고서만_낸다(tmp_path, capsys):
    make_server(tmp_path, [(1, "REGISTERED", 1)])
    make_chroma(tmp_path / "chroma", {"manual_chunks": [1]})
    make_device(tmp_path, [], "")
    csc.main(["server", "--data-root", str(tmp_path), "--json"])
    assert [r["role"] for r in json.loads(capsys.readouterr().out)["reports"]] == ["server"]
    csc.main(["device", "--data-root", str(tmp_path), "--json"])
    assert [r["role"] for r in json.loads(capsys.readouterr().out)["reports"]] == ["device"]


def test_기본_데이터_폴더는_var():
    assert csc.build_parser().parse_args(["server"]).data_root == Path("var")
    assert csc.build_parser().parse_args(["server"]).allow_inflight is False
