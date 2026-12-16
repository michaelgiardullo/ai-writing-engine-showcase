import pytest
from pypdf import PdfWriter
from unittest.mock import Mock, patch

from src.extraction.pdf import PDFExtractor


def test_missing_directory(tmp_path):
    # tmp_path is a temporary directory automatically provided by pytest.

    """Verify that initialization rejects nonexistent directories."""
    with pytest.raises(FileNotFoundError):  # Passes if this exception is raised
        PDFExtractor(tmp_path / "missing")


def test_path_is_file(tmp_path):
    """Verify that initialization rejects files supplied instead of directories."""
    file = tmp_path / "file.txt"
    file.touch()  # Create an empty file

    with pytest.raises(NotADirectoryError):
        PDFExtractor(file)


def test_find_pdfs(tmp_path):
    # Create three temporary files with different extensions.
    """Verify PDF filtering, case-insensitive extensions and alphabetical ordering."""
    for name in ["b.PDF", "a.pdf", "notes.txt"]:
        (tmp_path / name).touch()

    (tmp_path / "folder.pdf").mkdir()  # Create a directory disguised as a PDF

    extractor = PDFExtractor(tmp_path)

    files = extractor.find_pdfs()

    filenames = [file.name for file in files]  # Extract filenames from Path objects

    assert filenames == ["a.pdf", "b.PDF"]  # Check filtering and sorting


def test_extract_blank_pages(tmp_path):
    """Verify that blank pages are retained with their original page numbers."""
    file = tmp_path / "blank.pdf"

    writer = PdfWriter()  # Create an object capable of writing PDFs

    for _ in range(2):  # Repeat twice; the loop counter is unused
        writer.add_blank_page(width=612, height=792)

    writer.write(file)  # Save the generated PDF to disk

    extractor = PDFExtractor(tmp_path)
    pages = extractor.extract_pages(file)

    assert pages == [
        {"page_number": 1, "text": ""},
        {"page_number": 2, "text": ""}
    ]


def test_extract_preserves_text(tmp_path):
    """Verify that extracted text is returned without modifying its formatting."""
    file = tmp_path / "sample.pdf"
    file.touch()

    page = Mock()  # Create a simulated PDF page

    page.get.return_value = True  # Simulate an existing PDF content stream

    page.extract_text.return_value = "    CHARACTER\nDialogue."

    # Temporarily replace the real PdfReader with a simulated version.
    with patch("src.extraction.pdf.PdfReader") as reader:

        reader.return_value.pages = [page]  # Simulate a PDF containing one page

        extractor = PDFExtractor(tmp_path)
        result = extractor.extract_pages(file)

    assert result == [
        {"page_number": 1, "text": "    CHARACTER\nDialogue."}
    ]

    # Verify that extract_text was called exactly once using layout mode.
    page.extract_text.assert_called_once_with(
        extraction_mode="layout"
    )
