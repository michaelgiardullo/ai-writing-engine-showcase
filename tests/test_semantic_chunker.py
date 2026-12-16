import json
from unittest.mock import Mock

import pytest

from src.chunking.semantic import SemanticChunker


def answer(*units):
    """Build a simulated model response using absolute line ranges."""
    return json.dumps({"units": [
        {"start": start, "end_exclusive": end, "kind": kind}
        for start, end, kind in units
    ]})


def test_complete_scene_across_pages():
    """Preserve a complete scene spanning two physical pages, including indentation."""
    pages = [{"page_number": 1, "text": "INT. ROOM\n    JOHN"},
             {"page_number": 2, "text": "Hello.\n\n"}]
    model = Mock(return_value=answer((1, 6, "passage")))
    chunks = SemanticChunker(model, "Preserve complete scenes").chunk_pages(pages)
    assert len(chunks) == 1
    assert chunks[0]["text"] == "INT. ROOM\n    JOHN\nHello.\n\n"
    assert chunks[0]["start_page"] == 1 and chunks[0]["end_page"] == 2


def test_expand_window():
    """Expand an unfinished context window rather than cut a semantic unit."""
    pages = [{"page_number": 1, "text": "abc\nxyz"}]
    model = Mock(side_effect=[answer(), answer((1, 3, "passage"))])
    chunks = SemanticChunker(model, "Complete passages", 4, 8).chunk_pages(pages)
    assert chunks[0]["text"] == "abc\nxyz"
    assert model.call_count == 2


def test_non_content_retained():
    """Preserve all excluded or uncertain text for review instead of deleting it."""
    pages = [{"page_number": 1, "text": "Title\nLesson"}]
    model = Mock(return_value=answer((1, 2, "non_content"), (2, 3, "passage")))
    chunks = SemanticChunker(model, "Complete lessons").chunk_pages(pages)
    assert [chunk["kind"] for chunk in chunks] == ["non_content", "passage"]
    assert "\n".join(chunk["text"] for chunk in chunks) == pages[0]["text"]


@pytest.mark.parametrize("response", [
    answer((2, 3, "passage")),
    answer((1, 4, "passage")),
    answer((1, 2, "passage")),
    answer((1, 2, "passage"), (1, 3, "passage")),
    answer((1, 3, "invented")),
    "not JSON"
])
def test_invalid_model_ranges(response):
    """Reject gaps, overflows, incomplete EOF, overlaps, invalid kinds and invalid JSON."""
    model = Mock(return_value=response)
    with pytest.raises(ValueError):
        SemanticChunker(model, "Complete passages").chunk_pages(
            [{"page_number": 1, "text": "first\nsecond"}]
        )


def test_no_safe_boundary():
    """Stop for manual review when context cannot hold a complete passage."""
    model = Mock(return_value=answer())
    with pytest.raises(ValueError, match="No complete semantic unit"):
        SemanticChunker(model, "Complete passages", 3, 3).chunk_pages(
            [{"page_number": 1, "text": "aa\nbb"}]
        )


def test_document_output(tmp_path):
    """Write JSONL with source provenance, refusing to overwrite existing data."""
    raw = tmp_path / "raw"
    raw.mkdir()
    (raw / "manifest.json").write_text(json.dumps({"source": "sample.pdf", "total_pages": 1}))
    page = raw / "page_0001.json"
    page.write_text(json.dumps({"page_number": 1, "text": "Lesson"}))
    output = tmp_path / "chunks.jsonl"
    chunker = SemanticChunker(Mock(return_value=answer((1, 2, "passage"))), "Lessons")
    chunker.chunk_document(raw, output)
    assert json.loads(output.read_text())["source"] == "sample.pdf"
    assert json.loads(output.read_text())["text"] == "Lesson"
    with pytest.raises(FileExistsError):
        chunker.chunk_document(raw, output)


def test_missing_pages(tmp_path):
    """Refuse to chunk a document with missing page checkpoints."""
    (tmp_path / "manifest.json").write_text(json.dumps({"source": "a.pdf", "total_pages": 2}))
    chunker = SemanticChunker(Mock(), "Lessons")
    with pytest.raises(ValueError, match="Incomplete"):
        chunker.chunk_document(tmp_path, tmp_path.parent / "chunks.jsonl")
    chunker.model.assert_not_called()
