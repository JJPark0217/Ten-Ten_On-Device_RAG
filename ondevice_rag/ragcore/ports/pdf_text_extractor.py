"""PDF 텍스트 추출 포트 (상세설계서 4.2절). 구현: PyMuPdfTextExtractor."""
from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from ondevice_rag.ragcore.domain.objects import PageText


class PdfTextExtractor(Protocol):
    def extract_pages(self, pdf_path: Path) -> list[PageText]:
        """실패 시 PdfExtractionError(reason)를 던진다."""
        ...
