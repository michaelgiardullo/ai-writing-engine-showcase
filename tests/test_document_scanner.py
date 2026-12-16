import json
import pytest

from unittest.mock import Mock
from pypdf import PdfWriter

from src.extraction.scanner import DocumentScanner


def create_pdf(file):
    """Create a two-page PDF for testing without real source documents."""

    writer = PdfWriter()

    for _ in range(2):
        writer.add_blank_page(width=144, height=72)

    writer.write(file)


@pytest.fixture
def processor():
    """Provide simulated OCR results without invoking an OCR engine."""

    processor = Mock()
    processor.get_hardware.return_value = {}
    processor.recognize_image.return_value = [
        {"text": "Recovered text"}
    ]

    return processor


def test_text_mode(tmp_path, processor):
    """Verify text-only extraction never invokes OCR."""

    file = tmp_path / "sample.pdf"
    create_pdf(file)

    scanner = DocumentScanner(processor)

    output = scanner.scan(
        file, tmp_path / "results", mode="text"
    )

    record = json.loads(
        (output / "page_0001.json").read_text()
    )

    assert record["method"] == "text"
    processor.recognize_image.assert_not_called()


def test_auto_mode(tmp_path, processor):
    """Verify empty embedded text triggers OCR automatically."""

    file = tmp_path / "sample.pdf"
    create_pdf(file)

    scanner = DocumentScanner(processor)

    output = scanner.scan(
        file, tmp_path / "results", dpi=72
    )

    record = json.loads(
        (output / "page_0001.json").read_text()
    )

    assert record["method"] == "ocr"
    assert record["text"] == "Recovered text"
    assert processor.recognize_image.call_count == 2


def test_scan_directory(tmp_path, processor):
    """Verify all PDFs in the source directory are processed."""

    sources = tmp_path / "sources"
    sources.mkdir()

    for name in ["book_a.pdf", "book_b.pdf"]:
        create_pdf(sources / name)

    scanner = DocumentScanner(processor)

    results = scanner.scan_directory(
        sources, tmp_path / "results", mode="text"
    )

    assert len(results) == 2

    for directory in results:
        assert len(list(directory.glob("page_*.json"))) == 2


def test_mode_mismatch(tmp_path, processor):
    """Prevent checkpoints from being reused with a different extraction mode."""

    file = tmp_path / "sample.pdf"
    create_pdf(file)

    scanner = DocumentScanner(processor)
    output = tmp_path / "results"

    scanner.scan(file, output, mode="text")

    with pytest.raises(ValueError):
        scanner.scan(file, output, mode="ocr")
