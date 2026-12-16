"""Reuse only a completed, scene-local review. Never chain minor edits indefinitely."""
from difflib import SequenceMatcher
import re

DEPTH = {"lean": 6000, "standard": 14000, "deep": None}


def small_edit(previous, current):
    """Return touched block IDs or None if the research needs to be redone."""
    # Different review protocols may search different disciplines.
    if previous.get("protocol") != current["protocol"] or previous.get("scene") != current["scene"]:
        return None
    old, new = previous["documents"][0], current["documents"][0]
    if old["scene_id"] != new["scene_id"] or len(old["blocks"]) != len(new["blocks"]):
        return None
    changed = []
    for a, b in zip(old["blocks"], new["blocks"]):
        if a == b:
            continue
        if a["type"] not in ("action", "dialogue_area") or (a | {"text":b["text"]}) != b:
            return None
        if a["type"] == "dialogue_area" and a["text"].partition("\n")[0] != b["text"].partition("\n")[0]:
            return None
        texts=[block["text"] for block in (a,b)]
        if a["type"] == "dialogue_area":
            texts=[text.partition("\n")[2] for text in texts]
        old_words,new_words=(re.findall(r"[\w’']+",text.casefold()) for text in texts)
        if max(len(old_words),len(new_words))>512:
            return None
        # Even a very short edit may reverse a decision or add a revelation.
        polarity = {"yes","no","never","not","nothing","nobody","none","always","without"}
        def signals(words):
            return [w for w in words if w in polarity or w.endswith(("n't","n’t")) or w.isnumeric()]
        if signals(old_words)!=signals(new_words):
            return None
        if SequenceMatcher(None,old_words,new_words,autojunk=False).ratio() < .70:
            return None
        changed.append(b["id"])
        if len(changed)>3:
            return None
    return changed


def usable_research(snapshot):
    refs = snapshot.get("research", [])
    return bool(refs) and all(r.get("reference_id") and r.get("passage","").strip() for r in refs) and (
        {r.get("collection") for r in refs} == {"craft","screenplays"})


def focused_documents(inputs):
    """Include one neighboring block on each side. Preserve identifiers and version."""
    doc = inputs["documents"][0]
    touched = set(inputs.get("changed_block_ids", []))
    if not touched:
        return inputs["documents"]
    blocks = doc["blocks"]
    keep = {j for i,b in enumerate(blocks) if b["id"] in touched for j in (i-1,i,i+1)}
    return [dict(doc,blocks=[b for i,b in enumerate(blocks) if i in keep])]


def prompt_source(ref):
    # The UI keeps filenames, full explanations, ranks and locations on disk.
    return {key:ref[key] for key in ("reference_id","collection","source","passage") if key in ref}
