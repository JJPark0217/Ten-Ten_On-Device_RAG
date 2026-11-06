
from ..domain.objects import QueryMeta


class QueryMetadataExtractor:
    
    MEASURED_TERMS = (
        "압력",
        "온도",
        "전압",
        "전류",
        "진동",
    )

   
    def extract(self, question: str) -> QueryMeta:
        measured_terms = tuple(
            term for term in self.MEASURED_TERMS
            if term in question
        )

        return QueryMeta(
            equipment=None,
            version=None,
            measured_terms=measured_terms,
        )

