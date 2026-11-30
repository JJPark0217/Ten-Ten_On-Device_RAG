"""Regressions for PR31 review N1/N2/N4/N5/N13."""
import pytest
from ondevice_rag.ragcore.safe.numeric_fact_extractor import NumericFactExtractor
from ondevice_rag.ragcore.pipeline.query_pipeline import QueryPipeline
from ondevice_rag.ragcore.analysis.query_metadata_extractor import QueryMetadataExtractor

@pytest.mark.parametrize('text,expected', [
    ('경보 설정 압력 150 kPa', '경보값'),
    ('경보 기준 압력 150 kPa', '경보값'),
    ('정상 압력 100 kPa', '운전값'),
    ('운전 압력 100~120 kPa', '운전값/범위'),
    ('경보 압력 150~160 kPa', '경보값/범위'),
])
def test_qualifier_and_range_context(text, expected):
    assert {fact.context for fact in NumericFactExtractor().extract_facts(text, ('압력',))} == {expected}

@pytest.mark.parametrize('text,value', [
    ('운전 압력 0.5 MPa', 500),
    ('운전 압력 1 kgf/cm²', 98.0665),
    ('운전 압력 1 kgf/cm2', 98.0665),
])
def test_pressure_units(text, value):
    facts = NumericFactExtractor().extract_facts(text, ('압력',))
    assert len(facts) == 1
    assert facts[0].unit == 'kPa'
    assert facts[0].value == pytest.approx(value)

@pytest.mark.parametrize('code,evidence', [
    ('RS485', 'RS-485 통신 설정'),
    ('AL05', 'AL-05 알람'),
    ('SUS304', 'SUS 304 소재'),
    ('DN50', 'DN 50 규격'),
    ('CH1', 'CH.1 채널'),
    ('IEC 61010', 'IEC 61010-1 규격'),
])
def test_equivalent_unknown_codes(code, evidence):
    assert QueryPipeline._code_in_chunks(code, [type('Hit', (), {'text': evidence})()])

@pytest.mark.parametrize('question', ['LED 3번 깜빡임', 'STEP 3 실행', 'kPa 150 압력', 'MPa 1',
                                      'rpm 1800', 'RPM 1800', 'Hz 60', 'hZ 60', 'kHz 2', 'kW 15', 'kWh 10',
                                      'bar 10', 'mbar 5', 'psi 150', 'psig 100',
                                      'rpm 1500-1800 범위 맞아?', 'Hz 50-60', 'bar 5-10 사이'])
def test_common_words_not_unknown_codes(question):
    assert not QueryMetadataExtractor().extract(question).unknown_codes


@pytest.mark.parametrize('code', ['MEP-999', 'AL05', 'RS485'])
def test_units_do_not_hide_actual_unknown_codes(code):
    assert QueryMetadataExtractor().extract(f'rpm 1800 {code}').unknown_codes == (code,)


@pytest.mark.parametrize('code', ['BAR-01', 'RPM-01', 'KW-15', 'PSI-200', 'HZ-3', 'RPM1800', 'BAR2',
                                  'bar 10A', 'rpm 1800rpm'])
def test_unit_like_codes_without_space_stay_unknown(code):
    # 단위와 숫자를 띄어 쓴 꼴만 단위로 본다. 하이픈·붙여 쓴 꼴은 센서·경보 코드일 수 있다(#125 검토).
    assert QueryMetadataExtractor().extract(f'{code} 고장').unknown_codes == (code,)


@pytest.mark.parametrize('question,code', [
    # 번호가 앞에 오고 이름이 붙은 꼴, 펌프·모터 밖의 설비 종류도 장비 코드다(다른 호기 문서로 답하지 않게)
    ('2호기 급수펌프 점검 주기는?', '2호기 급수펌프'),
    ('2번 컨베이어 점검 주기는?', '2번 컨베이어'),
    ('냉각탑 2호기 점검 주기는?', '냉각탑 2호기'),
])
def test_korean_device_codes_beyond_pump_and_motor(question, code):
    assert QueryMetadataExtractor().extract(question).unknown_codes == (code,)


@pytest.mark.parametrize('question', ['2번 펌프실 점검?', '2번 탱크로리 점검?', '3호 보일러실 환기는?', '2번 스팬 길이는?',
                                      '펌프 2호기실 환기는?'])
def test_code_followed_by_other_hangul_is_not_a_device_code(question):
    # 근거 쪽 확인(_code_in_chunks)과 같은 경계: 조사가 아닌 한글이 붙으면 다른 것(방·차량·길이)이다
    assert not QueryMetadataExtractor().extract(question).unknown_codes
