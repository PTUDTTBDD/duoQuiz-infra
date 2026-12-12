"""Unit tests for selective OpenRouter Vision Math/LaTeX refinement."""

from __future__ import annotations

import hashlib
import io
import json
import unittest
import urllib.error
from unittest.mock import patch

from app.math_vision_refiner import (
    _call_openrouter_vision_blocks,
    detect_broken_math_text,
    merge_vision_blocks_with_docling_figures,
    page_needs_math_vision_refinement,
    parse_delimited_vision_blocks,
)


def _chunk(
    content: str,
    *,
    element_type: str = "paragraph",
    x: float = 0.1,
    y: float = 0.2,
    w: float = 0.6,
    h: float = 0.15,
    asset: str | None = None,
) -> dict[str, object]:
    return {
        "chunk_index": 0,
        "element_type": element_type,
        "content": content,
        "bbox": {"x": x, "y": y, "width": w, "height": h},
        "content_hash": hashlib.sha256(content.encode("utf-8")).hexdigest(),
        "local_asset_path": asset,
        "asset_filename": "p0001_fig02.webp" if asset else None,
        "metadata": {"format": "markdown"},
    }


class MathVisionRefinerTests(unittest.TestCase):
    def test_detects_broken_mathtype_on_pages_1_2_and_3(self) -> None:
        q26_text = (
            "Câu 26. Hàm số ( ) y f x = có đồ thị hàm số như hình bên.\n"
            "- Điểm ( ) 1;1 - là tâm đối xứng đồ thị hàm số ( ) y f x =\n"
            "- Hàm số ( ) y f x = là hàm số 2 1 x y x - = - ."
        )
        q29_page2 = (
            "Câu 29. Cho đồ thị của hàm số ( ) y f x = như sau:\n"
            "D. Đồ thị hàm số ( ) y f x = có điểm cực đại ( ) 2;4 và điểm cực tiểu ( ) 2; 4 - - ."
        )
        q33_page3 = "Câu 33. Cho hàm số ( ) 3 3 ; y ax x d a d = + + ∈ có đồ thị như hình vẽ."

        self.assertTrue(detect_broken_math_text(q26_text))
        self.assertTrue(detect_broken_math_text(q29_page2))
        self.assertTrue(detect_broken_math_text(q33_page3))
        self.assertTrue(page_needs_math_vision_refinement([_chunk(q26_text)]))
        self.assertTrue(page_needs_math_vision_refinement([_chunk(q29_page2)]))
        self.assertTrue(page_needs_math_vision_refinement([_chunk(q33_page3)]))

    def test_does_not_false_trigger_on_cs_exam_or_regular_vietnamese_report(self) -> None:
        co3005_text = (
            "Câu 1. [A1-1] Để sửa đổi chuỗi lexeme trong token do bộ phân tích từ vựng sinh ra bởi ANTLR4:\n"
            "NUMBER: [0-9]+ {<action>};\n"
            "- (A) text.\n"
            "- (B) lexeme.\n"
            "- (C) type.\n"
            "- (D) token."
        )
        report_text = (
            "Chương 2: Phân tích yêu cầu hệ thống (Functional & Non-Functional Requirements).\n"
            "- Thời gian phản hồi API dưới 500ms với 95% yêu cầu.\n"
            "- Tỷ lệ chuyển đổi người dùng đạt 85%."
        )
        self.assertFalse(detect_broken_math_text(co3005_text))
        self.assertFalse(detect_broken_math_text(report_text))
        self.assertFalse(page_needs_math_vision_refinement([_chunk(co3005_text), _chunk(report_text)]))

    def test_parses_delimited_latex_blocks_without_backslash_escape_errors(self) -> None:
        raw_output = r"""<<<BLOCK:heading>>>
# DẠNG 2: XÁC ĐỊNH HỆ SỐ CỦA HÀM SỐ
<<<END_BLOCK>>>

<<<BLOCK:paragraph>>>
Câu 26. Hàm số $y = f(x)$ có đồ thị hàm số như hình bên.
A. Điểm $(-1; 1)$ là tâm đối xứng đồ thị hàm số $y = f(x)$.
B. Đồ thị có tiệm cận đứng $x = -1$, tiệm cận ngang $y = 1$, $\lim_{x \to -\infty} y = 1$.
C. Hàm số là $y = \frac{x - 2}{x - 1}$ với $x \ne 1$, $x \in \mathbb{R} \setminus \{1\}$.
D. Đồng biến trên $(-\infty; -1)$ và $(-1; +\infty)$ với $\beta > 0$.
<<<END_BLOCK>>>

<<<BLOCK:table>>>
| $x$ | $-\infty$ | $1$ | $+\infty$ |
| --- | --- | --- | --- |
| $y'$ | - | $0$ | - |
| $y$ | $+\infty$ $\searrow$ | $-2$ | $\searrow$ $-\infty$ |
<<<END_BLOCK>>>"""

        blocks = parse_delimited_vision_blocks(raw_output)
        self.assertEqual(len(blocks), 3)
        self.assertEqual(blocks[0]["element_type"], "heading")
        self.assertEqual(blocks[1]["element_type"], "paragraph")
        self.assertEqual(blocks[2]["element_type"], "table")
        self.assertIn(r"\frac{x - 2}{x - 1}", blocks[1]["content"])
        self.assertIn(r"\lim_{x \to -\infty}", blocks[1]["content"])
        self.assertIn(r"\mathbb{R} \setminus \{1\}", blocks[1]["content"])
        self.assertIn(r"\ne 1", blocks[1]["content"])
        self.assertIn(r"\beta > 0", blocks[1]["content"])

    def test_parses_plain_markdown_fallback_when_delimiters_missing(self) -> None:
        plain = "# Tiêu đề\n\nCâu 1. Tính $\\frac{1}{2} + \\sqrt{3}$.\n\n| $x$ | $1$ |\n| --- | --- |"
        blocks = parse_delimited_vision_blocks(plain)
        self.assertEqual(len(blocks), 3)
        self.assertEqual(blocks[0]["element_type"], "heading")
        self.assertEqual(blocks[1]["element_type"], "paragraph")
        self.assertEqual(blocks[2]["element_type"], "table")

    def test_merges_clean_latex_blocks_while_preserving_docling_figures_and_bboxes(self) -> None:
        original_chunks = [
            _chunk(
                "Câu 25. Cho hàm số ( ) y f x = có bảng biến thiên như hình vẽ.",
                x=0.1,
                y=0.05,
                w=0.55,
                h=0.12,
            ),
            _chunk(
                "Câu 26. Hàm số ( ) y f x = có đồ thị hàm số như hình bên.",
                x=0.1,
                y=0.20,
                w=0.58,
                h=0.18,
            ),
            _chunk(
                '![Hình minh họa - Trang 1](asset://p0001_fig02.webp "bbox:0.7368,0.2044,0.2165,0.1510")',
                element_type="figure",
                x=0.7368,
                y=0.2044,
                w=0.2165,
                h=0.1510,
                asset="/tmp/p0001_fig02.webp",
            ),
        ]

        vision_blocks = [
            {
                "element_type": "paragraph",
                "content": r"Câu 25. Cho hàm số $y = f(x)$ có bảng biến thiên như hình vẽ.",
            },
            {
                "element_type": "paragraph",
                "content": (
                    "Câu 26. Hàm số $y = f(x)$ có đồ thị hàm số như hình bên.\n"
                    "A. Điểm $(-1; 1)$ là tâm đối xứng đồ thị hàm số $y = f(x)$\n"
                    "C. Hàm số $y = f(x)$ là hàm số $y = \\frac{x - 2}{x - 1}$."
                ),
            },
        ]

        merged = merge_vision_blocks_with_docling_figures(
            vision_blocks,
            original_chunks,
            model_used="meta/muse-ember-1.1:free",
        )
        self.assertEqual(len(merged), 3)
        self.assertIn(r"$y = \frac{x - 2}{x - 1}$", str(merged[1]["content"]))
        self.assertEqual(merged[1]["bbox"]["y"], 0.2)  # type: ignore[index]
        self.assertEqual(merged[1]["metadata"]["hasLatex"], True)  # type: ignore[index]
        self.assertEqual(merged[1]["metadata"]["extractionMode"], "openrouter-vision-math")  # type: ignore[index]
        self.assertEqual(merged[1]["metadata"]["visionModel"], "meta/muse-ember-1.1:free")  # type: ignore[index]
        self.assertEqual(merged[2]["element_type"], "figure")
        self.assertEqual(merged[2]["local_asset_path"], "/tmp/p0001_fig02.webp")

    def test_retries_without_reasoning_param_on_http_400(self) -> None:
        captured_bodies: list[dict[str, object]] = []

        class _FakeResp:
            def __enter__(self) -> _FakeResp:
                return self

            def __exit__(self, *args: object) -> None:
                return None

            def read(self) -> bytes:
                payload = {
                    "choices": [
                        {
                            "message": {
                                "content": "<<<BLOCK:paragraph>>>\nCâu 1. $y = x^2$\n<<<END_BLOCK>>>"
                            }
                        }
                    ]
                }
                return json.dumps(payload).encode("utf-8")

        def _fake_urlopen(req: object, timeout: int = 90) -> _FakeResp:
            raw_data = getattr(req, "data", b"{}")
            body = json.loads(raw_data.decode("utf-8"))
            captured_bodies.append(body)
            if len(captured_bodies) == 1:
                raise urllib.error.HTTPError(
                    url="https://openrouter.ai/api/v1/chat/completions",
                    code=400,
                    msg="Bad Request",
                    hdrs=None,  # type: ignore[arg-type]
                    fp=io.BytesIO(b"reasoning unsupported"),
                )
            return _FakeResp()

        with patch("urllib.request.urlopen", side_effect=_fake_urlopen):
            blocks = _call_openrouter_vision_blocks(
                image_data_url="data:image/jpeg;base64,abc",
                api_key="test-key",
                model="meta/muse-ember-1.1:free",
            )

        self.assertEqual(len(captured_bodies), 2)
        self.assertIn("reasoning", captured_bodies[0])
        self.assertNotIn("reasoning", captured_bodies[1])
        self.assertEqual(len(blocks), 1)
        self.assertIn("$y = x^2$", blocks[0]["content"])


if __name__ == "__main__":
    unittest.main()
