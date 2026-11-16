"""Basic build: accept a generated answer without extra models."""
from ..domain.enums import AnswerCheckMethod
from ..domain.objects import AnswerCheck


class PassThroughAnswerChecker:
    def check(self, ctx, answer) -> AnswerCheck:
        return AnswerCheck(method=AnswerCheckMethod.NONE, passed=True, agreeing=1, total=1, timed_out=0)
