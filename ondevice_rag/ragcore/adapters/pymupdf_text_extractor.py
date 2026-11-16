"""PyMuPDF adapter for original PDF ingestion (checklist C-33, design §4.2/§5.3)."""
from __future__ import annotations

from pathlib import Path

from ondevice_rag.ragcore.domain.enums import PdfFailReason
from ondevice_rag.ragcore.domain.exceptions import PdfExtractionError
from ondevice_rag.ragcore.domain.objects import PageText


class PyMuPdfTextExtractor:
    """Extract page text and font-size metadata, rejecting encrypted/unreadable PDFs."""

    def extract_pages(self, pdf_path: str | Path) -> list[PageText]:
        try:
            import fitz
        except ImportError as exc:
            raise RuntimeError("PyMuPDF is required; install deploy/server/requirements.txt") from exc

        path = Path(pdf_path)
        try:
            document = fitz.open(path)
        except Exception as exc:
            raise PdfExtractionError(PdfFailReason.CORRUPTED, f"PDF를 열 수 없습니다: {path.name}") from exc

        try:
            if bool(getattr(document, "needs_pass", False)) or bool(getattr(document, "is_encrypted", False)):
                raise PdfExtractionError(PdfFailReason.ENCRYPTED, f"암호화된 PDF입니다: {path.name}")
            pages: list[PageText] = []
            for index in range(document.page_count):
                try:
                    page = document.load_page(index)
                    text = page.get_text("text", sort=True) or ""
                    page_dict = page.get_text("dict", sort=True)
                    font_sizes: set[float] = set()
                    for block in page_dict.get("blocks", []):
                        for line in block.get("lines", []):
                            for span in line.get("spans", []):
                                size = span.get("size")
                                if isinstance(size, (int, float)) and not isinstance(size, bool):
                                    font_sizes.add(round(float(size), 2))
                    pages.append(PageText(index + 1, text, tuple(sorted(font_sizes))))
                except PdfExtractionError:
                    raise
                except Exception as exc:
                    raise PdfExtractionError(
                        PdfFailReason.CORRUPTED,
                        f"{path.name}의 {index + 1}페이지를 읽을 수 없습니다.",
                    ) from exc
            return pages
        finally:
            document.close()
