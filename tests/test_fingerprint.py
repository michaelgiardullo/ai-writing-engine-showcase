import hashlib
from io import BytesIO

from src.config import Settings
from src.extraction.fingerprint import fingerprint
from src.registry import DocumentRegistry


def test_fingerprint_preserves_position():
    """Hash the complete stream regardless of its starting position."""
    stream = BytesIO(b"example")
    stream.seek(3)
    assert fingerprint(stream) == hashlib.sha256(b"example").hexdigest()
    assert stream.tell() == 3


def test_fingerprint_distinguishes_content():
    """Different contents produce different fingerprints in this example."""
    assert fingerprint(BytesIO(b"first")) != fingerprint(BytesIO(b"second"))


def test_duplicate_by_content(tmp_path):
    """Detect identical contents independently of the original filename."""
    collection = tmp_path / "craft"
    collection.mkdir()
    original = collection / "original.pdf"
    original.write_bytes(b"example")
    (collection / "notes.txt").write_bytes(b"other")
    registry = DocumentRegistry(Settings(data_root=tmp_path))
    assert registry.find_duplicate("craft", fingerprint(BytesIO(b"example"))) == original
    assert registry.find_duplicate("craft", fingerprint(BytesIO(b"other"))) is None


def test_duplicate_collection_scope(tmp_path):
    """Only search PDFs in the requested collection."""
    (tmp_path / "craft").mkdir()
    other = tmp_path / "screenplays"
    other.mkdir()
    (other / "example.pdf").write_bytes(b"example")
    registry = DocumentRegistry(Settings(data_root=tmp_path))
    assert registry.find_duplicate("craft", fingerprint(BytesIO(b"example"))) is None
