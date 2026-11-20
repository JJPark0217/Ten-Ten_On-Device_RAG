"""Basic build: accept a generated answer without extra models."""
from ..domain.enums import AnswerCheckMethod
from ..domain.exceptions import GenerationCancelled
from ..domain.objects import AnswerCheck


class PassThroughAnswerChecker:
    def check(self, ctx, answer, cancel_requested=None) -> AnswerCheck:
        if cancel_requested is not None and cancel_requested():
            raise GenerationCancelled("Query cancelled")
        return AnswerCheck(method=AnswerCheckMethod.NONE, passed=True, agreeing=1, total=1, timed_out=0)
