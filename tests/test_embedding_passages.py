import pytest
from src.embedding.passages import explanation_text

@pytest.mark.parametrize("collection", ["craft", "screenplays"])
def test_explanations_only(collection):
    record = {"collection": collection, "kind": "passage", "reason": "Overall reason",
              "labels": [{"id": "scene.01", "reason": "Specific reason"}],
              "text": "Raw passage", "summary": "Archived summary"}
    assert explanation_text(record) == "Overall reason\nSpecific reason"

def test_excluded_passage():
    with pytest.raises(ValueError):
        explanation_text({"kind": "exclude"})
