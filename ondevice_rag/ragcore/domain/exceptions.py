"""공통 코어 예외 (상세설계서 4.2절)."""
from __future__ import annotations

from .enums import PdfFailReason


class PdfExtractionError(Exception):
    """PdfTextExtractor.extract_pages가 PDF를 읽지 못했을 때 던진다.

    reason으로 원인을 구분한다. 호출한 쪽(IngestionWorker)이 reason을 5.3절 등록 실패 사유로
    바꿔 결과에 남기고 화면에 문구를 보여 준다. 텍스트가 거의 없는 PDF(NO_TEXT)는 이 예외가 아니라
    IngestionWorker가 추출된 페이지를 보고 판정한다(PdfFailReason 설명 참고).
    """

    def __init__(self, reason: PdfFailReason, detail: str = "") -> None:
        super().__init__(f"{reason}: {detail}" if detail else str(reason))
        self.reason = reason
        self.detail = detail   # 라이브러리가 낸 원래 오류 메시지 등. 로그용이며 화면에는 쓰지 않는다


class GenerationCancelled(Exception):
    """사용자가 로딩 화면에서 '취소'를 눌러 LLM 생성을 멈췄을 때 LlmEngine이 던진다 (C-31, 6.3절).

    처리 실패(ERROR)와 구분하기 위한 예외다. 만들던 답변은 버린다.
    """
