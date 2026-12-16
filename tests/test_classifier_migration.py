from unittest.mock import Mock

from src.classification.budget import self_test
from src.classification.classifier import Classifier
from src.classification.document import classify_document
from src.classification.legacy import compare_partitions


def test_original_budget_guard():
    """Run the legacy usage-guard test suite without any real calls."""
    self_test()


def test_audit_and_checkpoint_recovery(tmp_path):
    """Both teacher and independent audit run once; completed windows resume offline."""
    answer = {"units": [{"start": 1, "end_exclusive": 3, "kind": "passage",
                        "labels": [{"id": "scene.01", "reason": "Purpose"}],
                        "reason": "Complete"}],
              "review_notes": "Verified"}
    model = Mock(return_value=answer)
    classifier = Classifier({"scene.01": "Scene / Purpose"}, model)
    rows = [(1, 1, "First."), (1, 2, "Second.")]
    first = classify_document(classifier, "craft", "sample.pdf", "a"*64, rows, tmp_path)
    second = classify_document(classifier, "craft", "sample.pdf", "a"*64, rows, tmp_path)
    assert first == second
    assert model.call_count == 2
    assert "INDEPENDENT HIGH-REASONING AUDIT" in model.call_args.args[0]
    assert compare_partitions(first, second, 2)["boundary_f1"] == 1


def test_adaptive_context_window(tmp_path):
    """An incomplete first scene expands the context rather than cutting it."""
    rows = [(page, 1, "Line.") for page in range(1, 11)]
    empty = {"units": [], "review_notes": "Incomplete boundary"}
    full = {"units": [{"start": 1, "end_exclusive": 11, "kind": "passage",
                        "labels": [{"id": "scene.01", "reason": "Purpose"}],
                        "reason": "Complete scene"}], "review_notes": ""}
    model = Mock(side_effect=[empty, empty, full, full])
    result = classify_document(Classifier({"scene.01": "Scene / Purpose"}, model),
                               "screenplays", "sample.pdf", "b"*64, rows, tmp_path)
    assert len(result) == 1
    assert model.call_count == 4
    assert "summary" not in result[0]
