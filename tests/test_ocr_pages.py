import pytest
from PIL import Image
from pypdf import PdfWriter

from src.extraction.ocr import OCRProcessor


def test_render_page(tmp_path):
    """Verify that a PDF page renders into an image with the expected dimensions."""
    file = tmp_path / "sample.pdf"

    writer = PdfWriter()
    writer.add_blank_page(width=144, height=72)
    writer.write(file)

    ocr = OCRProcessor()
    image = ocr.render_page(file, page_number=1, dpi=72)

    assert isinstance(image, Image.Image)
    assert image.size == (144, 72)

    image.close()


def test_invalid_page_number(tmp_path):
    """Verify that requesting a nonexistent PDF page raises an exception."""
    file = tmp_path / "sample.pdf"

    writer = PdfWriter()
    writer.add_blank_page(width=144, height=72)
    writer.write(file)

    ocr = OCRProcessor()

    with pytest.raises(ValueError):  # Expect an invalid page to be rejected
        ocr.render_page(file, page_number=2)


def test_invalid_dpi():
    """Verify that an invalid rendering resolution is rejected."""
    ocr = OCRProcessor()

    with pytest.raises(ValueError):
        ocr.render_page("sample.pdf", page_number=1, dpi=0)
