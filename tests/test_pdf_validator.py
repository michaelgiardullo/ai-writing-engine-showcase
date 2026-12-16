from io import BytesIO

import pytest
from pypdf import PdfWriter

from src.extraction.pdf_validator import PDFValidator


def make_pdf(pages=1, encrypted=False):
    """Create a PDF in memory without using private source documents."""
    stream = BytesIO()
    writer = PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(width=100, height=100)
    if encrypted:
        writer.encrypt("test-password")
    writer.write(stream)
    stream.seek(0)
    return stream


def test_valid_pdf():
    """Return the actual number of pages."""
    assert PDFValidator().validate(make_pdf(3)) == 3


def test_non_pdf():
    """Reject ordinary text masquerading as a PDF."""
    with pytest.raises(ValueError, match="signature"):
        PDFValidator().validate(BytesIO(b"not a PDF"))


def test_truncated_pdf():
    """Reject a PDF header without a readable document structure."""
    with pytest.raises(ValueError):
        PDFValidator().validate(BytesIO(b"%PDF-1.7\n"))


def test_encrypted_pdf():
    """Reject encrypted documents before attempting extraction."""
    with pytest.raises(ValueError, match="Encrypted"):
        PDFValidator().validate(make_pdf(encrypted=True))


def test_empty_pdf():
    """Reject a structurally readable PDF containing zero pages."""
    with pytest.raises(ValueError, match="no pages"):
        PDFValidator().validate(make_pdf(0))


@pytest.mark.parametrize("valid", [True, False])
def test_stream_position_restored(valid):
    """Preserve the caller's stream position on success and failure."""
    stream = make_pdf() if valid else BytesIO(b"invalid")
    stream.seek(2)
    if valid:
        PDFValidator().validate(stream)
    else:
        with pytest.raises(ValueError):
            PDFValidator().validate(stream)
    assert stream.tell() == 2
