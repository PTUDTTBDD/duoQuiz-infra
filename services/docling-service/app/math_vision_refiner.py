"""Selective OpenRouter Vision LaTeX refiner for PDF pages with broken MathType/equation text.

Uses free multimodal models on OpenRouter (`meta/muse-ember-1.1:free`, fallback `nvidia/nemotron-3-ultra-550b-a55b:free`)
so M2 PDF processing stays 100% zero-cost. Outputs delimited Markdown blocks instead of JSON
to completely avoid backslash JSON-escape errors (`Invalid \\escape`) on LaTeX commands like
`\\frac`, `\\infty`, `\\mathbb`, `\\lim`, `\\to`, and `\\ne`.
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import logging
import os
import re
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

from PIL import Image

logger = logging.getLogger("docling-service.math-vision")

OPENROUTER_API_URL = "https://openrouter.ai/api/v1/chat/completions"
DEFAULT_VISION_MODEL = "meta/muse-ember-1.1:free"
FALLBACK_VISION_MODEL = "nvidia/nemotron-3-ultra-550b-a55b:free"
MAX_VISION_WORKERS = 3
VISION_TIMEOUT_SECONDS = 90
VISION_MAX_IMAGE_WIDTH = 1200
RETRY_BACKOFF_SECONDS = (2.0, 5.0)
RETRYABLE_HTTP_CODES = {429, 500, 502, 503, 504}

# Patterns characteristic of Word/MathType broken PDF text extraction
_EMPTY_PARENS_MATH_RE = re.compile(
    r"\(\s*\)\s*(?:[a-zA-Z]\s+[a-zA-Z]\s*=|[0-9;\-−∞+, ]{2,}(?:[=+\-−∈∞]|[a-zA-Z]\s+[a-zA-Z])|[0-9;\-−∞+]{2,}|[a-zA-Z0-9]+\s*=\s*)"
)
_DANGLING_EQUALS_RE = re.compile(
    r"(?:\b[a-zA-Z]\s+[a-zA-Z]\s*=(?:\s*[.,;]|$)|\b[a-zA-Z0-9]\s+-\s*=\s*-|\b[0-9]\s+[a-zA-Z]\s*=\s*-\s*[,.;]|=\s*\+\s*\+)"
)
_GARBLED_LIMIT_RE = re.compile(r"\blim\s*;|\bxx\b.*\byy\b|→\s*[-−+]?\s*∞", re.IGNORECASE)
_MATH_KEYWORD_RE = re.compile(
    r"\b(?:hàm số|đạo hàm|tiệm cận|bảng biến thiên|cực trị|tích phân|nguyên hàm|đồng biến|nghịch biến|phương trình|bất phương trình|logarit|ma trận|xác suất|tâm đối xứng|đồ thị)\b",
    re.IGNORECASE,
)
_QUESTION_ANCHOR_RE = re.compile(
    r"^\s*(?:#{1,6}\s*)?(?:câu|cau|bài|bai|question|problem)\s+(\d+)\b",
    re.IGNORECASE,
)
_BLOCK_TAG_RE = re.compile(
    r"<<<BLOCK:(heading|paragraph|table)>>>\s*(.*?)(?=<<<END_BLOCK>>>|<<<BLOCK:(?:heading|paragraph|table)>>>|\Z)",
    re.IGNORECASE | re.DOTALL,
)

_VISION_PROMPT = """Bạn là bộ trích xuất tài liệu toán học và khoa học chính xác tuyệt đối sang Markdown + LaTeX cho hệ thống ôn tập DuoQuiz.
Hãy đọc toàn bộ chữ, công thức và bảng biểu trong ảnh trang tài liệu này và xuất ra danh sách các khối nội dung theo ĐÚNG định dạng phân tách sau (KHÔNG dùng JSON):

<<<BLOCK:heading>>>
# Tiêu đề mục (nếu có)
<<<END_BLOCK>>>

<<<BLOCK:paragraph>>>
Câu 26. Hàm số $y = f(x)$ có đồ thị hàm số như hình bên.
A. Điểm $(-1; 1)$ là tâm đối xứng đồ thị hàm số $y = f(x)$
B. Đồ thị hàm số $y = f(x)$ có tiệm cận đứng $y = -1$, tiệm cận ngang $x = 1$.
C. Hàm số $y = f(x)$ là hàm số $y = \\frac{x - 2}{x - 1}$.
D. Hàm số $y = f(x)$ đồng biến trong khoảng $(-\\infty; -1)$ và $(-1; +\\infty)$.
<<<END_BLOCK>>>

<<<BLOCK:table>>>
| $x$ | $-\\infty$ | $1$ | $+\\infty$ |
| --- | --- | --- | --- |
| $y'$ | - | $0$ | - |
| $y$ | $+\\infty$ $\\searrow$ | $-2$ | $\\searrow$ $-\\infty$ |
<<<END_BLOCK>>>

Quy tắc bắt buộc:
1. Chỉ dùng 3 loại khối: `<<<BLOCK:heading>>>`, `<<<BLOCK:paragraph>>>`, `<<<BLOCK:table>>>` và kết thúc mỗi khối bằng `<<<END_BLOCK>>>`.
2. Mọi công thức toán học inline PHẢI viết bằng LaTeX chuẩn đặt trong `$...$` (ví dụ: `$y = f(x)$`, `$y = ax^3 + bx^2 + cx + d$`, `$y = \\frac{x - 2}{x - 1}$`, `$(-1; 1)$`, `$(-\\infty; -1)$`, `$\\lim_{x \\to -\\infty} y = +\\infty$`). Công thức đứng riêng đặt trong `$$...$$`.
3. Giữ nguyên đầy đủ nhãn câu hỏi và các phương án `A.`, `B.`, `C.`, `D.` (nếu có). Gom trọn 1 câu hỏi kèm toàn bộ phương án A, B, C, D của nó vào cùng 1 khối `<<<BLOCK:paragraph>>>`.
4. Bảng biến thiên hoặc bảng số liệu xuất trong khối `<<<BLOCK:table>>>` ở dạng bảng Markdown rõ ràng.
5. KHÔNG bỏ sót bất kỳ câu hỏi, dấu âm, phân số, số mũ hay ký hiệu nào trên trang. KHÔNG tự giải bài nếu ảnh gốc không có lời giải.
6. KHÔNG mô tả dài dòng cho hình vẽ/đồ thị (đồ thị đã được hệ thống cắt ảnh riêng). KHÔNG thêm lời chào hay giải thích ngoài các khối `<<<BLOCK:...>>>`."""


def detect_broken_math_text(text: str) -> bool:
    """Return True if text contains clear signatures of broken Word/MathType text extraction."""
    if not text:
        return False
    if _EMPTY_PARENS_MATH_RE.search(text):
        return True
    if _DANGLING_EQUALS_RE.search(text):
        return True
    if _GARBLED_LIMIT_RE.search(text):
        return True
    return False


def page_needs_math_vision_refinement(page_chunks: list[dict[str, Any]]) -> bool:
    """Determine whether a parsed page needs OpenRouter Vision LaTeX refinement.

    Strictly avoids triggering on normal non-math documents (e.g. software engineering slides,
    reports, or CS exams without garbled MathType formulas).
    """
    if not page_chunks:
        return False

    formula_count = 0
    broken_math_hits = 0
    joined_text_parts: list[str] = []

    for chunk in page_chunks:
        etype = chunk.get("element_type", "")
        content = str(chunk.get("content", "") or "")
        if etype == "formula":
            formula_count += 1
        if etype in {"paragraph", "list", "heading", "table"}:
            joined_text_parts.append(content)
            if detect_broken_math_text(content):
                broken_math_hits += 1

    if broken_math_hits >= 1:
        return True

    if formula_count >= 2:
        return True

    if formula_count >= 1:
        joined = " ".join(joined_text_parts)
        if _MATH_KEYWORD_RE.search(joined):
            return True

    return False


def is_math_vision_enabled() -> bool:
    flag = os.environ.get("DOCLING_MATH_VISION_ENABLED", "true").strip().lower()
    if flag in {"0", "false", "no", "off"}:
        return False
    api_key = os.environ.get("OPENROUTER_API_KEY", "").strip()
    return bool(api_key)


def _get_vision_models() -> list[str]:
    primary = os.environ.get("DOCLING_MATH_VISION_MODEL", "").strip() or DEFAULT_VISION_MODEL
    fallback = os.environ.get("DOCLING_MATH_VISION_FALLBACK_MODEL", "").strip() or FALLBACK_VISION_MODEL
    models = [primary]
    if fallback and fallback not in models:
        models.append(fallback)
    return models


def _encode_page_as_jpeg_data_url(image_path: Path) -> str:
    """Convert page preview WebP to an optimized RGB JPEG in memory for universal OpenRouter support."""
    with Image.open(image_path) as img:
        rgb = img.convert("RGB")
        if rgb.width > VISION_MAX_IMAGE_WIDTH:
            ratio = VISION_MAX_IMAGE_WIDTH / float(rgb.width)
            resized = rgb.resize((VISION_MAX_IMAGE_WIDTH, max(1, int(rgb.height * ratio))))
            rgb.close()
            rgb = resized
        buf = io.BytesIO()
        rgb.save(buf, format="JPEG", quality=84, optimize=True)
        b64 = base64.b64encode(buf.getvalue()).decode("ascii")
        rgb.close()
    return f"data:image/jpeg;base64,{b64}"


def parse_delimited_vision_blocks(raw_text: str) -> list[dict[str, str]]:
    """Parse `<<<BLOCK:type>>>...<<<END_BLOCK>>>` output into structured blocks.

    Never relies on JSON decoding for LaTeX strings, so backslashes like `\\frac`, `\\infty`,
    `\\mathbb`, `\\to`, and `\\ne` are preserved verbatim. Includes a plain-Markdown fallback
    if a fallback model omits the delimiter tags.
    """
    cleaned = raw_text.strip()
    if not cleaned:
        return []

    # Strip accidental outer markdown fence if the whole response was wrapped
    if cleaned.startswith("```") and cleaned.endswith("```"):
        cleaned = re.sub(r"^```[a-zA-Z0-9_-]*\s*\n|\n```$", "", cleaned).strip()

    blocks: list[dict[str, str]] = []
    for match in _BLOCK_TAG_RE.finditer(cleaned):
        btype = match.group(1).strip().lower()
        body = match.group(2).replace("<<<END_BLOCK>>>", "").strip()
        if not body:
            continue
        etype = btype if btype in {"heading", "paragraph", "table"} else "paragraph"
        blocks.append({"element_type": etype, "content": body})

    if blocks:
        return blocks

    # Fallback: parse plain Markdown separated by blank lines if tags were omitted
    raw_sections = re.split(r"\n{2,}", cleaned)
    for sec in raw_sections:
        sec_clean = sec.strip()
        if not sec_clean:
            continue
        lines = sec_clean.splitlines()
        if len(lines) == 1 and lines[0].lstrip().startswith("#"):
            etype = "heading"
        elif len(lines) >= 2 and all("|" in line for line in lines[:2]):
            etype = "table"
        else:
            etype = "paragraph"
        blocks.append({"element_type": etype, "content": sec_clean})

    return blocks


def _extract_message_text(response_json: dict[str, Any]) -> str:
    choices = response_json.get("choices") or []
    if not choices:
        raise ValueError("OpenRouter Vision returned no choices")
    message = choices[0].get("message") or {}
    content = message.get("content")
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text":
                parts.append(str(item.get("text", "")))
        return "".join(parts).strip()
    return ""


def _call_openrouter_vision_blocks(
    image_data_url: str,
    api_key: str,
    model: str,
) -> list[dict[str, str]]:
    body: dict[str, Any] = {
        "model": model,
        "temperature": 0.1,
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": _VISION_PROMPT},
                    {"type": "image_url", "image_url": {"url": image_data_url}},
                ],
            }
        ],
    }
    if "muse-ember" in model.lower():
        body["reasoning"] = {"effort": "low"}

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "HTTP-Referer": os.environ.get("OPENROUTER_SITE_URL", "https://duoquiz.app"),
        "X-Title": os.environ.get("OPENROUTER_APP_NAME", "DuoQuiz PDF Pipeline"),
    }

    last_exc: Exception | None = None
    attempts = 1 + len(RETRY_BACKOFF_SECONDS)

    for attempt in range(attempts):
        req = urllib.request.Request(
            OPENROUTER_API_URL,
            data=json.dumps(body).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=VISION_TIMEOUT_SECONDS) as resp:
                raw_resp = json.loads(resp.read().decode("utf-8"))
            if "error" in raw_resp:
                err_msg = str(raw_resp["error"])
                raise ValueError(f"OpenRouter API error: {err_msg}")
            text_out = _extract_message_text(raw_resp)
            blocks = parse_delimited_vision_blocks(text_out)
            if not blocks:
                raise ValueError("OpenRouter Vision returned empty blocks")
            return blocks
        except urllib.error.HTTPError as exc:
            last_exc = exc
            if exc.code == 400 and "reasoning" in body:
                logger.info(
                    "OpenRouter HTTP 400 with reasoning param for model=%s; retrying without reasoning",
                    model,
                )
                body.pop("reasoning", None)
                continue
            if exc.code in RETRYABLE_HTTP_CODES and attempt < len(RETRY_BACKOFF_SECONDS):
                delay = RETRY_BACKOFF_SECONDS[attempt]
                logger.info(
                    "OpenRouter HTTP %s for model=%s; retrying in %.1fs (attempt %s/%s)",
                    exc.code,
                    model,
                    delay,
                    attempt + 1,
                    attempts,
                )
                time.sleep(delay)
                continue
            raise
        except (urllib.error.URLError, TimeoutError) as exc:
            last_exc = exc
            if attempt < len(RETRY_BACKOFF_SECONDS):
                time.sleep(RETRY_BACKOFF_SECONDS[attempt])
                continue
            raise

    assert last_exc is not None
    raise last_exc


def _union_bbox(
    a: dict[str, float] | None,
    b: dict[str, float] | None,
) -> dict[str, float] | None:
    if a is None:
        return b
    if b is None:
        return a
    x1 = min(a["x"], b["x"])
    y1 = min(a["y"], b["y"])
    x2 = max(a["x"] + a["width"], b["x"] + b["width"])
    y2 = max(a["y"] + a["height"], b["y"] + b["height"])
    return {
        "x": round(max(0.0, min(1.0, x1)), 5),
        "y": round(max(0.0, min(1.0, y1)), 5),
        "width": round(max(0.0, min(1.0, x2 - x1)), 5),
        "height": round(max(0.0, min(1.0, y2 - y1)), 5),
    }


def _match_bbox_for_vision_block(
    content: str,
    block_idx: int,
    total_blocks: int,
    docling_text_chunks: list[dict[str, Any]],
) -> dict[str, float] | None:
    """Match a Vision block back to the closest Docling bbox so source highlighting stays accurate."""
    anchor_match = _QUESTION_ANCHOR_RE.match(content)
    if anchor_match:
        q_num = anchor_match.group(1)
        matched_bboxes = []
        for chunk in docling_text_chunks:
            m = _QUESTION_ANCHOR_RE.match(str(chunk.get("content", "")))
            if m and m.group(1) == q_num and chunk.get("bbox"):
                matched_bboxes.append(chunk["bbox"])
        if matched_bboxes:
            combined = matched_bboxes[0]
            for extra in matched_bboxes[1:]:
                combined = _union_bbox(combined, extra)
            return combined

    valid_docling = [c for c in docling_text_chunks if c.get("bbox")]
    if valid_docling:
        mapped_idx = min(
            len(valid_docling) - 1,
            int(round((block_idx / max(1, total_blocks - 1)) * (len(valid_docling) - 1)))
            if total_blocks > 1
            else 0,
        )
        return valid_docling[mapped_idx]["bbox"]

    return None


def merge_vision_blocks_with_docling_figures(
    vision_blocks: list[dict[str, Any]],
    original_chunks: list[dict[str, Any]],
    model_used: str = DEFAULT_VISION_MODEL,
) -> list[dict[str, Any]]:
    """Combine clean LaTeX blocks from OpenRouter Vision with Docling's cropped figure assets & bboxes."""
    docling_figures = [c for c in original_chunks if c.get("element_type") == "figure"]
    docling_text = [c for c in original_chunks if c.get("element_type") != "figure"]

    cleaned_blocks: list[dict[str, Any]] = []
    for raw in vision_blocks:
        if not isinstance(raw, dict):
            continue
        content = str(raw.get("content", "") or "").strip()
        if not content:
            continue
        raw_type = str(raw.get("element_type", "paragraph")).strip().lower()
        etype = raw_type if raw_type in {"heading", "paragraph", "table"} else "paragraph"
        cleaned_blocks.append({"element_type": etype, "content": content})

    if not cleaned_blocks:
        return original_chunks

    total_blocks = len(cleaned_blocks)
    vision_chunks: list[dict[str, Any]] = []
    for idx, blk in enumerate(cleaned_blocks):
        bbox = _match_bbox_for_vision_block(blk["content"], idx, total_blocks, docling_text)
        vision_chunks.append(
            {
                "chunk_index": 0,
                "element_type": blk["element_type"],
                "content": blk["content"],
                "bbox": bbox,
                "content_hash": hashlib.sha256(blk["content"].encode("utf-8")).hexdigest(),
                "local_asset_path": None,
                "asset_filename": None,
                "metadata": {
                    "format": "markdown",
                    "hasLatex": "$" in blk["content"],
                    "extractionMode": "openrouter-vision-math",
                    "visionModel": model_used,
                },
            }
        )

    combined: list[dict[str, Any]] = []
    used_fig_indices: set[int] = set()

    for idx, v_chunk in enumerate(vision_chunks):
        combined.append(v_chunk)
        v_bbox = v_chunk.get("bbox")
        next_bbox = vision_chunks[idx + 1].get("bbox") if idx + 1 < len(vision_chunks) else None

        if v_bbox is not None:
            v_top = v_bbox["y"]
            next_top = next_bbox["y"] if next_bbox is not None else 1.01
            for f_idx, fig in enumerate(docling_figures):
                if f_idx in used_fig_indices:
                    continue
                f_bbox = fig.get("bbox")
                if f_bbox is None:
                    continue
                f_cy = f_bbox["y"] + f_bbox["height"] / 2.0
                if (v_top - 0.03) <= f_cy < next_top:
                    combined.append(fig)
                    used_fig_indices.add(f_idx)

    for f_idx, fig in enumerate(docling_figures):
        if f_idx not in used_fig_indices:
            combined.append(fig)

    for final_idx, chunk in enumerate(combined):
        chunk["chunk_index"] = final_idx

    return combined


def refine_single_page(
    page_webp_path: Path,
    original_chunks: list[dict[str, Any]],
    api_key: str,
    models: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Refine one math-heavy page via OpenRouter free Vision models (zero-cost fallback chain)."""
    candidate_models = models or _get_vision_models()
    image_data_url = _encode_page_as_jpeg_data_url(page_webp_path)
    last_error: Exception | None = None

    for model in candidate_models:
        try:
            blocks = _call_openrouter_vision_blocks(
                image_data_url=image_data_url,
                api_key=api_key,
                model=model,
            )
            return merge_vision_blocks_with_docling_figures(
                blocks,
                original_chunks,
                model_used=model,
            )
        except (urllib.error.URLError, TimeoutError, ValueError, json.JSONDecodeError) as exc:
            last_error = exc
            logger.warning("OpenRouter Vision math refine failed with model=%s: %s", model, exc)

    if last_error is not None:
        logger.warning("Falling back to Docling chunks after OpenRouter Vision error: %s", last_error)
    return original_chunks


def refine_math_pages_in_parallel(
    parsed_pages: list[dict[str, Any]],
    on_page_refined: Callable[[int, int], None] | None = None,
) -> int:
    """In-place refine only the pages that contain broken MathType/dense math formulas.

    Returns the number of pages refined via OpenRouter Vision.
    """
    if not is_math_vision_enabled():
        return 0

    api_key = os.environ.get("OPENROUTER_API_KEY", "").strip()
    targets: list[dict[str, Any]] = [
        page
        for page in parsed_pages
        if not page.get("is_skipped") and page_needs_math_vision_refinement(page.get("chunks", []))
    ]
    if not targets:
        return 0

    total_targets = len(targets)
    logger.info("Refining %s math page(s) in parallel via OpenRouter Vision", total_targets)
    refined_count = 0

    worker_count = min(MAX_VISION_WORKERS, total_targets)
    with ThreadPoolExecutor(max_workers=worker_count) as executor:
        future_to_page = {
            executor.submit(
                refine_single_page,
                Path(page["local_webp_path"]),
                page["chunks"],
                api_key,
            ): page
            for page in targets
        }
        done_count = 0
        for future in as_completed(future_to_page):
            page = future_to_page[future]
            done_count += 1
            try:
                updated_chunks = future.result()
                if updated_chunks is not page["chunks"]:
                    page["chunks"] = updated_chunks
                    refined_count += 1
            except Exception as exc:
                logger.warning("Unexpected error refining page %s: %s", page.get("page_number"), exc)
            if on_page_refined is not None:
                on_page_refined(done_count, total_targets)

    return refined_count
