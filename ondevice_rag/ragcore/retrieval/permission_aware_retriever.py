"""Build search filters and check every returned chunk again."""
from __future__ import annotations
from ..domain.objects import RetrievalResult, QueryMeta, SearchScope


class PermissionAwareRetriever:
    def __init__(self, vector_store):
        self.store = vector_store

    def retrieve(self, query_vector, meta: QueryMeta, scope: SearchScope, k: int = 10) -> RetrievalResult:
        permitted = scope.doc_ids_with_version(meta.version) if meta.version else (scope.doc_ids & scope.latest_doc_ids)
        if not permitted or k <= 0:
            return RetrievalResult()
        clauses = [{"doc_id": {"$in": sorted(permitted)}}]
        if meta.equipment:
            clauses.append({"equipment": {"$in": [meta.equipment, "공통"]}})
        where = clauses[0] if len(clauses) == 1 else {"$and": clauses}
        matches = self.store.search_similar(query_vector, k, where, collection=scope.collection)
        allowed, dropped = [], 0
        for hit in matches:
            if (hit.doc_id not in permitted or hit.access_level > scope.access_level or
                (meta.equipment and hit.equipment not in (meta.equipment, "공통"))):
                dropped += 1
                continue
            allowed.append(hit)
        return RetrievalResult(tuple(allowed[:k]), dropped)
