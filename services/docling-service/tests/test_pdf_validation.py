import tempfile
import unittest
from pathlib import Path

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


if __name__ == "__main__":
    unittest.main()
