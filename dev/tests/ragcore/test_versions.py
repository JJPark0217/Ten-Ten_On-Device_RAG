"""버전 비교 규칙(ragcore/domain/versions.py)과 SearchScope.doc_ids_with_version 테스트."""
from __future__ import annotations

import pytest

from ondevice_rag.ragcore.domain.objects import SearchScope
from ondevice_rag.ragcore.domain.versions import version_key


@pytest.mark.parametrize(
    ("a", "b"),
    [("01", "1"), ("1.2", "1.2.0"), ("1.2", "1.2.0.0"), ("0", "0.0"), ("1.02", "1.2")],
)
def test_같은_버전(a, b):
    assert version_key(a) == version_key(b)


@pytest.mark.parametrize(
    ("older", "newer"),
    [("9", "10"), ("1.2", "1.10"), ("1.2", "1.2.1"), ("1.9.9", "2"), ("0", "0.1"), ("1.0.2", "1.2"), ("1", "1.0.1")],
)
def test_숫자로_비교한다(older, newer):
    assert version_key(older) < version_key(newer)


@pytest.mark.parametrize("bad", ["", " 2", "1_0", "+3", "v2", "1.", ".1", "1..2", "2.x", None, 2, b"2", "9" * 5000])
def test_형식이_아니면_None(bad):
    assert version_key(bad) is None


def test_0은_한_자리를_남긴다():
    assert version_key("0") == (0,)
    assert version_key("0.0.0") == (0,)


def scope(doc_versions, doc_ids=None):
    return SearchScope(
        access_level=1,
        doc_ids=frozenset(doc_versions if doc_ids is None else doc_ids),
        latest_doc_ids=frozenset(),
        collection="c",
        db_version=1,
        doc_versions=doc_versions,
    )


def test_질문_버전과_같은_문서를_문서명과_무관하게_고른다():
    s = scope({1: "1.2", 2: "1.2.0", 3: "1.3", 4: "01.2"})
    assert s.doc_ids_with_version("1.2") == frozenset({1, 2, 4})


def test_같은_버전이_없으면_빈_집합이다_최신으로_대신하지_않는다():
    assert scope({1: "1", 2: "2"}).doc_ids_with_version("3") == frozenset()


def test_질문_버전이_형식이_아니면_빈_집합이다():
    assert scope({1: "1"}).doc_ids_with_version("v1") == frozenset()


def test_doc_ids_밖의_문서는_고르지_않는다():
    s = scope({1: "1", 2: "1"}, doc_ids={1})
    assert s.doc_ids_with_version("1") == frozenset({1})


def test_버전이_깨진_문서는_0_버전으로도_고르지_않는다():
    s = scope({1: "1", 2: "v0", 3: None, 4: b"0"})
    assert s.doc_ids_with_version("0") == frozenset()


def test_doc_versions는_필수다():
    with pytest.raises(TypeError):
        SearchScope(access_level=1, doc_ids=frozenset({1}), latest_doc_ids=frozenset({1}), collection="c", db_version=1)


def test_doc_ids의_버전이_빠지면_만들_때_ValueError():
    with pytest.raises(ValueError, match=r"\[2, 3\]"):
        scope({1: "1"}, doc_ids={1, 2, 3})


def test_빈_범위는_빈_doc_versions로_만든다():
    assert scope({}).doc_ids_with_version("1") == frozenset()


def test_넘긴_dict를_나중에_바꿔도_범위는_그대로다():
    versions = {1: "1"}
    s = scope(versions)
    versions[1] = "2"
    assert s.doc_ids_with_version("1") == frozenset({1})
    assert s.doc_ids_with_version("2") == frozenset()
    with pytest.raises(TypeError):
        s.doc_versions[1] = "2"   # 읽기 전용


def test_hash가_되고_같은_범위는_같다():
    a, b = scope({1: "1"}), scope({1: "1"})
    assert a == b and hash(a) == hash(b)
    assert len({a, b}) == 1
    assert scope({1: "1"}) != scope({1: "2"})   # 버전이 다르면 다른 범위(hash에서만 뺐다)
