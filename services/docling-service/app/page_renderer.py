"""PDF rendering to WebP previews via Poppler + Pillow with parallel batching and per-page progress."""

from __future__ import annotations

import os
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import TypedDict

from pdf2image import convert_from_path
from PIL import Image
from pypdf import PdfReader

MAX_PDF_PAGES = max(1, int(os.environ.get("MAX_PDF_PAGES", "250")))
MAX_PREVIEW_WIDTH = 1440
WEBP_QUALITY = 82
RENDER_BATCH_SIZE = 8
PDF_RENDER_THREADS = 4
WEBP_ENCODE_WORKERS = 4


class RenderedPageInfo(TypedDict):
    page_number: int
    width: int
    height: int
    local_webp_path: str


def _convert_png_to_webp(page_no: int, rendered_path: str, output_dir: Path) -> RenderedPageInfo:
    try:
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
        info: RenderedPageInfo = {
            "page_number": page_no,
            "width": image.width,
            "height": image.height,
            "local_webp_path": str(webp_path),
        }
        image.close()
        return info
    finally:
        Path(rendered_path).unlink(missing_ok=True)


def render_pages_to_webp(
    pdf_path: Path,
    output_dir: Path,
    on_page_rendered: Callable[[int, int], None] | None = None,
) -> list[RenderedPageInfo]:
    """Validate page count (up to MAX_PDF_PAGES) and render each PDF page as an optimized WebP image."""
    reader = PdfReader(str(pdf_path))
    total_pages = len(reader.pages)
    if total_pages == 0:
        raise ValueError("PDF file contains zero pages.")
    if total_pages > MAX_PDF_PAGES:
        raise ValueError(f"PDF exceeds maximum allowed {MAX_PDF_PAGES} pages (got {total_pages}).")

    output_dir.mkdir(parents=True, exist_ok=True)
    results: list[RenderedPageInfo] = []
    done_pages = 0

    with ThreadPoolExecutor(max_workers=WEBP_ENCODE_WORKERS) as executor:
        for batch_start in range(1, total_pages + 1, RENDER_BATCH_SIZE):
            batch_end = min(total_pages, batch_start + RENDER_BATCH_SIZE - 1)
            rendered_paths = convert_from_path(
                str(pdf_path),
                dpi=150,
                fmt="png",
                first_page=batch_start,
                last_page=batch_end,
                thread_count=PDF_RENDER_THREADS,
                output_folder=str(output_dir),
                paths_only=True,
            )

            futures = [
                executor.submit(_convert_png_to_webp, batch_start + offset, rendered_path, output_dir)
                for offset, rendered_path in enumerate(rendered_paths)
            ]
            batch_results: list[RenderedPageInfo] = []
            for future in as_completed(futures):
                batch_results.append(future.result())
                done_pages += 1
                if on_page_rendered is not None:
                    on_page_rendered(done_pages, total_pages)

            batch_results.sort(key=lambda item: item["page_number"])
            results.extend(batch_results)

    return results
