"""Small preflight checks before rendering or OCR."""

from pathlib import Path

MAX_PDF_BYTES = 25 * 1024 * 1024


def validate_pdf_file(path: Path) -> None:
    size = path.stat().st_size
    if size == 0 or size > MAX_PDF_BYTES:
        raise ValueError("PDF must be 1 byte to 25 MB")
    with path.open("rb") as source:
        if source.read(5) != b"%PDF-":
            raise ValueError("Invalid PDF signature")
