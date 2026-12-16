"""Keep each writing run's real inputs and bounded research evidence identifiable."""
from copy import deepcopy
from hashlib import sha256
import json

from src.writer.research import MAX_RESEARCH_WORDS, MAX_RESEARCH_REFERENCES
from src.writer.research_audit import ResearchAuditContractError

MAX_ACTIVE_REFERENCES = MAX_RESEARCH_REFERENCES


def identified_references(references):
    """Give old saved excerpts local identities without inventing corpus provenance."""
    result = []
    for raw in references or []:
        reference = deepcopy(raw)
        if not reference.get("reference_id"):
            identity = json.dumps({key: reference.get(key) for key in ("source", "passage")},
                                  ensure_ascii=False, sort_keys=True)
            reference["reference_id"] = "legacy:" + sha256(identity.encode()).hexdigest()
            reference["provenance_status"] = "Only the source name and selected passage were saved."
        result.append(reference)
    return result


def reference_words(references):
    return sum(len(reference.get("passage", "").split()) for reference in references)


def merge_references(existing, additions, drop_reference_ids):
    """Preserve retained passages verbatim; report every addition not admitted.

    The Director explicitly chooses removals. Whole passages that do not fit are
    recorded as excluded, never silently truncated or substituted for old ones.
    """
    existing = identified_references(existing)
    additions = identified_references(additions)
    known = {reference["reference_id"] for reference in existing}
    drops = set(drop_reference_ids)
    if drops - known:
        raise ResearchAuditContractError("Research request drops an unknown reference")
    active = [reference for reference in existing if reference["reference_id"] not in drops]
    if len(active) > MAX_ACTIVE_REFERENCES or reference_words(active) > MAX_RESEARCH_WORDS:
        raise ResearchAuditContractError("Retained research exceeds the active evidence budget")
    ids = {reference["reference_id"] for reference in active}
    excluded = []
    for reference in additions:
        reason = None
        identity = reference["reference_id"]
        if identity in drops:
            reason = "The Director explicitly removed this reference."
        elif identity in ids:
            old = next(item for item in active if item["reference_id"] == identity)
            if old.get("passage") != reference.get("passage"):
                raise ResearchAuditContractError("A corpus reference changed its original passage")
            reason = "Already present in the retained research."
        elif len(active) >= MAX_ACTIVE_REFERENCES:
            reason = "The active reference count limit was reached."
        elif reference_words(active) + len(reference.get("passage", "").split()) > MAX_RESEARCH_WORDS:
            reason = "The whole passage would exceed the active research word budget."
        if reason:
            excluded.append({"reference_id": identity, "reason": reason})
        else:
            active.append(reference)
            ids.add(identity)
    return active, excluded
