"""PDF resume text extraction."""

from __future__ import annotations

from pathlib import Path

from pypdf import PdfReader
from pypdf.errors import PyPdfError


def extract_resume_text(path: str | Path) -> str:
    """Return the text of a PDF resume (or a .txt/.md file).

    Raises FileNotFoundError / ValueError with user-actionable messages.
    """
    p = Path(path).expanduser()
    if not p.is_file():
        raise FileNotFoundError(f"resume not found: {p}")
    if p.suffix.lower() != ".pdf":
        return p.read_text(encoding="utf-8").strip()
    try:
        text = "\n".join(page.extract_text() or "" for page in PdfReader(str(p)).pages).strip()
    except PyPdfError as exc:
        raise ValueError(f"could not read PDF: {exc}") from exc
    if not text:
        raise ValueError("PDF has no extractable text (scanned image?). Export a text-based PDF.")
    return text
