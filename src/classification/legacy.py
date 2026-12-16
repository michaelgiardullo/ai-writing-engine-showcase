"""Read existing V2 evidence without modifying the original corpus."""
import hashlib
import json
from pathlib import Path
from typing import Mapping

from src.classification.schemas import PassageUnit


def load_baseline(root: Path, classification_root: Path, entry: dict, queue: dict,
                  labels: Mapping[str, str]) -> tuple[list[tuple[int, int, str]], list[dict], list[dict]]:
    """Verify source identity, page coverage and all original contiguous classified records."""
    source = entry["source"]
    digest = entry["sha256"]
    if any(entry[key] != queue[key] for key in ("source", "collection", "sha256")) or queue["status"] != "complete":
        raise ValueError("Legacy source is not a completed matching document")
    pages_file = (root / entry["path"]).resolve()
    if not pages_file.is_relative_to(root.resolve()):
        raise ValueError("Unsafe legacy extraction path")
    pages = [json.loads(line) for line in pages_file.read_text(encoding="utf-8").splitlines()]
    if len(pages) != entry["pages"] or [p["page"] for p in pages] != list(range(1, entry["pages"] + 1)):
        raise ValueError("Legacy extraction page coverage mismatch")
    if any(p["source"] != source or p["source_sha256"] != digest for p in pages):
        raise ValueError("Legacy extraction identity mismatch")
    rows = [(p["page"], n, text) for p in pages for n, text in enumerate(p["text"].splitlines(), 1)]
    if queue["cursor"] != len(rows) + 1:
        raise ValueError("Legacy queue coverage mismatch")
    document = classification_root / "documents" / hashlib.sha256(source.encode()).hexdigest()[:20]
    records, execution = [], []
    cursor = 1
    while cursor <= len(rows):
        candidates = sorted((document / f"cursor-{cursor:08}").glob("run-*/validated.json"))
        if not candidates:
            raise ValueError("Missing legacy classification checkpoint")
        result = json.loads(candidates[-1].read_text(encoding="utf-8"))
        if result["source"] != source or result["cursor"] != cursor or result["policy_version"] != "v2-max8":
            raise ValueError("Legacy checkpoint identity mismatch")
        if not cursor < result["next_cursor"] <= result["visible_end"] <= len(rows) + 1:
            raise ValueError("Invalid legacy checkpoint coverage")
        for record in result["records"]:
            unit = PassageUnit.model_validate({key: record[key] for key in
                    ("start", "end_exclusive", "kind", "labels", "reason")})
            if unit.start != cursor or unit.end_exclusive > result["next_cursor"]:
                raise ValueError("Noncontiguous legacy passage")
            if any(label.id not in labels for label in unit.labels):
                raise ValueError("Unknown legacy taxonomy label")
            text = "\n".join(row[2] for row in rows[unit.start - 1:unit.end_exclusive - 1])
            if (record["source"] != source or record["collection"] != entry["collection"]
                or record["source_sha256"] != digest or record["text"] != text
                or record["text_sha256"] != hashlib.sha256(text.encode()).hexdigest()):
                raise ValueError("Legacy passage text or provenance mismatch")
            records.append(record)
            cursor = unit.end_exclusive
        if cursor != result["next_cursor"]:
            raise ValueError("Legacy checkpoint incomplete")
        execution.extend([result["teacher"], result["audit"]])
    return rows, records, execution


def compare_partitions(old: list[dict], new: list[dict], line_count: int) -> dict:
    """Compare boundary F1, line-weighted labels and unit kinds across differing partitions."""
    def boundaries(records):
        """Get internal semantic boundaries, excluding document endpoints."""
        return {record["end_exclusive"] for record in records[:-1]}
    a, b = boundaries(old), boundaries(new)
    common = len(a & b)
    boundary_f1 = 2 * common / (len(a) + len(b)) if a or b else 1.0
    i = j = covered = same_kind = 0
    jaccard_sum = retained_lines = 0
    while i < len(old) and j < len(new):
        left, right = old[i], new[j]
        overlap = min(left["end_exclusive"], right["end_exclusive"]) - max(left["start"], right["start"])
        if overlap <= 0:
            raise ValueError("Invalid partition overlap")
        covered += overlap
        if left["kind"] == right["kind"]:
            same_kind += overlap
        la = {label["id"] for label in left["labels"]}
        lb = {label["id"] for label in right["labels"]}
        if la or lb:
            retained_lines += overlap
            jaccard_sum += overlap * len(la & lb) / len(la | lb)
        if left["end_exclusive"] <= right["end_exclusive"]:
            i += 1
        if right["end_exclusive"] <= left["end_exclusive"]:
            j += 1
    if covered != line_count or i != len(old) or j != len(new):
        raise ValueError("Regression partitions do not cover the same source")
    return {"source_lines": line_count, "old_units": len(old), "new_units": len(new),
            "boundary_f1": round(boundary_f1, 4),
            "kind_agreement": round(same_kind / covered, 4),
            "label_jaccard": round(jaccard_sum / retained_lines, 4) if retained_lines else None,
            "old_review_units": sum(r["kind"] == "needs_review" for r in old),
            "new_review_units": sum(r["kind"] == "needs_review" for r in new)}
