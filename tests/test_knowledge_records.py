import pytest
from src.knowledge.records import KnowledgePassage, digest

TAXONOMY = {"scene.01": "Scene purpose"}


def sample(collection="craft"):
    return {"collection": collection, "source": "test.pdf", "source_sha256": "a"*64,
            "start": 1, "end_exclusive": 3, "start_page_line": [1, 1],
            "end_exclusive_page_line": None, "text": "Exact source\nSecond line",
            "text_sha256": digest("Exact source\nSecond line"), "reason": "Scene reasoning",
            "labels": [{"id": "scene.01", "reason": "Technique reasoning"}],
            "kind": "passage", "summary": "DO NOT IMPORT", "search_text": "DO NOT IMPORT"}


@pytest.mark.parametrize("collection", ["craft", "screenplays"])
def test_verbatim_and_explanation_only(collection):
    original = sample(collection)
    passage = KnowledgePassage.from_classified(original, TAXONOMY)
    assert passage.text == original["text"]
    assert "summary" not in passage.model_dump()
    assert "search_text" not in passage.model_dump()
    assert passage.embedding_text == "Scene reasoning\nTechnique reasoning"
    assert passage.passage_id == KnowledgePassage.from_classified(
        {**original, "summary": "Changed archived summary"}, TAXONOMY).passage_id


def test_integrity():
    with pytest.raises(ValueError, match="hash mismatch"):
        KnowledgePassage.from_classified({**sample(), "text": "Changed"}, TAXONOMY)
    with pytest.raises(ValueError, match="Unknown taxonomy"):
        KnowledgePassage.from_classified(sample(), {})
    with pytest.raises(ValueError, match="Only retained"):
        KnowledgePassage.from_classified({**sample(), "kind": "exclude"}, TAXONOMY)
