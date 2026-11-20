"""Regression cases derived from PR31 review; no real manuals are bundled."""
import pytest
from ondevice_rag.ragcore.safe.numeric_fact_extractor import NumericFactExtractor

@pytest.mark.parametrize('sentence, expected', [
    ('압력 150 kPa에서 경보하고 100 kPa에서 운전', [(150, '경보값'), (100, '운전값')]),
    ('운전 압력 100~150 kPa 경보 압력 200 kPa', [(100, '운전값/범위'), (150, '운전값/범위'), (200, '경보값')]),
    ('경보 설정 압력 150 kPa', [(150, '경보값')]),
    ('차단 기준 온도 90°C', [(90, '차단값')]),
    ('운전 압력 0.5 MPa', [(500, '운전값')]),
])
def test_value_specific_qualifiers(sentence, expected):
    term = '온도' if '온도' in sentence else '압력'
    result = NumericFactExtractor().extract_facts(sentence, (term,))
    assert [(round(f.value, 5), f.context) for f in result] == expected
