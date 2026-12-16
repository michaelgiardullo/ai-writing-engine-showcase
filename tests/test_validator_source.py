import hashlib
import json

import pytest
from pypdf import PdfWriter

from src.extraction.validator import ExtractionValidator


@pytest.fixture
def extraction(tmp_path):
    """Build a real one-page PDF and its corresponding extraction checkpoint."""
    pdf = tmp_path / "sample.pdf"
    writer = PdfWriter()
    writer.add_blank_page(width=144, height=72)
    writer.write(pdf)
    raw = tmp_path / "raw"
    raw.mkdir()
    manifest = {
        "source": pdf.name,
        "total_pages": 1,
        "sha256": hashlib.sha256(pdf.read_bytes()).hexdigest()
    }
    (raw / "manifest.json").write_text(json.dumps(manifest))
    (raw / "page_0001.json").write_text(json.dumps({
        "page_number": 1, "text": "", "method": "ocr", "needs_review": True
    }))
    return raw, pdf


def test_source_matches(extraction):
    """Verify the original PDF, page count and fingerprint independently."""
    raw, pdf = extraction
    report = ExtractionValidator().validate_source(raw, pdf)
    assert report["complete"] and report["source_verified"]


def test_changed_source(extraction):
    """Reject a stale extraction if the PDF fingerprint changes."""
    raw, pdf = extraction
    path = raw / "manifest.json"
    manifest = json.loads(path.read_text())
    manifest["sha256"] = "wrong"
    path.write_text(json.dumps(manifest))
    report = ExtractionValidator().validate_source(raw, pdf)
    assert not report["source_hash_matches"]
    assert not report["complete"]


def test_invalid_manifest(extraction):
    """Reject a manifest without source information."""
    raw, _ = extraction
    (raw / "manifest.json").write_text('{"total_pages": 1}')
    with pytest.raises(ValueError, match="Invalid source"):
        ExtractionValidator().validate_document(raw)
