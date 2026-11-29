import pytest
from ondevice_rag.ragcore.safe.numeric_fact_extractor import NumericFactExtractor

@pytest.mark.parametrize('word,context', [('경보','경보값'),('경고','경보값'),('알람','경보값'),('정지','차단값'),('차단','차단값'),('트립','차단값'),('설정','설정값'),('목표','설정값'),('상한','상한'),('최대','상한'),('하한','하한'),('최소','하한'),('정상','운전값'),('운전','운전값')])
def test_state_belongs_to_following_value(word,context):
    facts=NumericFactExtractor().extract_facts(f'압력 100 kPa {word} 150 kPa',('압력',))
    assert [(f.value,f.context) for f in facts] == [(100,'운전값'),(150,context)]

@pytest.mark.parametrize('text,expected', [
 ('정상 압력 100 kPa 경보 150 kPa 정지 200 kPa',[(100,'운전값'),(150,'경보값'),(200,'차단값')]),
 ('압력 100 kPa 이상이면 경보',[(100,'경보값')]),
 ('압력 100 kPa에서 경보',[(100,'경보값')]),
 ('압력 100~150 kPa',[(100,'범위'),(150,'범위')]),
 ('압력 100 kPa 경보값: 150 kPa',[(100,'운전값'),(150,'경보값')]),
 ('압력 100 kPa 경보 압력 150 kPa',[(100,'운전값'),(150,'경보값')]),
])
def test_numeric_context_regressions(text,expected):
    facts=NumericFactExtractor().extract_facts(text,('압력',))
    assert [(f.value,f.context) for f in facts] == expected
