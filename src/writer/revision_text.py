"""Loss-aware plain text revision format. No model calls.

Blank lines separate screenplay elements. @NAME forces a cue; registered uppercase
cues also work. [[AREA N]] keeps an existing conversation's private metadata.
A leading backslash escapes a literal line, including blank lines inside a speech.
The author can move, add, rewrite and remove elements; originals remain archived.
"""
from collections import defaultdict, deque
import re
from uuid import uuid4

from pydantic import Field
from src.writer.documents import (
    DocumentInput, DocumentRecord, DialogueArea, Speech, TextBlock,
    DIALOGUE_MARKER, MAX_DOCUMENT_CHARACTERS, _HEADING, _TRANSITION, _validate_blocks,
)
from src.writer.store import WorkspaceConflict

AREA = re.compile(r"^\[\[AREA ([1-9][0-9]*)\]\]$")
PAREN = re.compile(r"^\(.*\)$")
CUE_EXT = re.compile(r"\s+\([A-Z. /'-]+\)$")


class RevisionSave(DocumentInput):
    expected_version: int = Field(ge=1, strict=True)
    text: str = Field(max_length=MAX_DOCUMENT_CHARACTERS * 2)
    allow_remove_noted_areas: bool = False


class RevisionView(DocumentInput):
    version: int
    text: str


class RevisionSaved(DocumentInput):
    document: DocumentRecord
    text: str


def lf(value):
    return value.replace("\r\n", "\n").replace("\r", "\n")


def escape_lines(value, *, body=False):
    """Protect literal blank lines and reserved syntax in existing author text."""
    lines = lf(value).split("\n")
    output = []
    for index, line in enumerate(lines):
        if (not line.strip() or line.startswith("\\")
                or (index == 0 and (line.lstrip().startswith(("@", "!", "[[AREA")) or line.strip() == "******"))
                or (body and index == 0 and PAREN.fullmatch(line.strip()))):
            line = "\\" + line
        output.append(line)
    return "\n".join(output)


def unescape_lines(lines):
    return "\n".join(line[1:] if line.startswith("\\") else line for line in lines)


def text_paragraph(block):
    value = escape_lines(block.text)
    # An explicit action prefix prevents an uppercase cast name or a
    # heading-looking action paragraph from being misclassified.
    if block.type == "action":
        first = value.split("\n", 1)[0]
        if first.startswith("\\") or _HEADING.match(first) or _TRANSITION.fullmatch(first.strip()) or (
            "\n" in value and first.strip() == first.strip().upper() and any(c.isalpha() for c in first)
        ):
            return "!" + value
    return value


def speech_paragraph(speech):
    lines = ["@" + speech.character]
    if speech.parenthetical:
        p = lf(speech.parenthetical)
        # Multi-line parentheticals are legal in older records. Preserve them
        # using the existing exact paragraph map and escaped internal lines.
        p = p if p.strip().startswith("(") and p.strip().endswith(")") else "(" + p + ")"
        p = p.replace("\\", "\\\\").replace("\n", "\\n")
        lines.append(p)
    lines.append(escape_lines(speech.text, body=True))
    return "\n".join(lines)


def revision_text(blocks):
    paragraphs = []
    count = 0
    for block in blocks:
        if isinstance(block, TextBlock):
            paragraphs.append(text_paragraph(block))
        else:
            count += 1
            paragraphs.append(f"[[AREA {count}]]")
            paragraphs.extend(speech_paragraph(speech) for speech in block.speeches)
            if not block.complete:
                paragraphs.append(DIALOGUE_MARKER)
    return "\n\n".join(paragraphs)


def parse_revision(text, old_blocks, cast=(), *, allow_remove_noted_areas=False):
    """Parse explicit author edits, preserving exact unchanged objects and notes.

    The editable text is canonicalized only for the revision editor; the actual
    screenplay is rendered from validated structured blocks. A rejected parse
    never reaches persistence.
    """
    text = lf(text)
    if text == revision_text(old_blocks):
        return [b.model_copy(deep=True) for b in old_blocks]
    if not text.strip():
        raise WorkspaceConflict("A revision cannot be empty. Keep at least a scene heading or action.")
    old_areas = [b for b in old_blocks if isinstance(b, DialogueArea)]
    old_text = defaultdict(deque)
    old_speech = defaultdict(deque)
    names = {str(name).strip().upper() for name in cast if str(name).strip()}
    for block in old_blocks:
        if isinstance(block, TextBlock):
            old_text[text_paragraph(block)].append(block)
        else:
            for speech in block.speeches:
                old_speech[speech_paragraph(speech)].append(speech)
                names.add(speech.character.strip().upper())
    blocks = []
    used_areas = set()
    current = None
    incomplete = False

    def flush():
        nonlocal current, incomplete
        if current is None:
            return
        if not current.speeches and not incomplete:
            raise WorkspaceConflict("An AREA marker needs dialogue or the six-star placeholder. Remove the marker too if deleting that conversation.")
        current.complete = bool(current.speeches) and not incomplete
        blocks.append(current)
        current = None
        incomplete = False

    def ensure_area():
        nonlocal current
        if current is None:
            current = DialogueArea(id=str(uuid4()))
        return current

    # Escaped blank lines remain nonblank paragraphs. Ignore empty formatting
    # separators, but do not strip meaningful spaces from dialogue body text.
    paragraphs = [p for p in re.split(r"\n[ \t]*\n+", text.strip("\n")) if p.strip()]
    for index, paragraph in enumerate(paragraphs, 1):
        lines = paragraph.split("\n")
        first = lines[0].strip()
        area = AREA.fullmatch(first) if len(lines) == 1 else None
        if area:
            flush()
            number = int(area.group(1))
            if number > len(old_areas) or number in used_areas:
                raise WorkspaceConflict(f"Paragraph {index}: unknown or duplicated AREA marker. Use each existing marker only once.")
            used_areas.add(number)
            original = old_areas[number - 1]
            current = DialogueArea(id=original.id, purpose=original.purpose)
            continue
        if first.startswith("[[AREA") and not first.startswith("\\"):
            raise WorkspaceConflict(f"Paragraph {index}: malformed AREA marker. Leave a blank line after it.")
        if paragraph.strip() == DIALOGUE_MARKER or paragraph.strip() == "[INSERT DIALOGUE HERE]":
            if incomplete:
                flush()
            ensure_area()
            incomplete = True
            continue
        if first == "******" or first == "INSERT DIALOGUE HERE":
            raise WorkspaceConflict(f"Paragraph {index}: incomplete dialogue placeholder. Use all three lines or remove it.")
        # Exact action matches win before cue detection. Exact speeches are
        # restored with original IDs, spelling, whitespace and parentheticals.
        if old_text[paragraph]:
            flush()
            blocks.append(old_text[paragraph].popleft().model_copy(deep=True))
            continue
        if old_speech[paragraph]:
            if incomplete:
                flush()
            ensure_area().speeches.append(old_speech[paragraph].popleft().model_copy(deep=True))
            continue
        forced_cue = first.startswith("@")
        forced_action = first.startswith("!")
        normalized = CUE_EXT.sub("",first.upper()).strip()
        known_cue = first == first.upper() and (first in names or normalized in names)
        if forced_cue or (known_cue and len(lines) > 1 and not forced_action):
            if incomplete:
                flush()
            character = lines[0].strip()[1:].strip() if forced_cue else lines[0].strip()
            tail = lines[1:]
            parenthetical = ""
            if tail and PAREN.fullmatch(tail[0].strip()) and not tail[0].startswith("\\"):
                raw_parenthetical = tail.pop(0)
                parenthetical = re.sub(r"\\([\\n])", lambda m: "\n" if m.group(1) == "n" else "\\", raw_parenthetical)
            body = unescape_lines(tail)
            if not character or not body.strip():
                raise WorkspaceConflict(f"Paragraph {index}: a character cue needs spoken words on the next line.")
            ensure_area().speeches.append(Speech(id=str(uuid4()), character=character, text=body, parenthetical=parenthetical))
            continue
        flush()
        if forced_action:
            lines[0] = lines[0][1:]
        value = unescape_lines(lines)
        if not value.strip():
            raise WorkspaceConflict(f"Paragraph {index}: empty screenplay element.")
        if not forced_action and _HEADING.match(value.strip()):
            if "\n" in value:
                raise WorkspaceConflict(f"Paragraph {index}: leave a blank line after the scene heading.")
            kind = "scene_heading"
        elif not forced_action and _TRANSITION.fullmatch(value.strip()):
            kind = "transition"
        else:
            kind = "action"
        blocks.append(TextBlock(id=str(uuid4()), type=kind, text=value))
    flush()
    omitted = [i for i,b in enumerate(old_areas,1) if i not in used_areas and b.purpose]
    if omitted and not allow_remove_noted_areas:
        raise WorkspaceConflict("Removing an AREA marker would also remove its private conversation note. Keep the marker or explicitly allow removal of those notes before saving.")
    try:
        _validate_blocks(blocks)
    except ValueError as error:
        raise WorkspaceConflict(str(error)) from error
    return blocks
