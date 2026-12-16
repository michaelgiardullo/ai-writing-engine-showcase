import pytest

from src.config import Settings
from src.registry import DocumentRegistry


def test_count_documents(tmp_path):
    """Count PDF files while ignoring unrelated files."""

    collection = tmp_path / "craft"
    collection.mkdir()

    # Create placeholder files without requiring real PDFs.
    (collection / "book1.pdf").touch()
    (collection / "book2.PDF").touch()
    (collection / "notes.txt").touch()

    settings = Settings(data_root=tmp_path)
    registry = DocumentRegistry(settings)

    assert registry.count_documents("craft") == 2


def test_empty_collection(tmp_path):
    """Return zero when a collection contains no PDFs."""

    (tmp_path / "craft").mkdir()

    settings = Settings(data_root=tmp_path)
    registry = DocumentRegistry(settings)

    assert registry.count_documents("craft") == 0


def test_missing_collection(tmp_path):
    """Reject requests for nonexistent collections."""

    settings = Settings(data_root=tmp_path)
    registry = DocumentRegistry(settings)

    with pytest.raises(NotADirectoryError):
        registry.count_documents("missing")
