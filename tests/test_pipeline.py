import pytest

from PIL import Image
from unittest.mock import Mock

from src.extraction.pipeline import ExtractionPipeline


@pytest.fixture
def processor():
    """Provide a simulated OCR processor for isolated testing."""

    processor = Mock()

    processor.render_page.return_value = Image.new("RGB", (10, 10))
    processor.recognize_image.return_value = [
        {"text": "Recognized text from scanned page."}
    ]

    return processor


def test_method_selection(processor):
    """Verify automatic and manually selected extraction methods."""

    pipeline = ExtractionPipeline(processor, min_characters=100)

    assert pipeline.select_method("") == "ocr"
    assert pipeline.select_method("Footer") == "ocr"
    assert pipeline.select_method("A" * 100) == "text"
    assert pipeline.select_method("", mode="text") == "text"
    assert pipeline.select_method("A" * 100, mode="ocr") == "ocr"


def test_invalid_configuration(processor):
    """Verify that invalid thresholds and extraction modes are rejected."""

    with pytest.raises(ValueError):
        ExtractionPipeline(processor, min_characters=0)

    pipeline = ExtractionPipeline(processor)

    with pytest.raises(ValueError):
        pipeline.select_method("", mode="invalid")


def test_standard_extraction(processor):
    """Verify sufficient embedded text is returned without calling OCR."""

    pipeline = ExtractionPipeline(processor)

    text = "A" * 200

    result = pipeline.extract_page("sample.pdf", 1, text)

    assert result["method"] == "text"
    assert result["text"] == text
    assert result["ocr_attempted"] is False
    assert result["needs_review"] is False

    processor.recognize_image.assert_not_called()


def test_automatic_ocr(processor):
    """Verify that insufficient embedded text triggers OCR."""

    pipeline = ExtractionPipeline(processor)

    result = pipeline.extract_page("sample.pdf", 1, "Footer")

    assert result["method"] == "ocr"
    assert result["text"] == "Recognized text from scanned page."
    assert result["embedded_text"] == "Footer"
    assert result["ocr_attempted"] is True

    processor.recognize_image.assert_called_once()


def test_empty_ocr_fallback(processor):
    """Verify embedded text is retained when automatic OCR finds nothing."""

    processor.recognize_image.return_value = []

    pipeline = ExtractionPipeline(processor)

    result = pipeline.extract_page("sample.pdf", 1, "Footer")

    assert result["method"] == "text"
    assert result["text"] == "Footer"
    assert result["needs_review"] is True


def test_forced_ocr(processor):
    """Verify forced OCR takes precedence over embedded text."""

    pipeline = ExtractionPipeline(processor)

    result = pipeline.extract_page(
        "sample.pdf", 1, "A" * 200, mode="ocr"
    )

    assert result["method"] == "ocr"
    assert result["ocr_attempted"] is True

    processor.recognize_image.assert_called_once()


def test_ocr_failure(processor):
    """Verify OCR failures are reported rather than silently ignored."""

    processor.recognize_image.side_effect = RuntimeError("OCR failed")

    pipeline = ExtractionPipeline(processor)

    with pytest.raises(RuntimeError):
        pipeline.extract_page("sample.pdf", 1, "")
