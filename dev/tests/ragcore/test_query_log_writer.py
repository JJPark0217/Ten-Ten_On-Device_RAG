import json
import pytest
from ondevice_rag.ragcore.domain.enums import ConfidenceLevel
from ondevice_rag.ragcore.domain.objects import QueryContext, SearchScope, ConfidenceAssessment
from ondevice_rag.ragcore.pipeline.query_log_writer import QueryLogWriter

@pytest.mark.parametrize('score',[None,0.0,0.8])
def test_log_without_first_confidence(tmp_path,score):
    ctx=QueryContext.start('question',SearchScope(1,frozenset(),frozenset(),'manual_chunks',1,{}),None)
    ctx.second_score=score
    writer=QueryLogWriter(tmp_path);writer.write(ctx)
    data=json.loads(next((tmp_path/'logs').glob('*.jsonl')).read_text())
    assert data['confidence']==dict(s1=None,mean_s=None,ec=None,sq=None,score=None,level=None,second_score=score)

def test_log_with_first_confidence(tmp_path):
    ctx=QueryContext.start('question',SearchScope(1,frozenset(),frozenset(),'manual_chunks',1,{}),None)
    ctx.confidence=ConfidenceAssessment(.9,.8,.7,1,.85,ConfidenceLevel.HIGH)
    ctx.second_score=.95
    data=QueryLogWriter(tmp_path).build_record(ctx)['confidence']
    assert data['score']==.85 and data['second_score']==.95 and data['level']=='HIGH'
