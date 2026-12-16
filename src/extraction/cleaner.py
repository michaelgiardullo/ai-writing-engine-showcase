import json
import re

from pathlib import Path
from statistics import median

from src.extraction.validator import ExtractionValidator


class TextCleaner:
    """Reconstruct prose conservatively; preserve verbatim text for other styles."""

    def __init__(self, style: str = "prose", paragraph_gap: float = 1.5,
                 indentation: float = 0.025, remove_headers: bool = False,
                 known_words: set[str] | None = None) -> None:
        """Configure layout heuristics and optional dictionary-based word repair."""
        if style not in ("prose", "verbatim"):
            raise ValueError(f"Invalid document style: {style}")
        if paragraph_gap <= 1 or indentation <= 0:
            raise ValueError("Invalid paragraph settings")
        self.style = style
        self.paragraph_gap = paragraph_gap
        self.indentation = indentation
        self.remove_headers = remove_headers
        self.known_words = {word.casefold() for word in (known_words or set())}

    def is_margin_pair(self, first: dict, second: dict) -> bool:
        """Identify a likely running header and page number at the page edge."""
        first_y = first["bounds"][1] + first["bounds"][3] / 2
        second_y = second["bounds"][1] + second["bounds"][3] / 2
        if not (min(first_y, second_y) >= 0.88 or max(first_y, second_y) <= 0.12):
            return False
        pattern = r"(?:[0-9]{1,5}|[ivxlcdm]{1,8})"
        first_number = bool(re.fullmatch(pattern, first["text"].strip(), re.I))
        second_number = bool(re.fullmatch(pattern, second["text"].strip(), re.I))
        return first_number != second_number  # Exactly one block resembles a number

    def group_lines(self, blocks: list[dict]) -> list[dict]:
        """Combine adjacent fragments on the same physical line without reordering."""
        if not blocks:
            return []
        height = median(block["bounds"][3] for block in blocks)
        if height <= 0:
            raise ValueError("Invalid OCR block height")
        lines = []
        for block in blocks:
            if not lines:
                lines.append(block.copy())
                continue
            previous = lines[-1]
            px, py, pw, ph = previous["bounds"]
            x, y, w, h = block["bounds"]
            distance = (py + ph / 2) - (y + h / 2)
            if abs(distance) <= height / 2:
                gap = x - (px + pw)  # Space between the right and left edges
                margin = self.is_margin_pair(previous, block) and gap > 0.06
                if x <= px or gap < -height or (gap > 0.06 and not margin):
                    raise ValueError("Uncertain horizontal reading order")
                left, right = previous["text"], block["text"]
                if margin:
                    text = left + "    " + right
                elif left.endswith("'") and right.startswith("'"):
                    text = left + right[1:]  # Collapse duplicated OCR apostrophe
                else:
                    text = left + " " + right
                bottom = min(py, y)
                top = max(py + ph, y + h)
                end = max(px + pw, x + w)
                lines[-1] = {
                    **previous, "text": text, "margin_line": margin,
                    "bounds": [px, bottom, end - px, top - bottom]
                }
            elif distance < 0:
                raise ValueError("Uncertain vertical reading order")
            else:
                lines.append(block.copy())
        return lines

    def filter_margins(self, blocks: list[dict]) -> tuple[list[dict], list[str]]:
        """Return a copy without strongly identifiable margin pairs, plus an audit list."""
        if not blocks or not self.remove_headers:
            return list(blocks), []
        height = median(block["bounds"][3] for block in blocks)
        removed = set()
        for index in range(len(blocks) - 1):
            first, second = blocks[index:index + 2]
            x, y, w, h = first["bounds"]
            nx, ny, _, nh = second["bounds"]
            same_line = abs((y + h / 2) - (ny + nh / 2)) <= height / 2
            # Only remove a wide, aligned pair, not ordinary single-word lines.
            if same_line and nx - (x + w) > 0.15 and self.is_margin_pair(first, second):
                removed.update((index, index + 1))
        return (
            [block for index, block in enumerate(blocks) if index not in removed],
            [blocks[index]["text"] for index in sorted(removed)]
        )

    def join_lines(self, left: str, right: str) -> str:
        """Join line breaks; repair ambiguous split words only with a supplied lexicon."""
        match = re.search(r"([A-Za-z]+)(-?)$", left)
        next_word = re.match(r"[A-Za-z]+", right)
        if match and next_word:
            first, hyphen = match.groups()
            second = next_word.group()
            joined = (first + second).casefold()
            spaced_known = first.casefold() in self.known_words and second.casefold() in self.known_words
            compound = (first + "-" + second).casefold()
            # Never remove a genuine known compound or join two known standalone words.
            if joined in self.known_words and compound not in self.known_words and not spaced_known:
                return left[:-1] + right if hyphen else left + right
        if left.endswith("-"):
            return left + right  # Preserve a possibly meaningful original hyphen
        return left + " " + right

    def reconstruct_paragraphs(self, blocks: list[dict]) -> str:
        """Join physical lines into paragraphs while preserving uppercase headings."""
        lines = self.group_lines(blocks)
        if not lines:
            return ""
        height = median(line["bounds"][3] for line in lines)
        if height <= 0:
            raise ValueError("Invalid OCR block height")
        paragraphs = []
        current = lines[0]["text"]
        for index in range(1, len(lines)):
            previous, line = lines[index - 1], lines[index]
            px, py, _, ph = previous["bounds"]
            x, y, _, h = line["bounds"]
            distance = (py + ph / 2) - (y + h / 2)
            if distance <= height / 2:
                raise ValueError("Uncertain vertical reading order")
            text = line["text"]
            heading = (previous["text"].isupper() or text.isupper()
                       or previous.get("margin_line", False) or line.get("margin_line", False))
            if distance > height * self.paragraph_gap or x - px > self.indentation or heading:
                paragraphs.append(current)
                current = text
            else:
                current = self.join_lines(current, text)
        paragraphs.append(current)
        return "\n\n".join(paragraphs)

    def clean_page(self, record: dict) -> dict:
        """Create a cleaned record; retain raw text whenever layout is uncertain."""
        raw = record["text"]
        result = {"page_number": record["page_number"], "style": self.style,
                  "text": raw, "warnings": [], "removed_margin_text": []}
        if self.style == "verbatim" or not raw.strip() or record["method"] != "ocr":
            return result
        blocks = record.get("ocr_blocks", [])
        if not blocks:
            return result
        try:
            if "\n".join(block["text"] for block in blocks) != raw:
                raise ValueError("OCR blocks do not match extracted text")
            filtered, removed = self.filter_margins(blocks)
            if not filtered:
                raise ValueError("Margin filtering would remove the entire page")
            result["text"] = self.reconstruct_paragraphs(filtered)
            result["removed_margin_text"] = removed
        except (ValueError, KeyError, TypeError, IndexError) as error:
            result["warnings"].append(f"Paragraph reconstruction uncertain: {error}")
        return result

    def clean_document(self, source: str | Path, output: str | Path) -> Path:
        """Validate and save cleaned copies in a new directory, never replacing raw files."""
        source, output = Path(source).resolve(), Path(output).resolve()
        if source == output or source in output.parents or output in source.parents:
            raise ValueError("Output must be separate from raw extraction")
        report = ExtractionValidator().validate_document(source)
        if not report["complete"]:
            raise ValueError("Source extraction is incomplete")
        output.mkdir(parents=True, exist_ok=False)
        for number in range(1, report["expected_pages"] + 1):
            name = f"page_{number:04d}.json"
            raw = json.loads((source / name).read_text(encoding="utf-8"))
            cleaned = self.clean_page(raw)
            (output / name).write_text(json.dumps(cleaned, ensure_ascii=False, indent=2), encoding="utf-8")
        # Completion marker is only written after every page has been saved.
        manifest = {"source": report["source"], "total_pages": report["expected_pages"],
                    "style": self.style, "paragraph_gap": self.paragraph_gap,
                    "indentation": self.indentation, "remove_headers": self.remove_headers,
                    "dictionary_repair": bool(self.known_words)}
        (output / "cleaning_manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        return output
