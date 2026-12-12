"""Unit tests for reading-order sorting, same-line fragment joining, OCR normalization,
and semantic block chunking in docling-service."""

from __future__ import annotations

import hashlib
import unittest

from app.parser import ChunkDict, normalize_ocr_chunk_text, organize_and_merge_page_chunks


def _chunk(
    content: str,
    *,
    element_type: str = "paragraph",
    x: float = 0.1,
    y: float = 0.1,
    w: float = 0.4,
    h: float = 0.02,
    idx: int = 0,
    asset: str | None = None,
) -> ChunkDict:
    return {
        "chunk_index": idx,
        "element_type": element_type,  # type: ignore[typeddict-item]
        "content": content,
        "bbox": {"x": x, "y": y, "width": w, "height": h},
        "content_hash": hashlib.sha256(content.encode("utf-8")).hexdigest(),
        "local_asset_path": asset,
        "asset_filename": "p0001_fig01.webp" if asset else None,
        "metadata": {"format": "markdown"},
    }


class ChunkMergingTests(unittest.TestCase):
    def test_fixes_out_of_order_code_line_and_merges_question_with_all_four_options(self) -> None:
        # Reproduce exact CO3005 page 1 bug: `[0-9]+ {<action>};` fell between (B) and (C),
        # `(A)` was OCR'd as `(a)` and `(C)` as `(©)`
        raw = [
            _chunk("Câu 1. [Al-1] Để sửa đổi chuỗi lexeme trong token...", x=0.09, y=0.28, w=0.80, h=0.05, idx=0),
            _chunk("NUMBER:", x=0.36, y=0.365, w=0.07, h=0.01, idx=1),
            _chunk("- (a) text.", element_type="list", x=0.12, y=0.400, w=0.07, h=0.02, idx=2),
            _chunk("- (B) lexeme.", element_type="list", x=0.34, y=0.399, w=0.09, h=0.02, idx=3),
            _chunk("[0-9]+ {<action>};", x=0.45, y=0.364, w=0.18, h=0.012, idx=4),
            _chunk("- (©) type.", element_type="list", x=0.56, y=0.400, w=0.07, h=0.02, idx=5),
            _chunk("- (D) token.", element_type="list", x=0.78, y=0.400, w=0.08, h=0.02, idx=6),
        ]

        merged = organize_and_merge_page_chunks(raw)
        self.assertEqual(len(merged), 1)
        content = merged[0]["content"]
        self.assertIn("[A1-1]", content)
        self.assertIn("NUMBER: [0-9]+ {<action>};", content)
        self.assertIn("- (A) text.", content)
        self.assertIn("- (B) lexeme.", content)
        self.assertIn("- (C) type.", content)
        self.assertIn("- (D) token.", content)
        # Code line MUST appear before option (A)
        self.assertLess(content.index("NUMBER: [0-9]+ {<action>};"), content.index("- (A) text."))
        # Union bbox must span from question top (0.28) down to options bottom (~0.42)
        bbox = merged[0]["bbox"]
        self.assertIsNotNone(bbox)
        assert bbox is not None
        self.assertAlmostEqual(bbox["y"], 0.28, places=2)
        self.assertGreaterEqual(bbox["y"] + bbox["height"], 0.41)

    def test_joins_split_grammar_lines_and_separates_questions(self) -> None:
        raw = [
            _chunk("Câu 4. [A1-1] Cho các luật từ vựng:", x=0.09, y=0.61, w=0.5, h=0.015, idx=0),
            _chunk("DIGIT:", x=0.41, y=0.65, w=0.06, h=0.01, idx=1),
            _chunk("[0-9];", x=0.49, y=0.65, w=0.06, h=0.01, idx=2),
            _chunk("INT:", x=0.41, y=0.67, w=0.04, h=0.01, idx=3),
            _chunk("DIGIT+;", x=0.47, y=0.67, w=0.07, h=0.01, idx=4),
            _chunk("Câu 5. [A1-2] Một danh sách đặc biệt là:", x=0.09, y=0.77, w=0.5, h=0.015, idx=5),
        ]

        merged = organize_and_merge_page_chunks(raw)
        self.assertEqual(len(merged), 2)
        self.assertIn("DIGIT: [0-9];", merged[0]["content"])
        self.assertIn("INT: DIGIT+;", merged[0]["content"])
        self.assertTrue(merged[1]["content"].startswith("Câu 5."))

    def test_preserves_rich_figure_and_table_as_dedicated_chunks(self) -> None:
        raw = [
            _chunk("Câu 25. Cho hàm số có đồ thị sau:", x=0.1, y=0.1, w=0.6, h=0.02, idx=0),
            _chunk(
                '![Hình minh họa - Trang 1](asset://p0001_fig01.webp "bbox:0.6,0.2,0.3,0.3")',
                element_type="figure",
                x=0.6,
                y=0.2,
                w=0.3,
                h=0.3,
                idx=1,
                asset="/tmp/p0001_fig01.webp",
            ),
            _chunk("Câu 26. Khẳng định nào đúng?", x=0.1, y=0.55, w=0.6, h=0.02, idx=2),
        ]

        merged = organize_and_merge_page_chunks(raw)
        self.assertEqual(len(merged), 3)
        self.assertEqual(merged[1]["element_type"], "figure")
        self.assertEqual(merged[1]["local_asset_path"], "/tmp/p0001_fig01.webp")

    def test_normalizes_duplicate_bullets_and_ocr_pipe_artifact(self) -> None:
        self.assertEqual(
            normalize_ocr_chunk_text("- — Các câu hỏi chỉ có | đáp án đúng."),
            "- Các câu hỏi chỉ có 1 đáp án đúng.",
        )
        self.assertEqual(
            normalize_ocr_chunk_text("- « một danh sách gồm nhiều phần tử."),
            "- một danh sách gồm nhiều phần tử.",
        )


if __name__ == "__main__":
    unittest.main()

