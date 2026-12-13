"""Internal HTTP sidecar for PDF parsing, adaptive OCR, Markdown/asset extraction,
parallel S3/R2 uploads, live Redis progress, and WebP rendering."""

from __future__ import annotations

import logging
import os
import tempfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Literal

from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel, Field
from pypdf.errors import PdfReadError

from app.page_renderer import render_pages_to_webp
from app.parser import parse_pdf_document
from app.pdf_validation import validate_pdf_file
from app.progress_tracker import ProgressTracker
from app.storage_client import S3StorageClient

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("docling-service")

app = FastAPI(title="DuoQuiz Docling Sidecar", version="0.3.0")
progress_tracker = ProgressTracker()
MAX_UPLOAD_WORKERS = 10


class ParseDocumentRequest(BaseModel):
    document_id: str = Field(..., min_length=1)
    storage_key: str = Field(..., min_length=1)
    preview_prefix: str = Field(..., min_length=1)
    min_chars_per_page: int = Field(default=40, ge=0, le=1000)


class NormalizedBBox(BaseModel):
    x: float
    y: float
    width: float
    height: float


class ExtractedChunk(BaseModel):
    chunk_index: int
    element_type: Literal["paragraph", "heading", "list", "table", "figure", "formula", "ocr_text"]
    content: str
    bbox: NormalizedBBox | None
    content_hash: str
    image_storage_key: str | None = None
    metadata: dict[str, Any] | None = None


class ExtractedPage(BaseModel):
    page_number: int
    width: int
    height: int
    image_storage_key: str
    text_char_count: int
    is_skipped: bool
    skip_reason: str | None = None
    chunks: list[ExtractedChunk]


class SkippedPageInfo(BaseModel):
    page_number: int
    reason: str


class ParseDocumentResponse(BaseModel):
    document_id: str
    page_count: int
    skipped_pages: list[SkippedPageInfo]
    pages: list[ExtractedPage]


def get_storage_client() -> S3StorageClient:
    return S3StorageClient(
        endpoint_url=os.environ.get("S3_ENDPOINT", "http://minio:9000"),
        bucket=os.environ.get("S3_BUCKET", "duoquiz-media"),
        access_key=os.environ.get("S3_ACCESS_KEY", "minioadmin"),
        secret_key=os.environ.get("S3_SECRET_KEY", "minioadmin"),
        region_name=os.environ.get("S3_REGION", "auto"),
        force_path_style=os.environ.get("S3_FORCE_PATH_STYLE", "true").lower() != "false",
    )


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok", "service": "docling-service"}


@app.post("/internal/parse", response_model=ParseDocumentResponse)
def parse_document(payload: ParseDocumentRequest, request: Request) -> ParseDocumentResponse:
    request_id = request.headers.get("x-request-id", "unknown")
    logger.info("Parsing document document_id=%s request_id=%s", payload.document_id, request_id)
    storage = get_storage_client()

    progress_tracker.report(
        payload.document_id,
        percent=5,
        stage="DOWNLOADING",
        stage_label="Đang tải tệp PDF từ kho lưu trữ và kiểm tra hợp lệ...",
    )

    with tempfile.TemporaryDirectory(prefix=f"docling_{payload.document_id}_") as tmp_dir:
        tmp_path = Path(tmp_dir)
        pdf_path = tmp_path / "source.pdf"

        try:
            storage.download_file(payload.storage_key, pdf_path)
        except Exception as exc:
            logger.exception("Failed to download PDF document_id=%s request_id=%s", payload.document_id, request_id)
            raise HTTPException(status_code=404, detail=f"Storage object not found: {exc}") from exc

        try:
            validate_pdf_file(pdf_path)
        except (ValueError, PdfReadError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

        try:
            progress_tracker.report(
                payload.document_id,
                percent=10,
                stage="RENDERING_PAGES",
                stage_label="Đang chuẩn bị tách ảnh từng trang PDF...",
            )

            def _on_page_rendered(done: int, total: int) -> None:
                pct = 10 + int(round((done / max(1, total)) * 20))
                progress_tracker.report(
                    payload.document_id,
                    percent=pct,
                    stage="RENDERING_PAGES",
                    stage_label=f"Đang tách ảnh WebP trang {done} / {total}...",
                    processed_pages=done,
                    total_pages=total,
                )

            rendered_pages = render_pages_to_webp(
                pdf_path,
                tmp_path / "pages",
                on_page_rendered=_on_page_rendered,
            )
            total_pages = len(rendered_pages)

            progress_tracker.report(
                payload.document_id,
                percent=32,
                stage="PARSING_CONTENT",
                stage_label=f"Docling đang phân tích văn bản, bảng biểu & hình vẽ (0 / {total_pages} trang)...",
                processed_pages=0,
                total_pages=total_pages,
            )

            def _on_page_parsed(done: int, total: int) -> None:
                pct = 32 + int(round((done / max(1, total)) * 40))
                progress_tracker.report(
                    payload.document_id,
                    percent=pct,
                    stage="PARSING_CONTENT",
                    stage_label=f"Docling đang phân tích & OCR trang {done} / {total}...",
                    processed_pages=done,
                    total_pages=total,
                )

            def _on_math_page_refined(done: int, total: int) -> None:
                pct = 72 + int(round((done / max(1, total)) * 8))
                progress_tracker.report(
                    payload.document_id,
                    percent=pct,
                    stage="PARSING_CONTENT",
                    stage_label=f"Đang chuẩn hóa công thức toán học sang LaTeX ({done} / {total} trang)...",
                    processed_pages=total_pages,
                    total_pages=total_pages,
                )

            parsed_pages = parse_pdf_document(
                pdf_path=pdf_path,
                rendered_pages=rendered_pages,
                assets_dir=tmp_path / "assets",
                on_page_parsed=_on_page_parsed,
                on_math_page_refined=_on_math_page_refined,
            )

            prefix = payload.preview_prefix.rstrip("/")
            upload_tasks: list[tuple[Path, str]] = []
            response_pages: list[ExtractedPage] = []
            skipped_pages: list[SkippedPageInfo] = []

            for page in parsed_pages:
                image_key = f"{prefix}/page-{page['page_number']:04d}.webp"
                upload_tasks.append((Path(page["local_webp_path"]), image_key))

                extracted_chunks: list[ExtractedChunk] = []
                for chunk in page["chunks"]:
                    asset_storage_key: str | None = None
                    local_asset_path = chunk.get("local_asset_path")
                    asset_filename = chunk.get("asset_filename")
                    if local_asset_path and asset_filename:
                        asset_storage_key = f"{prefix}/assets/{asset_filename}"
                        upload_tasks.append((Path(local_asset_path), asset_storage_key))

                    extracted_chunks.append(
                        ExtractedChunk(
                            chunk_index=chunk["chunk_index"],
                            element_type=chunk["element_type"],
                            content=chunk["content"],
                            bbox=NormalizedBBox(**chunk["bbox"]) if chunk["bbox"] is not None else None,
                            content_hash=chunk["content_hash"],
                            image_storage_key=asset_storage_key,
                            metadata=chunk.get("metadata"),
                        )
                    )

                if page["is_skipped"] and page["skip_reason"]:
                    skipped_pages.append(
                        SkippedPageInfo(page_number=page["page_number"], reason=page["skip_reason"])
                    )

                response_pages.append(
                    ExtractedPage(
                        page_number=page["page_number"],
                        width=page["width"],
                        height=page["height"],
                        image_storage_key=image_key,
                        text_char_count=page["text_char_count"],
                        is_skipped=page["is_skipped"],
                        skip_reason=page["skip_reason"],
                        chunks=extracted_chunks,
                    )
                )

            # Parallel upload all page previews and cropped assets to R2/MinIO
            total_uploads = max(1, len(upload_tasks))
            uploaded_count = 0
            worker_count = min(MAX_UPLOAD_WORKERS, total_uploads)
            with ThreadPoolExecutor(max_workers=worker_count) as executor:
                future_map = {
                    executor.submit(storage.upload_file, local_path, object_key, "image/webp"): object_key
                    for local_path, object_key in upload_tasks
                }
                for future in as_completed(future_map):
                    future.result()
                    uploaded_count += 1
                    upload_pct = 80 + int(round((uploaded_count / total_uploads) * 15))
                    progress_tracker.report(
                        payload.document_id,
                        percent=upload_pct,
                        stage="UPLOADING_ASSETS",
                        stage_label=f"Đang tải ảnh trang & hình minh họa lên kho lưu trữ ({uploaded_count} / {total_uploads})...",
                        processed_pages=min(total_pages, int(round((uploaded_count / total_uploads) * total_pages))),
                        total_pages=total_pages,
                    )

            progress_tracker.report(
                payload.document_id,
                percent=96,
                stage="SAVING_RESULT",
                stage_label="Đang lưu nội dung Markdown & tọa độ vào cơ sở dữ liệu...",
                processed_pages=total_pages,
                total_pages=total_pages,
            )

            logger.info(
                "Parsed document document_id=%s request_id=%s page_count=%s skipped_count=%s uploads=%s",
                payload.document_id,
                request_id,
                len(response_pages),
                len(skipped_pages),
                len(upload_tasks),
            )
            return ParseDocumentResponse(
                document_id=payload.document_id,
                page_count=len(response_pages),
                skipped_pages=skipped_pages,
                pages=response_pages,
            )
        except (ValueError, PdfReadError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except Exception as exc:
            logger.exception("Failed to parse PDF document_id=%s request_id=%s", payload.document_id, request_id)
            raise HTTPException(status_code=500, detail=f"PDF processing failed: {exc}") from exc
