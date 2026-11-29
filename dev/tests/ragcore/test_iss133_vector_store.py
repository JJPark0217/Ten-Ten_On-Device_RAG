import inspect
import numpy as np
import pytest
from ondevice_rag.ragcore.domain.objects import ChunkRecord
from ondevice_rag.ragcore.adapters.chroma_vector_store import ChromaVectorStore
from ondevice_rag.ragcore.ports.vector_store import VectorStore
from dev.tests.device.fake_vector_store import FakeVectorStore

class MemoryCollection:
    def __init__(self): self.rows={}; self.get_calls=[]
    def upsert(self,ids,documents,embeddings,metadatas):
        self.rows.update(zip(ids,documents))
    def get(self,ids,include):
        self.get_calls.append((ids,include))
        found=[uid for uid in reversed(ids) if uid in self.rows]
        return {'ids':found,'documents':[self.rows[uid] for uid in found]}

class MemoryClient:
    def __init__(self): self.collections={}
    def get_or_create_collection(self,name,metadata): return self.collections.setdefault(name,MemoryCollection())
    def get_collection(self,name): return self.collections[name]
    def list_collections(self): return list(self.collections)

@pytest.fixture
def chunks():
    return [ChunkRecord('1',1,'doc','1',1,'s',1,'PUMP','alpha',0),
            ChunkRecord('2',2,'doc','1',1,'s',1,'공통','beta',0),
            ChunkRecord('3',3,'doc','1',1,'s',1,'OTHER','gamma',0)]

@pytest.mark.parametrize('factory',[lambda:FakeVectorStore(),lambda:ChromaVectorStore('unused',client=MemoryClient())])
def test_get_texts_contract(factory,chunks):
    store=factory(); store.add_chunks(chunks,np.eye(3),'chunks_one')
    assert store.get_texts(['1','missing','1','2'],'chunks_one') == {'1':'alpha','2':'beta'}
    assert store.get_texts(['1'],'chunks_other')=={}
    assert store.get_texts([],'chunks_one')=={}
    assert store.get_texts(['1'])=={}
    assert list(inspect.signature(store.get_texts).parameters)==list(inspect.signature(VectorStore.get_texts).parameters)[1:]

def test_strict_collection(chunks):
    device=ChromaVectorStore('unused',None,MemoryClient())
    with pytest.raises(ValueError,match='collection'): device.add_chunks([],np.empty((0,3)))
    with pytest.raises(ValueError,match='collection'): device.get_texts([])
    with pytest.raises(ValueError,match='collection'): device.search_similar(np.ones(3),1,{})
    device.add_chunks(chunks,np.eye(3),'chunks_one')
    assert device.get_texts(['1'],'chunks_one')=={'1':'alpha'}
    server=ChromaVectorStore('unused',client=MemoryClient())
    server.add_chunks(chunks,np.eye(3))
    assert server.get_texts(['1'])=={'1':'alpha'}

def test_nested_and_where(chunks):
    store=FakeVectorStore(); store.add_chunks(chunks,np.eye(3),'chunks_one')
    where={'$and':[{'doc_id':{'$in':[1,2]}},{'$and':[{'equipment':{'$in':['PUMP','공통']}},{'access_level':1}]}]}
    assert {h.chunk_id for h in store.search_similar(np.ones(3),3,where,'chunks_one')}=={'1','2'}
    with pytest.raises(ValueError): store.search_similar(np.ones(3),3,{'$and':[{'doc_id':999},{'equipment':{'$lte':2}}]},'chunks_one')
    assert store.search_similar(np.ones(3),-1,where,'chunks_one')==[]
    assert store.search_similar(np.ones(3),3,where,'absent')==[]

@pytest.mark.parametrize('where',[{'$and':[]},{'$and':[{'doc_id':1}]},{'$and':'invalid'},{'$and':[{'doc_id':1},{'access_level':1}],'doc_id':1},{'$and':[{}, {'doc_id':1}]}])
def test_invalid_and_where(chunks,where):
    store=FakeVectorStore();store.add_chunks(chunks,np.eye(3))
    with pytest.raises(ValueError): store.search_similar(np.ones(3),3,where)
