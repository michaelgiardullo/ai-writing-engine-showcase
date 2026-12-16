"""Lossless cut previews and restoration of whole speeches and blocks."""
import re

from src.writer.documents import DialogueArea
from src.writer.store import WorkspaceConflict


def requests_cut(note):
    return note.severity!="strength" and bool(re.match(
        r"^(?:cut|delete|remove|omit|drop)\s+(?!(?:to|back|away|between|down|from)\b)",
        note.suggested_next_step.strip(),re.I))


def quoted_range(note, text):
    """For advice without edit data only offer clearly bounded, single-field cuts."""
    first=note.evidence[0]
    if not requests_cut(note) or len(note.evidence)>2:
        return None
    last=note.evidence[-1]
    if first.block_id!=last.block_id:
        return None
    for evidence in note.evidence:
        q=evidence.quote
        if not q.strip() or q not in text or text.find(q)!=text.rfind(q):
            return None
    start=text.index(first.quote)
    stop=text.index(last.quote)+len(last.quote)
    if len(note.evidence)==2 and text.index(last.quote)<start+len(first.quote):
        return None
    # Do not extrapolate sentence boundaries from an isolated fragment.
    if text[:start].strip() and text[:start].rstrip()[-1] not in ".!?":
        return None
    if text[stop:].strip() and text[stop:stop+1] in (".","!","?"):
        stop+=1
    if text[stop:].strip() and text[start:stop].rstrip()[-1] not in ".!?":
        return None
    return text[start:stop]


def cut_text(text,quote):
    """Remove the quote and just the redundant whitespace at the join."""
    left,_,right=text.partition(quote)
    if not left.strip() and not right.strip():
        return ""
    if not left.strip():
        return left+right.lstrip()
    if not right.strip():
        return left.rstrip()+right
    if left[-1].isspace() and right[0].isspace():
        # Prefer retaining a line break to leaving two adjacent word spaces.
        if "\n" in right[:len(right)-len(right.lstrip())]:
            left=left.rstrip()
        else:
            right=right.lstrip()
    return left+right


def remove_target(current,block,target,edit):
    # Preserve any other speakers and any existing incomplete placeholder.
    edit.removed_version=current.version
    if isinstance(block,DialogueArea) and (len(block.speeches)>1 or not block.complete):
        block.speeches.remove(target)
    else:
        current.blocks.remove(block)


def _restore_between(previous,items,item):
    """Restore only in the original gap. Never use a stale array index."""
    index=previous.index(item)
    before=previous[index-1].id if index else None
    after=previous[index+1].id if index+1<len(previous) else None
    ids=[i.id for i in items]
    pos=ids.index(before)+1 if before in ids else 0
    if (item.id in ids or (before and before not in ids) or
            (ids[pos] if pos<len(ids) else None)!=after):
        raise WorkspaceConflict("The surrounding lines changed. Restoring this cut could change their order.")
    items.insert(pos,item)


def restore_target(previous,current,edit):
    old=next((b for b in previous.blocks if b.id==edit.block_id),None)
    if not old:
        raise WorkspaceConflict("The original block is unavailable.")
    if isinstance(old,DialogueArea) and (len(old.speeches)>1 or not old.complete):
        area=next((b for b in current.blocks if b.id==old.id),None)
        speech=next((s for s in old.speeches if s.id==edit.speech_id),None)
        if not speech or not isinstance(area,DialogueArea) or area.complete!=old.complete or area.character!=old.character:
            raise WorkspaceConflict("The dialogue area changed. Your newer writing was kept.")
        _restore_between(old.speeches,area.speeches,speech)
    else:
        _restore_between(previous.blocks,current.blocks,old)
    edit.removed_version=None
