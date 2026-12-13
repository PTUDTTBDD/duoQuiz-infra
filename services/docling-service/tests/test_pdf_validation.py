import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from app.page_renderer import MAX_PDF_PAGES, render_pages_to_webp
from app.pdf_validation import MAX_PDF_BYTES, validate_pdf_file


class PdfValidationTest(unittest.TestCase):
    def test_valid_header(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as directory:
            path = Path(directory) / "valid.pdf"
            path.write_bytes(b"%PDF-1.4\nfixture")
            validate_pdf_file(path)

    def test_invalid_header_and_size(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as directory:
            path = Path(directory) / "invalid.pdf"
            path.write_bytes(b"not-pdf")
            with self.assertRaisesRegex(ValueError, "signature"):
                validate_pdf_file(path)
            path.write_bytes(b"")
            with self.assertRaisesRegex(ValueError, "25 MB"):
                validate_pdf_file(path)
            with path.open("wb") as stream:
                stream.write(b"%PDF-")
                stream.truncate(MAX_PDF_BYTES + 1)
            with self.assertRaisesRegex(ValueError, "25 MB"):
                validate_pdf_file(path)

    def test_page_limit_is_250_and_rejects_251_pages(self):
        self.assertEqual(MAX_PDF_PAGES, 250)
        fake_reader = MagicMock()
        fake_reader.pages = [object()] * (MAX_PDF_PAGES + 1)
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as directory:
            pdf_path = Path(directory) / "too_many.pdf"
            pdf_path.write_bytes(b"%PDF-1.4\nfixture")
            with patch("app.page_renderer.PdfReader", return_value=fake_reader):
                with self.assertRaisesRegex(ValueError, f"maximum allowed {MAX_PDF_PAGES} pages \\(got {MAX_PDF_PAGES + 1}\\)"):
                    render_pages_to_webp(pdf_path, Path(directory) / "out")


if __name__ == "__main__":
    unittest.main()
