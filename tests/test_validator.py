import json
import pytest

from src.extraction.validator import ExtractionValidator


@pytest.fixture
def document(tmp_path):
    """Create a simulated extraction containing one text page and one blank page."""

    tmp_path = tmp_path / "document"
    tmp_path.mkdir()

    (tmp_path / "manifest.json").write_text(json.dumps({
        "source": "sample.pdf",
        "total_pages": 2
    }))

    records = [
        {
            "page_number": 1,
            "text": "Sample extracted text",
            "method": "text",
            "needs_review": False
        },
        {
            "page_number": 2,
            "text": "",
            "method": "ocr",
            "needs_review": True
        }
    ]

    for record in records:
        file = tmp_path / f"page_{record['page_number']:04d}.json"
        file.write_text(json.dumps(record))

    return tmp_path


def test_complete_document(document):
    """Verify full coverage and statistics even when a page is blank."""

    report = ExtractionValidator().validate_document(document)

    assert report["complete"] is True
    assert report["coverage_percent"] == 100
    assert report["valid_pages"] == 2
    assert report["empty_pages"] == [2]
    assert report["needs_review"] == [2]
    assert report["total_words"] == 3
    assert report["extraction_methods"] == {"text": 1, "ocr": 1}


def test_missing_page(document):
    """Verify that a missing checkpoint causes incomplete coverage."""

    (document / "page_0002.json").unlink()  # Delete temporary test file

    report = ExtractionValidator().validate_document(document)

    assert report["missing_pages"] == [2]
    assert report["coverage_percent"] == 50
    assert report["complete"] is False


def test_corrupt_json(document):
    """Verify that malformed JSON is reported as an invalid page."""

    (document / "page_0001.json").write_text("not json")

    report = ExtractionValidator().validate_document(document)

    assert report["invalid_pages"] == [1]
    assert report["complete"] is False


def test_wrong_page_number(document):
    """Verify that incorrect or duplicate internal page numbers are rejected."""

    file = document / "page_0002.json"

    record = json.loads(file.read_text())
    record["page_number"] = 1
    file.write_text(json.dumps(record))

    report = ExtractionValidator().validate_document(document)

    assert report["invalid_pages"] == [2]
    assert report["complete"] is False


def test_unexpected_page(document):
    """Verify that unexpected checkpoint files are detected."""

    (document / "page_0003.json").write_text("{}")

    report = ExtractionValidator().validate_document(document)

    assert report["unexpected_files"] == ["page_0003.json"]
    assert report["complete"] is False


def test_validate_directory(document):
    """Verify that document manifests are discovered recursively."""

    reports = ExtractionValidator().validate_directory(document.parent)

    assert any(
        report["source"] == "sample.pdf" for report in reports
    )


def test_no_manifests(tmp_path):
    """Verify that an empty directory produces a clear exception."""

    with pytest.raises(FileNotFoundError):
        ExtractionValidator().validate_directory(tmp_path)
