"""Docling PDF parser with adaptive OCR (born-digital vs. scan with tessdata_best),
coordinate reading-order sorting, same-line fragment joining, semantic block chunking,
cropped figure/table/formula WebP assets, live per-page progress, and smart page skipping."""

from __future__ import annotations

import gc
import hashlib
import logging
import os
import re
import threading
import unicodedata
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal, TypedDict

from docling.datamodel.base_models import InputFormat
from docling.datamodel.pipeline_options import PdfPipelineOptions, TesseractCliOcrOptions
from docling.datamodel.progress import PageCompletedProgress
from docling.document_converter import DocumentConverter, PdfFormatOption
from docling_core.types.doc.document import (
    FormulaItem,
    ListItem,
    PictureItem,
    SectionHeaderItem,
    TableItem,
)
from PIL import Image
from pypdf import PdfReader

from app.math_vision_refiner import detect_broken_math_text, refine_math_pages_in_parallel
from app.page_renderer import RenderedPageInfo

logger = logging.getLogger("docling-service.parser")

ElementType = Literal["paragraph", "heading", "list", "table", "figure", "formula", "ocr_text"]
SkipReason = Literal["BLANK_PAGE", "TABLE_OF_CONTENTS", "THANK_YOU_OR_QA"]

ASSET_WEBP_QUALITY = 88
CROP_PADDING_PX = 10
MIN_CROP_WIDTH_PX = 24
MIN_CROP_HEIGHT_PX = 16
DIGITAL_TEXT_MIN_ALNUM = 30
SAME_LINE_Y_TOLERANCE = 0.014
SOFT_CHUNK_CHAR_LIMIT = 850
QUESTION_CHUNK_CHAR_LIMIT = 1400
MAX_DOCLING_BATCH_PAGES = max(1, int(os.environ.get("DOCLING_BATCH_PAGES", "40")))


class NormalizedBBoxDict(TypedDict):
    x: float
    y: float
    width: float
    height: float


class ChunkDict(TypedDict):
    chunk_index: int
    element_type: ElementType
    content: str
    bbox: NormalizedBBoxDict | None
    content_hash: str
    local_asset_path: str | None
    asset_filename: str | None
    metadata: dict[str, Any] | None


class ParsedPageDict(TypedDict):
    page_number: int
    width: int
    height: int
    local_webp_path: str
    text_char_count: int
    is_skipped: bool
    skip_reason: SkipReason | None
    chunks: list[ChunkDict]


_CONVERTER_LOCK = threading.Lock()
_DIGITAL_CONVERTER: DocumentConverter | None = None
_OCR_CONVERTER: DocumentConverter | None = None


def _get_digital_converter() -> DocumentConverter:
    """Fast converter for born-digital PDF pages that already have a clean text layer."""
    global _DIGITAL_CONVERTER
    with _CONVERTER_LOCK:
        if _DIGITAL_CONVERTER is None:
            pipeline_options = PdfPipelineOptions()
            pipeline_options.do_ocr = False
            pipeline_options.do_table_structure = True
            pipeline_options.do_formula_enrichment = False
            _DIGITAL_CONVERTER = DocumentConverter(
                format_options={
                    InputFormat.PDF: PdfFormatOption(pipeline_options=pipeline_options),
                }
            )
        return _DIGITAL_CONVERTER


def _get_ocr_converter() -> DocumentConverter:
    """High-accuracy Vietnamese/English OCR converter using tessdata_best for scanned pages."""
    global _OCR_CONVERTER
    with _CONVERTER_LOCK:
        if _OCR_CONVERTER is None:
            pipeline_options = PdfPipelineOptions()
            pipeline_options.do_ocr = True
            pipeline_options.ocr_options = TesseractCliOcrOptions(
                lang=["vie", "eng"],
                force_full_page_ocr=True,
                scale=3.0,
            )
            pipeline_options.do_table_structure = True
            pipeline_options.do_formula_enrichment = False
            _OCR_CONVERTER = DocumentConverter(
                format_options={
                    InputFormat.PDF: PdfFormatOption(pipeline_options=pipeline_options),
                }
            )
        return _OCR_CONVERTER


def _detect_page_ocr_intervals(pdf_path: Path, total_pages: int) -> list[tuple[int, int, bool]]:
    """Inspect each page's embedded text layer via pypdf and group contiguous pages into
    (start_page, end_page, needs_ocr) intervals."""
    flags: list[bool] = []
    try:
        reader = PdfReader(str(pdf_path))
        for page_idx in range(total_pages):
            if page_idx >= len(reader.pages):
                flags.append(True)
                continue
            raw_text = (reader.pages[page_idx].extract_text() or "").strip()
            alnum_count = sum(1 for ch in raw_text if ch.isalnum())
            bad_chars = raw_text.count("\ufffd") + raw_text.lower().count("(cid:")
            has_clean_text = alnum_count >= DIGITAL_TEXT_MIN_ALNUM and bad_chars <= max(2, alnum_count // 15)
            flags.append(not has_clean_text)
    except Exception as exc:
        logger.warning("Failed to inspect PDF text layer, falling back to OCR: %s", exc)
        flags = [True] * total_pages

    if not flags:
        return []

    intervals: list[tuple[int, int, bool]] = []
    start = 1
    current_ocr = flags[0]
    for page_no in range(2, len(flags) + 1):
        if flags[page_no - 1] != current_ocr:
            intervals.append((start, page_no - 1, current_ocr))
            start = page_no
            current_ocr = flags[page_no - 1]
    intervals.append((start, len(flags), current_ocr))
    return intervals


def _split_intervals_into_batches(
    intervals: list[tuple[int, int, bool]],
    max_batch_pages: int = MAX_DOCLING_BATCH_PAGES,
) -> list[tuple[int, int, bool]]:
    """Split long contiguous intervals into bounded sub-batches to keep peak RAM flat up to 250 pages."""
    batch_limit = max(1, max_batch_pages)
    batched: list[tuple[int, int, bool]] = []
    for start_page, end_page, needs_ocr in intervals:
        cursor = start_page
        while cursor <= end_page:
            sub_end = min(end_page, cursor + batch_limit - 1)
            batched.append((cursor, sub_end, needs_ocr))
            cursor = sub_end + 1
    return batched


def _clamp01(value: float) -> float:
    return max(0.0, min(1.0, value))


def _normalize_bbox(prov: Any, page_width: float, page_height: float) -> NormalizedBBoxDict | None:
    bbox = getattr(prov, "bbox", None)
    if bbox is None or page_width <= 0 or page_height <= 0:
        return None

    left = float(getattr(bbox, "l", 0.0))
    right = float(getattr(bbox, "r", 0.0))
    top = float(getattr(bbox, "t", 0.0))
    bottom = float(getattr(bbox, "b", 0.0))

    coord_origin = str(getattr(bbox, "coord_origin", "BOTTOMLEFT")).upper()
    if "BOTTOMLEFT" in coord_origin:
        y_top = page_height - max(top, bottom)
        y_bottom = page_height - min(top, bottom)
    else:
        y_top = min(top, bottom)
        y_bottom = max(top, bottom)

    x_min = _clamp01(min(left, right) / page_width)
    y_min = _clamp01(y_top / page_height)
    x_max = _clamp01(max(left, right) / page_width)
    y_max = _clamp01(y_bottom / page_height)
    width = max(0.0, x_max - x_min)
    height = max(0.0, y_max - y_min)
    return {
        "x": round(x_min, 5),
        "y": round(y_min, 5),
        "width": round(width, 5),
        "height": round(height, 5),
    }


def union_bbox(
    a: NormalizedBBoxDict | None,
    b: NormalizedBBoxDict | None,
) -> NormalizedBBoxDict | None:
    if a is None:
        return b
    if b is None:
        return a
    x1 = min(a["x"], b["x"])
    y1 = min(a["y"], b["y"])
    x2 = max(a["x"] + a["width"], b["x"] + b["width"])
    y2 = max(a["y"] + a["height"], b["y"] + b["height"])
    return {
        "x": round(_clamp01(x1), 5),
        "y": round(_clamp01(y1), 5),
        "width": round(_clamp01(x2 - x1), 5),
        "height": round(_clamp01(y2 - y1), 5),
    }


def _format_bbox_title(bbox: NormalizedBBoxDict | None) -> str:
    if bbox is None:
        return ""
    return f' "bbox:{bbox["x"]:.4f},{bbox["y"]:.4f},{bbox["width"]:.4f},{bbox["height"]:.4f}"'


def _extract_label(item: Any) -> str:
    raw = getattr(item, "label", "paragraph")
    value = getattr(raw, "value", raw)
    return str(value).strip().lower()


def _safe_caption_text(item: Any, doc: Any) -> str:
    caption_fn = getattr(item, "caption_text", None)
    if callable(caption_fn):
        try:
            text = caption_fn(doc)
            if isinstance(text, str):
                return text.strip()
        except Exception:
            pass
    return (getattr(item, "text", None) or "").strip()


def _safe_table_markdown(item: Any, doc: Any) -> str:
    export_fn = getattr(item, "export_to_markdown", None)
    if callable(export_fn):
        try:
            md = export_fn(doc=doc)
            if isinstance(md, str) and md.strip():
                return md.strip()
        except Exception:
            try:
                md = export_fn()
                if isinstance(md, str) and md.strip():
                    return md.strip()
            except Exception:
                pass
    return (getattr(item, "text", None) or "").strip()


def _crop_bbox_to_webp(
    page_webp_path: Path,
    bbox: NormalizedBBoxDict | None,
    dest_path: Path,
) -> tuple[int, int] | None:
    """Crop an element region from the rendered page WebP image using normalized bbox."""
    if bbox is None or bbox["width"] < 0.015 or bbox["height"] < 0.012:
        return None
    if not page_webp_path.exists():
        return None

    try:
        with Image.open(page_webp_path) as page_img:
            img_w, img_h = page_img.size
            x1 = max(0, int(round(bbox["x"] * img_w)) - CROP_PADDING_PX)
            y1 = max(0, int(round(bbox["y"] * img_h)) - CROP_PADDING_PX)
            x2 = min(img_w, int(round((bbox["x"] + bbox["width"]) * img_w)) + CROP_PADDING_PX)
            y2 = min(img_h, int(round((bbox["y"] + bbox["height"]) * img_h)) + CROP_PADDING_PX)

            crop_w = x2 - x1
            crop_h = y2 - y1
            if crop_w < MIN_CROP_WIDTH_PX or crop_h < MIN_CROP_HEIGHT_PX:
                return None

            dest_path.parent.mkdir(parents=True, exist_ok=True)
            cropped = page_img.crop((x1, y1, x2, y2))
            cropped.save(dest_path, format="WEBP", quality=ASSET_WEBP_QUALITY, method=4)
            cropped.close()
            return (crop_w, crop_h)
    except Exception as exc:
        logger.debug("Failed to crop asset %s: %s", dest_path.name, exc)
        return None


def _strip_accents(text: str) -> str:
    normalized = unicodedata.normalize("NFD", text.lower())
    without_marks = "".join(ch for ch in normalized if unicodedata.category(ch) != "Mn")
    return without_marks.replace("đ", "d")


_MD_IMAGE_RE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
_DUP_BULLET_RE = re.compile(r"^-\s*[—–\-•«»]+\s*")
_CIRCLED_C_RE = re.compile(r"^((?:-\s*)?)\(?[©Ⓒⓒ]\)?\s+")
_OCR_AL_CODE_RE = re.compile(r"\[Al-(\d+)\]")
_OCR_SPACED_CODE_RE = re.compile(r"\[A\s+(\d+-\d+)\]")
_OCR_PIPE_ONE_RE = re.compile(r"\|\s*(đáp án|dap án|dap an)", re.IGNORECASE)
_MCQ_OPTION_START_RE = re.compile(
    r"^(?:-\s*)?(?:\([A-Ea-e©]\)|[A-E][.)])\s+"
)
_MCQ_LOWER_A_RE = re.compile(r"^((?:-\s*)?)\(a\)\s+")
_MCQ_B_OR_C_RE = re.compile(r"^(?:-\s*)?\([BC]\)\s+")
_QUESTION_START_RE = re.compile(
    r"^(?:#{1,6}\s*)?(?:câu|cau|bài|bai|question|problem)\s+\d+\s*[.:)]",
    re.IGNORECASE,
)

_PAGE_NUMBER_ONLY_RE = re.compile(
    r"^\s*(?:[-–—|•]*\s*)?(?:(?:trang|page|p\.?|slide)\s*)?\d{1,4}(?:\s*/\s*\d{1,4})?(?:\s*[-–—|•]*)?\s*$",
    re.IGNORECASE,
)
_TOC_HEADING_RE = re.compile(
    r"^\s*(?:#{1,6}\s*)?(?:muc luc|table of contents|contents|outline|agenda|noi dung chinh|noi dung bai hoc|noi dung trinh bay|danh muc hinh ve|danh muc bang bieu)\s*:?\s*$",
    re.IGNORECASE,
)
_TOC_DOTTED_LINE_RE = re.compile(r"(?:\.{2,}|…|\s{3,})\s*\d{1,4}\s*$")
_TOC_NUMBERED_PAGE_RE = re.compile(
    r"^\s*(?:(?:chuong|phan|bai|muc|chapter|section|part|unit)\s+[\divxlcdm]+|\d+(?:\.\d+)*\.?)\s+.{2,100}\s+\d{1,4}\s*$",
    re.IGNORECASE,
)
_TOC_ENTRY_HEADER_RE = re.compile(
    r"^\s*(?:(?:chuong|phan|bai|muc|chapter|section|part|unit)\s+[\divxlcdm]+|\d+(?:\.\d+)*\.?)\s+\S+",
    re.IGNORECASE,
)
_THANK_YOU_RE = re.compile(
    r"\b(?:cam on|xin cam on|tran trong cam on|thank you|thanks for|q\s*&\s*a|questions\??|any questions|hoi dap|hoi va dap|the end|ket thuc bai giang|xin chao va hen gap lai)\b",
    re.IGNORECASE,
)
_STUDY_CONTENT_GUARD_RE = re.compile(
    r"\b(?:cau\s+\d|bai\s+\d|dinh ly|dinh nghia|vi du|chung minh|ham so|phuong trinh|bat phuong trinh|dao ham|tich phan|theorem|definition|example|exercise|problem|solution|dap an)\b",
    re.IGNORECASE,
)


def normalize_ocr_chunk_text(text: str) -> str:
    """Clean up common Tesseract/Docling formatting artifacts without altering technical tokens."""
    cleaned = text.strip()
    if not cleaned:
        return ""
    cleaned = _DUP_BULLET_RE.sub("- ", cleaned)
    cleaned = _CIRCLED_C_RE.sub(r"\1(C) ", cleaned)
    cleaned = _OCR_AL_CODE_RE.sub(r"[A1-\1]", cleaned)
    cleaned = _OCR_SPACED_CODE_RE.sub(r"[A\1]", cleaned)
    cleaned = _OCR_PIPE_ONE_RE.sub(r"1 \1", cleaned)
    return cleaned


def _are_on_same_line(a: NormalizedBBoxDict | None, b: NormalizedBBoxDict | None) -> bool:
    if a is None or b is None:
        return False
    a_cy = a["y"] + a["height"] / 2.0
    b_cy = b["y"] + b["height"] / 2.0
    if abs(a_cy - b_cy) <= SAME_LINE_Y_TOLERANCE:
        return True
    overlap_top = max(a["y"], b["y"])
    overlap_bottom = min(a["y"] + a["height"], b["y"] + b["height"])
    min_h = min(a["height"], b["height"])
    return min_h > 0 and (overlap_bottom - overlap_top) / min_h >= 0.55


def _sort_chunks_reading_order(chunks: list[ChunkDict]) -> list[ChunkDict]:
    """Sort chunks top-to-bottom and left-to-right within each visual horizontal row."""
    if len(chunks) <= 1:
        return list(chunks)

    with_pos = list(enumerate(chunks))
    with_pos.sort(
        key=lambda pair: (
            pair[1]["bbox"]["y"] if pair[1]["bbox"] is not None else 1.0,
            pair[1]["bbox"]["x"] if pair[1]["bbox"] is not None else 0.0,
            pair[0],
        )
    )

    rows: list[list[ChunkDict]] = []
    row_ref_bboxes: list[NormalizedBBoxDict | None] = []
    for _, item in with_pos:
        bbox = item["bbox"]
        placed = False
        if bbox is not None and rows:
            if _are_on_same_line(row_ref_bboxes[-1], bbox):
                rows[-1].append(item)
                row_ref_bboxes[-1] = union_bbox(row_ref_bboxes[-1], bbox)
                placed = True
        if not placed:
            rows.append([item])
            row_ref_bboxes.append(bbox)

    ordered: list[ChunkDict] = []
    for row in rows:
        row.sort(key=lambda item: item["bbox"]["x"] if item["bbox"] is not None else 0.0)
        ordered.extend(row)
    return ordered


def _is_rich_asset_chunk(chunk: ChunkDict) -> bool:
    return chunk["element_type"] in {"table", "figure", "formula"} or bool(chunk.get("local_asset_path"))


def _merge_same_line_fragments(chunks: list[ChunkDict]) -> list[ChunkDict]:
    """Join horizontally adjacent text fragments that belong to the same physical line
    (e.g. `NUMBER:` + `[0-9]+ {<action>};` or `DIGIT:` + `[0-9];`), while keeping distinct
    multiple-choice options `(A) ...` / `(B) ...` separate."""
    if len(chunks) <= 1:
        return list(chunks)

    merged: list[ChunkDict] = []
    for item in chunks:
        if not merged:
            merged.append(dict(item))  # type: ignore[arg-type]
            continue

        prev = merged[-1]
        can_join_types = (
            not _is_rich_asset_chunk(prev)
            and not _is_rich_asset_chunk(item)
            and prev["element_type"] != "heading"
            and item["element_type"] != "heading"
        )
        starts_new_option = bool(_MCQ_OPTION_START_RE.match(item["content"]))
        prev_is_option = bool(_MCQ_OPTION_START_RE.match(prev["content"]))
        same_line = _are_on_same_line(prev["bbox"], item["bbox"])

        if can_join_types and same_line and not starts_new_option and not prev_is_option:
            prev["content"] = f"{prev['content']} {item['content']}".strip()
            prev["bbox"] = union_bbox(prev["bbox"], item["bbox"])
        else:
            merged.append(dict(item))  # type: ignore[arg-type]
    return merged


def _normalize_mcq_option_labels(chunks: list[ChunkDict]) -> list[ChunkDict]:
    """Fix `(a)` -> `(A)` when immediately followed by `(B)` / `(C)` options."""
    result = [dict(c) for c in chunks]  # type: ignore[misc]
    for i, item in enumerate(result):
        if _MCQ_LOWER_A_RE.match(item["content"]):
            lookahead = result[i + 1 : i + 3]
            if any(_MCQ_B_OR_C_RE.match(nxt["content"]) for nxt in lookahead):
                item["content"] = _MCQ_LOWER_A_RE.sub(r"\1(A) ", item["content"], count=1)
    return result  # type: ignore[return-value]


def organize_and_merge_page_chunks(raw_chunks: list[ChunkDict]) -> list[ChunkDict]:
    """Sort page chunks in visual reading order, normalize OCR noise, join split lines,
    and merge related consecutive text blocks into coherent semantic chunks with union bbox."""
    if not raw_chunks:
        return []

    cleaned: list[ChunkDict] = []
    for item in raw_chunks:
        copy_item: ChunkDict = dict(item)  # type: ignore[assignment]
        if not _is_rich_asset_chunk(copy_item):
            copy_item["content"] = normalize_ocr_chunk_text(copy_item["content"])
        if copy_item["content"]:
            cleaned.append(copy_item)

    ordered = _sort_chunks_reading_order(cleaned)
    line_joined = _merge_same_line_fragments(ordered)
    normalized = _normalize_mcq_option_labels(line_joined)

    # Group consecutive text/list items into coherent semantic blocks (e.g. full question + code + A/B/C/D)
    semantic: list[ChunkDict] = []
    in_question_block = False

    for item in normalized:
        if _is_rich_asset_chunk(item):
            semantic.append(item)
            in_question_block = False
            continue

        is_question_start = bool(_QUESTION_START_RE.match(item["content"]))
        is_heading = item["element_type"] == "heading"

        if not semantic or _is_rich_asset_chunk(semantic[-1]):
            semantic.append(item)
            in_question_block = is_question_start
            continue

        prev = semantic[-1]
        if is_question_start:
            semantic.append(item)
            in_question_block = True
            continue

        if is_heading:
            semantic.append(item)
            in_question_block = False
            continue

        combined_len = len(prev["content"]) + 1 + len(item["content"])
        if in_question_block:
            if combined_len <= QUESTION_CHUNK_CHAR_LIMIT:
                prev["content"] = f"{prev['content']}\n{item['content']}"
                prev["bbox"] = union_bbox(prev["bbox"], item["bbox"])
                if prev["element_type"] == "list":
                    prev["element_type"] = "paragraph"
            else:
                semantic.append(item)
                in_question_block = False
            continue

        # Regular lecture / report text: merge short consecutive blocks under same heading/section
        prev_is_heading = prev["element_type"] == "heading"
        if not prev_is_heading and combined_len <= SOFT_CHUNK_CHAR_LIMIT:
            prev["content"] = f"{prev['content']}\n{item['content']}"
            prev["bbox"] = union_bbox(prev["bbox"], item["bbox"])
            if prev["element_type"] != item["element_type"]:
                prev["element_type"] = "paragraph"
        else:
            semantic.append(item)

    final_chunks: list[ChunkDict] = []
    for idx, chunk in enumerate(semantic):
        content = chunk["content"].strip()
        if not content:
            continue
        chunk["chunk_index"] = idx
        chunk["content"] = content
        chunk["content_hash"] = hashlib.sha256(content.encode("utf-8")).hexdigest()
        final_chunks.append(chunk)
    return final_chunks


def _extract_plain_lines(chunks: list[ChunkDict]) -> list[str]:
    lines: list[str] = []
    for chunk in chunks:
        cleaned = _MD_IMAGE_RE.sub("", chunk["content"])
        for raw_line in cleaned.splitlines():
            stripped = raw_line.strip()
            if not stripped:
                continue
            if set(stripped) <= {"|", "-", ":", " "}:
                continue
            if _PAGE_NUMBER_ONLY_RE.match(stripped):
                continue
            lines.append(stripped)
    return lines


def classify_page_skip(
    page_chunks: list[ChunkDict],
    raw_labels: list[str] | None = None,
) -> tuple[bool, SkipReason | None]:
    """Classify whether a page should be skipped.

    Only skips 3 clear non-study categories:
      1) TABLE_OF_CONTENTS (Mục lục)
      2) THANK_YOU_OR_QA (Trang cảm ơn / Q&A thuần túy)
      3) BLANK_PAGE (Trang trống hoặc chỉ có số trang)

    Preserves short continuation/overflow pages, cover pages, reference pages,
    and any page with tables, charts, diagrams, or formulas.
    """
    labels_lower = {lbl.lower() for lbl in (raw_labels or [])}
    lines = _extract_plain_lines(page_chunks)
    normalized_lines = [_strip_accents(line) for line in lines]
    joined_norm = " ".join(normalized_lines).strip()

    has_table = any(c["element_type"] == "table" for c in page_chunks)
    has_formula = any(c["element_type"] == "formula" for c in page_chunks)
    has_figure = any(c["element_type"] == "figure" for c in page_chunks)
    has_rich_study_element = has_table or has_formula or has_figure

    # 1. TABLE_OF_CONTENTS detection
    has_toc_heading = any(_TOC_HEADING_RE.match(line) for line in normalized_lines[:4])
    dotted_toc_count = sum(1 for line in normalized_lines if _TOC_DOTTED_LINE_RE.search(line))
    numbered_page_count = sum(1 for line in normalized_lines if _TOC_NUMBERED_PAGE_RE.match(line))
    entry_like_count = sum(1 for line in normalized_lines if _TOC_ENTRY_HEADER_RE.match(line))
    toc_line_count = max(dotted_toc_count, numbered_page_count)

    if "document_index" in labels_lower and not _STUDY_CONTENT_GUARD_RE.search(joined_norm):
        return (True, "TABLE_OF_CONTENTS")

    if has_toc_heading and (toc_line_count >= 2 or entry_like_count >= 3):
        return (True, "TABLE_OF_CONTENTS")

    if (
        len(normalized_lines) >= 4
        and toc_line_count >= 4
        and (toc_line_count / len(normalized_lines)) >= 0.5
        and not _STUDY_CONTENT_GUARD_RE.search(joined_norm)
    ):
        return (True, "TABLE_OF_CONTENTS")

    # 2. THANK_YOU_OR_QA detection
    alnum_text = re.sub(r"[^a-z0-9]", "", joined_norm)
    if (
        not has_table
        and not has_formula
        and len(joined_norm) <= 180
        and _THANK_YOU_RE.search(joined_norm)
        and not _STUDY_CONTENT_GUARD_RE.search(joined_norm)
    ):
        return (True, "THANK_YOU_OR_QA")

    # 3. BLANK_PAGE detection
    if not has_rich_study_element and len(alnum_text) < 5:
        return (True, "BLANK_PAGE")

    return (False, None)


def parse_pdf_document(
    pdf_path: Path,
    rendered_pages: list[RenderedPageInfo],
    assets_dir: Path,
    on_page_parsed: Callable[[int, int], None] | None = None,
    on_math_page_refined: Callable[[int, int], None] | None = None,
) -> list[ParsedPageDict]:
    """Parse PDF adaptively (born-digital fast path vs. tessdata_best OCR for scanned pages),
    fix reading order, merge semantic chunks, and crop rich assets."""
    total_pages = len(rendered_pages)
    rendered_by_page = {p["page_number"]: p for p in rendered_pages}
    intervals = _split_intervals_into_batches(_detect_page_ocr_intervals(pdf_path, total_pages))

    chunks_by_page: dict[int, list[ChunkDict]] = {p["page_number"]: [] for p in rendered_pages}
    raw_labels_by_page: dict[int, list[str]] = {p["page_number"]: [] for p in rendered_pages}
    asset_counters: dict[tuple[int, str], int] = {}

    def _next_asset_name(page_no: int, kind: str) -> str:
        key = (page_no, kind)
        asset_counters[key] = asset_counters.get(key, 0) + 1
        return f"p{page_no:04d}_{kind}{asset_counters[key]:02d}.webp"

    completed_before_interval = 0
    for start_page, end_page, needs_ocr in intervals:
        converter = _get_ocr_converter() if needs_ocr else _get_digital_converter()
        interval_len = end_page - start_page + 1
        logger.info(
            "Converting pages %s..%s (mode=%s)",
            start_page,
            end_page,
            "ocr-tessdata-best" if needs_ocr else "born-digital-fast",
        )

        def _handle_progress(event: Any, base_done: int = completed_before_interval) -> None:
            if on_page_parsed is None:
                return
            if isinstance(event, PageCompletedProgress):
                done = min(total_pages, base_done + event.completed_pages)
                on_page_parsed(done, total_pages)

        conv_result = converter.convert(
            str(pdf_path),
            page_range=(start_page, end_page),
            progress_callback=_handle_progress,
        )
        doc = conv_result.document
        completed_before_interval += interval_len

        page_dimensions: dict[int, tuple[float, float]] = {}
        for page_no, page_obj in getattr(doc, "pages", {}).items():
            size = getattr(page_obj, "size", None)
            if size is not None:
                page_dimensions[int(page_no)] = (float(size.width), float(size.height))

        for item, level in doc.iterate_items():
            provs = getattr(item, "prov", None) or []
            if not provs:
                continue

            prov = provs[0]
            page_no = int(getattr(prov, "page_no", start_page))
            if page_no < start_page or page_no > end_page or page_no not in chunks_by_page:
                continue

            label_str = _extract_label(item)
            raw_labels_by_page[page_no].append(label_str)

            if label_str in {"page_header", "page_footer"}:
                continue

            page_w, page_h = page_dimensions.get(page_no, (1.0, 1.0))
            norm_bbox = _normalize_bbox(prov, page_w, page_h)
            page_webp_path = Path(rendered_by_page[page_no]["local_webp_path"])
            bbox_title = _format_bbox_title(norm_bbox)

            element_type: ElementType = "paragraph"
            content = ""
            local_asset_path: str | None = None
            asset_filename: str | None = None
            metadata: dict[str, Any] = {
                "format": "markdown",
                "extractionMode": "ocr" if needs_ocr else "digital",
            }

            if isinstance(item, TableItem) or "table" in label_str:
                element_type = "table"
                table_md = _safe_table_markdown(item, doc)
                candidate_name = _next_asset_name(page_no, "table")
                candidate_path = assets_dir / candidate_name
                cropped_size = _crop_bbox_to_webp(page_webp_path, norm_bbox, candidate_path)
                if cropped_size is not None:
                    local_asset_path = str(candidate_path)
                    asset_filename = candidate_name
                    metadata.update(
                        {
                            "assetKind": "table",
                            "imageWidth": cropped_size[0],
                            "imageHeight": cropped_size[1],
                        }
                    )
                    img_md = f'![Bảng biểu - Trang {page_no}](asset://{candidate_name}{bbox_title})'
                    content = f"{table_md}\n\n{img_md}".strip() if table_md else img_md
                else:
                    content = table_md

            elif isinstance(item, PictureItem) or label_str in {"picture", "chart"}:
                element_type = "figure"
                caption = _safe_caption_text(item, doc)
                candidate_name = _next_asset_name(page_no, "fig")
                candidate_path = assets_dir / candidate_name
                cropped_size = _crop_bbox_to_webp(page_webp_path, norm_bbox, candidate_path)
                if cropped_size is not None:
                    local_asset_path = str(candidate_path)
                    asset_filename = candidate_name
                    metadata.update(
                        {
                            "assetKind": "figure",
                            "imageWidth": cropped_size[0],
                            "imageHeight": cropped_size[1],
                        }
                    )
                    if caption:
                        metadata["caption"] = caption
                    alt_text = (
                        caption.replace("]", "").replace("[", "")[:120]
                        if caption
                        else f"Hình minh họa - Trang {page_no}"
                    )
                    img_md = f'![{alt_text}](asset://{candidate_name}{bbox_title})'
                    content = f"{caption}\n\n{img_md}" if caption else img_md
                elif caption:
                    content = caption

            elif isinstance(item, FormulaItem) or label_str == "formula":
                element_type = "formula"
                raw_text = (getattr(item, "text", None) or "").strip()
                candidate_name = _next_asset_name(page_no, "formula")
                candidate_path = assets_dir / candidate_name
                cropped_size = _crop_bbox_to_webp(page_webp_path, norm_bbox, candidate_path)
                if cropped_size is not None:
                    local_asset_path = str(candidate_path)
                    asset_filename = candidate_name
                    metadata.update(
                        {
                            "assetKind": "formula",
                            "imageWidth": cropped_size[0],
                            "imageHeight": cropped_size[1],
                        }
                    )
                    img_md = f'![Công thức toán - Trang {page_no}](asset://{candidate_name}{bbox_title})'
                    if raw_text:
                        content = f"$$\n{raw_text}\n$$\n\n{img_md}"
                    else:
                        content = img_md
                elif raw_text:
                    content = f"$$\n{raw_text}\n$$"

            elif isinstance(item, SectionHeaderItem) or label_str in {"section_header", "title"}:
                raw_text = (getattr(item, "text", None) or "").strip()
                if raw_text:
                    element_type = "heading"
                    heading_level = (
                        1 if label_str == "title" else min(3, max(1, int(getattr(item, "level", level) or 1)))
                    )
                    content = f"{'#' * heading_level} {raw_text}"

            elif isinstance(item, ListItem) or "list" in label_str:
                raw_text = (getattr(item, "text", None) or "").strip()
                marker = (getattr(item, "marker", None) or "").strip()
                if raw_text:
                    element_type = "list"
                    if marker and re.match(r"^(?:\(?[A-Ea-e][.)]|\d+[.)])$", marker) and not raw_text.startswith(marker):
                        content = f"{marker} {raw_text}"
                    elif re.match(r"^(?:[-*•]|\d+[.)]|[A-Ea-e][.)]|\([A-Ea-e]\))\s+", raw_text):
                        content = raw_text
                    else:
                        content = f"- {raw_text}"

            elif label_str == "code":
                raw_text = (getattr(item, "text", None) or "").strip()
                if raw_text:
                    element_type = "paragraph"
                    metadata["isCode"] = True
                    content = f"```\n{raw_text}\n```"

            else:
                raw_text = (getattr(item, "text", None) or "").strip()
                if raw_text:
                    element_type = "paragraph"
                    content = raw_text

            content = content.strip()
            if not content:
                continue

            page_chunks = chunks_by_page[page_no]
            page_chunks.append(
                {
                    "chunk_index": len(page_chunks),
                    "element_type": element_type,
                    "content": content,
                    "bbox": norm_bbox,
                    "content_hash": hashlib.sha256(content.encode("utf-8")).hexdigest(),
                    "local_asset_path": local_asset_path,
                    "asset_filename": asset_filename,
                    "metadata": metadata,
                }
            )

        # Explicitly release Docling document structures between sub-batches to keep peak RAM bounded
        del doc
        del conv_result
        gc.collect()

    results: list[ParsedPageDict] = []
    for rendered in rendered_pages:
        page_no = rendered["page_number"]
        raw_page_chunks = chunks_by_page.get(page_no, [])
        organized_chunks = organize_and_merge_page_chunks(raw_page_chunks)
        raw_labels = raw_labels_by_page.get(page_no, [])
        char_count = sum(len(_MD_IMAGE_RE.sub("", c["content"]).strip()) for c in organized_chunks)
        is_skipped, skip_reason = classify_page_skip(organized_chunks, raw_labels)

        results.append(
            {
                "page_number": page_no,
                "width": rendered["width"],
                "height": rendered["height"],
                "local_webp_path": rendered["local_webp_path"],
                "text_char_count": char_count,
                "is_skipped": is_skipped,
                "skip_reason": skip_reason,
                "chunks": organized_chunks,
            }
        )

    # Selective OpenRouter Vision LaTeX refinement (runs in parallel ONLY on pages with broken MathType/dense math)
    refine_math_pages_in_parallel(
        results,  # type: ignore[arg-type]
        on_page_refined=on_math_page_refined,
    )

    # Fallback safety: if any remaining paragraph/list chunk still has broken math (e.g. no OPENROUTER_API_KEY),
    # crop its bbox image so multimodal LLM in M3 can still inspect the exact original equation.
    for page in results:
        if page["is_skipped"]:
            continue
        page_no = page["page_number"]
        page_webp_path = Path(page["local_webp_path"])
        for chunk in page["chunks"]:
            if (
                chunk["element_type"] in {"paragraph", "list"}
                and not chunk.get("local_asset_path")
                and detect_broken_math_text(chunk["content"])
                and chunk.get("bbox") is not None
            ):
                candidate_name = _next_asset_name(page_no, "math")
                candidate_path = assets_dir / candidate_name
                cropped_size = _crop_bbox_to_webp(page_webp_path, chunk["bbox"], candidate_path)
                if cropped_size is not None:
                    chunk["local_asset_path"] = str(candidate_path)
                    chunk["asset_filename"] = candidate_name
                    meta = dict(chunk.get("metadata") or {"format": "markdown"})
                    meta.update(
                        {
                            "hasBrokenMath": True,
                            "assetKind": "formula",
                            "imageWidth": cropped_size[0],
                            "imageHeight": cropped_size[1],
                        }
                    )
                    chunk["metadata"] = meta

        page["text_char_count"] = sum(
            len(_MD_IMAGE_RE.sub("", c["content"]).strip()) for c in page["chunks"]
        )

    return results
