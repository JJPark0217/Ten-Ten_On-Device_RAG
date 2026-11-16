"""Simple comparison RAG: fixed k=6 and no routing or risk checks."""
from __future__ import annotations
from ondevice_rag.ragcore.domain.enums import ProcessingMode
from ondevice_rag.ragcore.generation.answer_generator import AnswerGenerator
from ondevice_rag.ragcore.retrieval.permission_aware_retriever import PermissionAwareRetriever
from ondevice_rag.ragcore.analysis.query_metadata_extractor import QueryMetadataExtractor
from ondevice_rag.ragcore.analysis.rule_loader import load_rules, default_rules_path, make_rule_components


class BaselineRag:
    def __init__(self, embedder, vector_store, engine, metadata_extractor=None, rules_path=None):
        self.embedder = embedder
        self.retriever = PermissionAwareRetriever(vector_store)
        self.engine = engine
        # Use the same equipment and version rules as the adaptive path.
        source = rules_path if rules_path is not None else default_rules_path()
        rule_metadata = make_rule_components(load_rules(source))[1] if source.is_file() else None
        self.metadata = metadata_extractor or rule_metadata or QueryMetadataExtractor()
        self.generator = AnswerGenerator(k_by_mode={"NORMAL": 6})

    def run(self, question, scope):
        if hasattr(self.embedder, "embed_query"):
            vector = self.embedder.embed_query(question)[0]
        else:
            vector = self.embedder.embed_texts([question])[0]
        meta = self.metadata.extract(question)
        result = self.retriever.retrieve(vector, meta, scope, k=6)
        if not result.hits:
            return {"status": "NO_RESULT", "answer": None, "sources": []}
        answer = self.generator.generate(question, result.hits, ProcessingMode.NORMAL, self.engine)
        return {"status": "ANSWERED", "answer": answer.text,
                "sources": [{"doc_name": s.doc_name, "version": s.version,
                             "page": s.page, "chunk_id": s.chunk_id} for s in answer.sources]}
