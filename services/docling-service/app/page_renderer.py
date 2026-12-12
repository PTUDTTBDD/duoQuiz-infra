"""PDF rendering to WebP previews via Poppler + Pillow with per-page progress."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import TypedDict

from pdf2image import convert_from_path
from PIL import Image
from pypdf import PdfReader

MAX_PDF_PAGES = 150
MAX_PREVIEW_WIDTH = 1440
WEBP_QUALITY = 82
RENDER_BATCH_SIZE = 4


class RenderedPageInfo(TypedDict):
    page_number: int
    width: int
    height: int
    local_webp_path: str


def render_pages_to_webp(
    pdf_path: Path,
    output_dir: Path,
    on_page_rendered: Callable[[int, int], None] | None = None,
) -> list[RenderedPageInfo]:
    """Validate page count and render each PDF page as an optimized WebP image."""
    reader = PdfReader(str(pdf_path))
    total_pages = len(reader.pages)
    if total_pages == 0:
        raise ValueError("PDF file contains zero pages.")
    if total_pages > MAX_PDF_PAGES:
        raise ValueError(f"PDF exceeds maximum allowed {MAX_PDF_PAGES} pages (got {total_pages}).")

    output_dir.mkdir(parents=True, exist_ok=True)
    results: list[RenderedPageInfo] = []

    for batch_start in range(1, total_pages + 1, RENDER_BATCH_SIZE):
        batch_end = min(total_pages, batch_start + RENDER_BATCH_SIZE - 1)
        rendered_paths = convert_from_path(
            str(pdf_path),
            dpi=150,
            fmt="png",
            first_page=batch_start,
            last_page=batch_end,
            output_folder=str(output_dir),
            paths_only=True,
        )

        for offset, rendered_path in enumerate(rendered_paths):
            page_no = batch_start + offset
            with Image.open(rendered_path) as source:
                image = source.copy()
            if image.width > MAX_PREVIEW_WIDTH:
                ratio = MAX_PREVIEW_WIDTH / float(image.width)
                target_size = (MAX_PREVIEW_WIDTH, max(1, int(image.height * ratio)))
                resized = image.resize(target_size)
                image.close()
                image = resized

            webp_path = output_dir / f"page-{page_no:04d}.webp"
            image.save(webp_path, format="WEBP", quality=WEBP_QUALITY, method=4)
            results.append(
                {
                    "page_number": page_no,
                    "width": image.width,
                    "height": image.height,
                    "local_webp_path": str(webp_path),
                }
            )
            image.close()
            Path(rendered_path).unlink(missing_ok=True)

            if on_page_rendered is not None:
                on_page_rendered(page_no, total_pages)

    return results
