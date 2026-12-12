"""Unit tests for smart skipped-page classification in docling-service."""

from __future__ import annotations

import hashlib
import unittest

from app.parser import ChunkDict, classify_page_skip


def _make_chunk(content: str, element_type: str = "paragraph", idx: int = 0) -> ChunkDict:
    return {
        "chunk_index": idx,
        "element_type": element_type,  # type: ignore[typeddict-item]
        "content": content,
        "bbox": {"x": 0.1, "y": 0.1, "width": 0.8, "height": 0.1},
        "content_hash": hashlib.sha256(content.encode("utf-8")).hexdigest(),
        "local_asset_path": None,
        "asset_filename": None,
        "metadata": {"format": "markdown"},
    }


class PageSkipClassifierTests(unittest.TestCase):
    def test_skips_blank_or_page_number_only_page(self) -> None:
        is_skipped, reason = classify_page_skip([])
        self.assertTrue(is_skipped)
        self.assertEqual(reason, "BLANK_PAGE")

        is_skipped_num, reason_num = classify_page_skip([_make_chunk("Trang 12 / 30")])
        self.assertTrue(is_skipped_num)
        self.assertEqual(reason_num, "BLANK_PAGE")

    def test_skips_vietnamese_table_of_contents(self) -> None:
        chunks = [
            _make_chunk("# MỤC LỤC", element_type="heading", idx=0),
            _make_chunk("Chương 1. Ứng dụng đạo hàm ........ 3", idx=1),
            _make_chunk("Chương 2. Hàm số mũ và logarit ........ 18", idx=2),
            _make_chunk("Chương 3. Nguyên hàm và tích phân ........ 35", idx=3),
        ]
        is_skipped, reason = classify_page_skip(chunks)
        self.assertTrue(is_skipped)
        self.assertEqual(reason, "TABLE_OF_CONTENTS")

    def test_skips_english_table_of_contents_and_document_index(self) -> None:
        chunks = [
            _make_chunk("## Table of Contents", element_type="heading", idx=0),
            _make_chunk("1. Introduction .... 1", idx=1),
            _make_chunk("2. Architecture .... 5", idx=2),
        ]
        is_skipped, reason = classify_page_skip(chunks)
        self.assertTrue(is_skipped)
        self.assertEqual(reason, "TABLE_OF_CONTENTS")

        is_skipped_idx, reason_idx = classify_page_skip(
            [_make_chunk("1. Overview 1\n2. Methods 4")],
            raw_labels=["document_index"],
        )
        self.assertTrue(is_skipped_idx)
        self.assertEqual(reason_idx, "TABLE_OF_CONTENTS")

    def test_skips_thank_you_and_qa_slide(self) -> None:
        chunks = [
            _make_chunk("# Cảm ơn các bạn đã lắng nghe!", element_type="heading", idx=0),
            _make_chunk("Q&A - Hỏi và đáp", idx=1),
        ]
        is_skipped, reason = classify_page_skip(chunks)
        self.assertTrue(is_skipped)
        self.assertEqual(reason, "THANK_YOU_OR_QA")

    def test_keeps_short_continuation_overflow_page(self) -> None:
        # Short meaningful overflow sentence onto a new page (< 40 chars) MUST be kept
        chunks = [_make_chunk("Vậy đáp án đúng là C.")]
        is_skipped, reason = classify_page_skip(chunks)
        self.assertFalse(is_skipped)
        self.assertIsNone(reason)

    def test_keeps_page_with_only_diagram_or_table_or_formula(self) -> None:
        fig_chunks = [
            _make_chunk(
                '![Hình minh họa - Trang 2](asset://p0002_fig01.webp "bbox:0.10,0.20,0.80,0.50")',
                element_type="figure",
            )
        ]
        is_skipped_fig, _ = classify_page_skip(fig_chunks)
        self.assertFalse(is_skipped_fig)

        table_chunks = [
            _make_chunk(
                '| x | -oo | 1 | +oo |\n| --- | --- | --- | --- |',
                element_type="table",
            )
        ]
        is_skipped_tbl, _ = classify_page_skip(table_chunks)
        self.assertFalse(is_skipped_tbl)

    def test_keeps_cover_page_and_references_page(self) -> None:
        cover_chunks = [
            _make_chunk("# BÀI GIẢNG GIẢI TÍCH 12", element_type="heading", idx=0),
            _make_chunk("Chương 1: Hàm số bậc 3 và hàm hữu tỉ", idx=1),
            _make_chunk("Giảng viên: Nguyễn Văn A", idx=2),
        ]
        is_skipped_cover, _ = classify_page_skip(cover_chunks)
        self.assertFalse(is_skipped_cover)

        ref_chunks = [
            _make_chunk("# Tài liệu tham khảo", element_type="heading", idx=0),
            _make_chunk("[1] Stewart, J. Calculus: Early Transcendentals, 8th ed.", idx=1),
            _make_chunk("[2] Sách giáo khoa Toán 12, NXB Giáo dục.", idx=2),
        ]
        is_skipped_ref, _ = classify_page_skip(ref_chunks)
        self.assertFalse(is_skipped_ref)


if __name__ == "__main__":
    unittest.main()

