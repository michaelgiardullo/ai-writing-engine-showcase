import json

import pytest

from src.extraction.cleaner import TextCleaner


def block(text, x, y, width=0.2):
    """Create a synthetic OCR block with normalized bottom-left coordinates."""
    return {"text": text, "confidence": 0.99, "bounds": [x, y, width, 0.02]}


def record(blocks):
    """Build a page record without changing the supplied OCR blocks."""
    return {"page_number": 1, "method": "ocr", "needs_review": False,
            "text": "\n".join(item["text"] for item in blocks), "ocr_blocks": blocks}


def test_paragraphs():
    """Join ordinary lines and preserve indentation boundaries."""
    blocks = [block("First line", 0.1, 0.9), block("continues.", 0.1, 0.88),
              block("Next paragraph.", 0.15, 0.86)]
    assert TextCleaner().reconstruct_paragraphs(blocks) == "First line continues.\n\nNext paragraph."


def test_apostrophe():
    """Join horizontal fragments with a duplicated apostrophe."""
    blocks = [block("The author'", 0.1, 0.9), block("'s duty.", 0.3, 0.899)]
    assert TextCleaner().reconstruct_paragraphs(blocks) == "The author's duty."
    assert blocks[0]["text"] == "The author'"


def test_margin():
    """Keep headers by default; optionally remove and record both margin blocks."""
    raw = record([block("xiv", 0.16, 0.92, 0.04), block("PREFACE", 0.73, 0.92, 0.1),
                  block("Body text.", 0.16, 0.86)])
    assert "PREFACE" in TextCleaner().clean_page(raw)["text"]
    cleaned = TextCleaner(remove_headers=True).clean_page(raw)
    assert cleaned["text"] == "Body text."
    assert cleaned["removed_margin_text"] == ["xiv", "PREFACE"]
    assert "PREFACE" in raw["text"]


def test_columns_and_single_word():
    """Retain uncertain columns and legitimate single-word text."""
    raw = record([block("1", 0.1, 0.5), block("Other", 0.8, 0.5)])
    result = TextCleaner(remove_headers=True).clean_page(raw)
    assert result["text"] == raw["text"]
    assert result["warnings"]
    assert TextCleaner(remove_headers=True).clean_page(record([block("Conflict", 0.1, 0.5)]))["text"] == "Conflict"


def test_vertical_order():
    """Never silently reorder irregular diagrams."""
    raw = record([block("First", 0.1, 0.5), block("Second", 0.1, 0.8)])
    assert TextCleaner().clean_page(raw)["text"] == raw["text"]


def test_dictionary():
    """Repair supported split words but retain known hyphenated compounds."""
    cleaner = TextCleaner(known_words={"because", "violently", "well-known", "well", "known"})
    assert cleaner.join_lines("It is be-", "cause") == "It is because"
    assert cleaner.join_lines("More vio", "lently.") == "More violently."
    assert cleaner.join_lines("A well-", "known rule") == "A well-known rule"
    assert TextCleaner().join_lines("It is be-", "cause") == "It is be-cause"


def test_verbatim():
    """Preserve screenplay characters, whitespace and line breaks byte for byte."""
    raw = record([block("INT. ROOM", 0.1, 0.8), block("    JOHN", 0.1, 0.7)])
    assert TextCleaner(style="verbatim", remove_headers=True).clean_page(raw)["text"] == raw["text"]


def test_document(tmp_path):
    """Save separate cleaned records and forbid overwriting the source or output."""
    source = tmp_path / "raw"
    source.mkdir()
    (source / "manifest.json").write_text(json.dumps({"source": "a.pdf", "total_pages": 1}))
    page = source / "page_0001.json"
    page.write_text(json.dumps(record([block("First line", 0.1, 0.9), block("continues.", 0.1, 0.88)])))
    original = page.read_bytes()
    cleaner = TextCleaner()
    output = cleaner.clean_document(source, tmp_path / "cleaned")
    assert json.loads((output / page.name).read_text())["text"] == "First line continues."
    assert page.read_bytes() == original
    with pytest.raises(ValueError):
        cleaner.clean_document(source, source)
    with pytest.raises(FileExistsError):
        cleaner.clean_document(source, output)
