import json
import pytest

from unittest.mock import Mock
from pypdf import PdfWriter

from src.extraction.scanner import DocumentScanner


def create_pdf(file):
    """Generate a temporary three-page PDF for automated scanner tests."""
    writer = PdfWriter()

    for _ in range(3):
        writer.add_blank_page(width=144, height=72)

    writer.write(file)


def test_complete_scan(tmp_path):

    """Verify that every page is processed and saved as an individual checkpoint."""
    file = tmp_path / "sample.pdf"
    output = tmp_path / "results"

    create_pdf(file)

    processor = Mock()

    processor.get_hardware.return_value = {}

    processor.recognize_image.return_value = [
        {"text": "Sample text"}
    ]

    scanner = DocumentScanner(processor)
    scanner.scan(file, output, dpi=72)

    assert len(list(output.glob("page_*.json"))) == 3

    record = json.loads(
        (output / "page_0001.json").read_text()
    )

    assert record["text"] == "Sample text"
    assert processor.recognize_image.call_count == 3


def test_resume_scan(tmp_path):

    """Simulate an interrupted scan and verify that completed pages are not processed again."""
    file = tmp_path / "sample.pdf"
    output = tmp_path / "results"

    create_pdf(file)

    processor = Mock()
    processor.get_hardware.return_value = {}

    processor.recognize_image.side_effect = [
        [{"text": "Page one"}],
        RuntimeError("Interrupted")
    ]  # Simulate failure during the second page

    scanner = DocumentScanner(processor)

    with pytest.raises(RuntimeError):
        scanner.scan(file, output, dpi=72)

    assert (output / "page_0001.json").exists()
    assert not (output / "page_0002.json").exists()

    processor.recognize_image.reset_mock()
    processor.recognize_image.side_effect = None
    processor.recognize_image.return_value = []

    scanner.scan(file, output, dpi=72)

    assert processor.recognize_image.call_count == 2
    assert len(list(output.glob("page_*.json"))) == 3


def test_checkpoint_mismatch(tmp_path):

    """Verify that incompatible scanning settings cannot reuse existing checkpoints."""
    file = tmp_path / "sample.pdf"
    output = tmp_path / "results"

    create_pdf(file)

    processor = Mock()
    processor.get_hardware.return_value = {}
    processor.recognize_image.return_value = []

    scanner = DocumentScanner(processor)
    scanner.scan(file, output, dpi=72)

    with pytest.raises(ValueError):
        scanner.scan(file, output, dpi=144)
