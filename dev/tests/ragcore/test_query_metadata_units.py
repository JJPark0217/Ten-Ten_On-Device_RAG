import pytest
from ondevice_rag.ragcore.analysis.query_metadata_extractor import QueryMetadataExtractor

@pytest.mark.parametrize('query', ['rpm 1800','Hz 60','kW 15','bar 10','psi 150', 'RPM 1800', 'hZ 60', 'LED 3번 깜빡임','STEP 3 실행','kPa 150 압력', 'MPa 1'])
def test_common_words_not_unknown_codes(query):
    assert QueryMetadataExtractor().extract(query).unknown_codes == ()

@pytest.mark.parametrize('code', ['MEP-999', 'AL05', 'RS485'])
def test_units_do_not_hide_actual_unknown_codes(code):
    assert QueryMetadataExtractor().extract(f'rpm 1800 {code}').unknown_codes == (code,)
