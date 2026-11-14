from __future__ import annotations

from pathlib import Path

import pytest

from ondevice_rag.server.documents.manual_chunker import ManualChunker
from ondevice_rag.server.documents.original_file_store import OriginalFileStore
from ondevice_rag.server.documents.document_catalog_service import DocumentCatalogService
from ondevice_rag.server.documents.document_deletion_service import DocumentDeletionService
from ondevice_rag.server.sync.db_version_ledger import DbVersionLedger


class FakeVectorStore:
    def __init__(self):
        self.items = {}
    def delete_chunks_of_document(self, doc_id, collection=None):
        selected=[key for key,value in self.items.items() if value==doc_id]
        for key in selected: self.items.pop(key)
        return len(selected)
    def count_chunks_of_document(self, doc_id, collection=None):
        return sum(value==doc_id for value in self.items.values())


def _insert_doc(conn, name="Manual", version="1", level=1, status="REGISTERED", path="originals/1/Manual_v1.pdf"):
    cur=conn.execute(
      """INSERT INTO documents(doc_name,version,access_level,equipment,status,chunk_count,
         original_path,file_hash,uploaded_at,registered_at)
         VALUES (?,?,?,?,?,0,?,'hash',CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)""",
      (name,version,level,"공통",status,path))
    return int(cur.lastrowid)


def test_original_store_filename_validation_atomic_save_and_safe_remove(tmp_path):
    store=OriginalFileStore(tmp_path)
    with pytest.raises(ValueError): store.parse_filename("../escape.pdf")
    with pytest.raises(ValueError): store.parse_filename("manual.pdf")
    path,digest=store.save_original("Manual_v1.2.pdf",b"pdf-bytes",2)
    assert path.exists()
    assert len(digest)==64
    store.remove_original(path)
    assert not path.exists()
    with pytest.raises(ValueError): store.remove_original(tmp_path/"outside.pdf")


def test_manual_chunker_uses_overlap_and_increments_sequence():
    chunker=ManualChunker(chunk_tokens=5,overlap_tokens=2)
    chunks=chunker.split_pages(["one two three four five six seven eight"])
    assert len(chunks)==2
    assert chunks[0].chunk_seq==0 and chunks[1].chunk_seq==1
    assert chunks[0].text.endswith("five")
    assert chunks[1].text.startswith("four")


def test_document_scope_contains_doc_versions_and_latest_version(server_database):
    one=_insert_doc(server_database,version="1.9")
    two=_insert_doc(server_database,version="1.10")
    hidden=_insert_doc(server_database,name="Secret",version="3",level=3)
    server_database.commit()
    scope=DocumentCatalogService(server_database).current_scope(2)
    assert scope.doc_ids==frozenset({one,two})
    assert scope.latest_doc_ids==frozenset({two})
    assert scope.doc_versions=={one:"1.9",two:"1.10"}
    assert scope.doc_ids_with_version("1.9")==frozenset({one})


def test_delete_marks_and_removes_document_and_bumps_version(server_database,tmp_path):
    doc_id=_insert_doc(server_database,path=str(tmp_path/"originals"/"Manual_v1.pdf"))
    original=tmp_path/"originals"/"Manual_v1.pdf"
    original.parent.mkdir(parents=True)
    original.write_bytes(b"pdf")
    vector=FakeVectorStore()
    vector.items["c1"]=doc_id
    db_path=tmp_path/"server.sqlite3"
    # use fixture connection's database file by using its PRAGMA database_list
    db_file=Path(server_database.execute("PRAGMA database_list").fetchone()[2])
    def connect():
        from ondevice_rag.ragcore.database import connect_database
        return connect_database(db_file)
    server_database.commit()
    service=DocumentDeletionService(db_connect=connect,original_store=OriginalFileStore(tmp_path),vector_store=vector)
    report=service.delete_documents([doc_id])
    assert report.success_count==1
    check=connect()
    try:
        assert check.execute("SELECT 1 FROM documents WHERE doc_id=?",(doc_id,)).fetchone() is None
        assert DbVersionLedger.current_version(check)==1
    finally:
        check.close()
    assert not original.exists()
    assert vector.count_chunks_of_document(doc_id)==0


def test_delete_failure_keeps_deleting_state_for_retry(server_database,tmp_path):
    doc_id=_insert_doc(server_database,path=str(tmp_path/"originals"/"Manual_v1.pdf"))
    server_database.commit()
    db_file=Path(server_database.execute("PRAGMA database_list").fetchone()[2])
    def connect():
        from ondevice_rag.ragcore.database import connect_database
        return connect_database(db_file)
    service=DocumentDeletionService(db_connect=connect,original_store=OriginalFileStore(tmp_path),vector_store=None)
    report=service.delete_documents([doc_id])
    assert report.failure_count==1
    check=connect()
    try:
        row=check.execute("SELECT status FROM documents WHERE doc_id=?",(doc_id,)).fetchone()
        assert row["status"]=="DELETING"
        assert DbVersionLedger.current_version(check)==1
    finally:
        check.close()
