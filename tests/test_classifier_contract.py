import hashlib
import json
from unittest.mock import Mock

import pytest

from src.classification.classifier import Classifier
from src.classification.taxonomy import load_taxonomy, taxonomy_fingerprint

LABELS = {"scene.01": "Scene / Purpose"}
ROWS = [(1, 1, "Original line."), (1, 2, "Second line.")]


def unit(**changes):
    """Create a synthetic model output, not a real model call."""
    return {"start": 1, "end_exclusive": 3, "kind": "passage",
            "labels": [{"id": "scene.01", "reason": "Relevant technique"}],
            "reason": "Complete passage", **changes}


def classify(collection, proposal):
    """Run one window with a controlled model response."""
    provider = Mock(return_value={"units": [proposal], "review_notes": ""})
    records, cursor = Classifier(LABELS, provider).classify_window(
        collection, "sample.pdf", "a" * 64, ROWS, 1, 3
    )
    provider.assert_called_once()
    return records[0], cursor


@pytest.mark.parametrize("collection", ["craft", "screenplays"])
def test_collection_policy(collection):
    record, cursor = classify(collection, unit())
    assert record["text"] == "Original line.\nSecond line."
    assert "summary" not in record
    assert cursor == 3
    assert record["search_text"] == "Original line. Second line."


@pytest.mark.parametrize("collection", ["craft", "screenplays"])
def test_unwanted_summary_rejected(collection):
    with pytest.raises(ValueError):
        classify(collection, unit(summary="Forbidden"))


def test_unknown_label():
    """Never accept a new taxonomy ID from a model."""
    with pytest.raises(ValueError, match="Unknown taxonomy"):
        classify("craft", unit(labels=[{"id": "new.99", "reason": "New"}]))


def test_incomplete_eof():
    """Never silently discard trailing source lines."""
    with pytest.raises(ValueError, match="EOF"):
        classify("craft", unit(end_exclusive=2))


def test_taxonomy_change_rejected(tmp_path):
    """Reject a modified or fabricated taxonomy."""
    path = tmp_path / "taxonomy.json"
    path.write_text(json.dumps({"categories": []}))
    with pytest.raises(ValueError, match="approved"):
        load_taxonomy(path)


def test_canonical_fingerprint():
    """Whitespace and dictionary key order do not change taxonomy identity."""
    assert taxonomy_fingerprint({"b": 1, "a": 2}) == taxonomy_fingerprint({"a": 2, "b": 1})
