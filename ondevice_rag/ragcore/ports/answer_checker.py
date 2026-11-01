"""답변 검증 포트 (상세설계서 4.2절).

서버: EnsembleAnswerVerifier / 단말기: OfflineAnswerRechecker
기본 구현: PassThroughAnswerChecker (항상 통과)
기본 구현과 검증 확장의 경계이며, 구현을 바꿔도 QueryPipeline은 바뀌지 않는다.
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from ondevice_rag.ragcore.domain.objects import (
        AnswerCheck,
        GeneratedAnswer,
        QueryContext,
    )


class AnswerChecker(Protocol):
    def check(self, ctx: QueryContext, answer: GeneratedAnswer) -> AnswerCheck: ...
