"""独立严格验收反例。运行：PYTHONPATH=<project-root> python -m pytest <this_file> -q"""
from __future__ import annotations
from dataclasses import replace
from tempfile import TemporaryDirectory

import pytest

from ondevice_rag.ragcore.domain.objects import QueryMeta
from ondevice_rag.ragcore.domain.enums import AbstainReason, QueryStatus
from ondevice_rag.ragcore.safe.chunk_consistency_checker import ChunkConsistencyChecker
from ondevice_rag.ragcore.safe.numeric_fact_extractor import NumericFactExtractor
from ondevice_rag.ragcore.analysis.query_metadata_extractor import QueryMetadataExtractor
from ondevice_rag.ragcore.pipeline.query_pipeline import QueryPipeline
from ondevice_rag.ragcore.pipeline.query_log_writer import QueryLogWriter
from dev.tests.ragcore.test_haoqian_hardening import FakeEmbedder, FakeEngine, _scope, _chunk


def check(a: str, b: str, same_title: bool = False):
    left = _chunk(1, "SAME" if same_title else "A", a)
    right = _chunk(2, "SAME" if same_title else "B", b)
    return ChunkConsistencyChecker().check(
        [left, right], QueryMeta(measured_terms=("압력",)))


@pytest.mark.parametrize('a,b,conflict', [
    ('운전 압력 100~150 kPa', '운전 압력 100~150 kPa', False),
    ('운전 압력 100~150 kPa', '운전 압력 100~200 kPa', True),
    ('운전 압력 100~150 kPa', '운전 압력 100 kPa', True),
    ('운전 압력 100~150 kPa', '경보 압력 100~200 kPa', False),
    ('압력 범위 100~150 kPa', '압력 범위 1~1.5 bar', False),
    ('운전 압력 100~150 kPa', '운전 압력 100~160 kPa, 운전 압력 120~150 kPa', True),
])
def test_positive_range_controls(a,b,conflict):
    assert (check(a,b).reason is AbstainReason.VALUE_CONFLICT) == conflict


@pytest.mark.parametrize('text,expected', [
    ('압력 150 kPa에서 경보하고 100 kPa에서 운전', [(150, '경보값'), (100, '운전값')]),
    ('운전 압력 100~150 kPa 경보 압력 200 kPa', [(100,'운전값/범위'), (150,'운전값/범위'), (200,'경보값')]),
    ('경보 온도 90°C 압력 100 kPa', [(100, '운전값')]),
])
def test_positive_numeric_controls(text, expected):
    found = NumericFactExtractor().extract_facts(text, ('압력',))
    assert [(f.value, f.context) for f in found] == expected


def test_safe_secondary_very_low_must_abstain():
    """第一次检索可信，扩展检索极低置信；不应引用低质量二次证据生成答案。"""
    class Store:
        def __init__(self): self.count = 0
        def search_similar(self, vector, k, where, collection=None):
            self.count += 1
            sim = 0.95 if self.count == 1 else 0.05
            return [replace(_chunk(1, 'A', 'MEP-803A 과열 압력 20 kPa'), similarity=sim)]
    with TemporaryDirectory() as folder:
        store = Store()
        pipe = QueryPipeline(embedder=FakeEmbedder(), vector_store=store,
                             engine=FakeEngine(), log_writer=QueryLogWriter(folder))
        result = pipe.run('MEP-803A 과열 압력', _scope())
        assert store.count == 2
        assert result.status is QueryStatus.ABSTAINED, f'Got {result.status}/{result.processing_mode}'


def test_identical_single_number_described_as_range_is_not_a_conflict():
    """语义不完整的范围记录需特殊处理，不能把完全相同的记录判成互相矛盾。"""
    report = check('압력 범위 100 kPa', '압력 범위 100 kPa')
    assert report.reason is not AbstainReason.VALUE_CONFLICT


def test_separate_singletons_not_silently_paired_as_range():
    """两句独立单值不是连续范围，不应被跨句拼接成一个区间。"""
    report = check('압력 범위 100 kPa. 압력 범위 200 kPa', '압력 범위 100~200 kPa')
    assert report.reason is AbstainReason.VALUE_CONFLICT


def test_different_documents_same_title_and_version_must_be_compared():
    report = check('압력 100 kPa', '압력 200 kPa', same_title=True)
    assert report.reason is AbstainReason.VALUE_CONFLICT


def test_conflict_payload_must_show_changed_range_endpoint():
    report = check('압력 범위 100~150 kPa', '압력 범위 100~200 kPa')
    assert report.reason is AbstainReason.VALUE_CONFLICT
    values = [item.value for c in report.conflicts for item in c.values]
    assert 150 in values and 200 in values, f'Payload only contains: {values}'


def test_known_code_variants():
    assert QueryPipeline._code_in_chunks('RS485', [type('H', (), {'text':'RS-485'})()])
    assert QueryMetadataExtractor().extract('LED 3번 깜빡임').unknown_codes == ()
