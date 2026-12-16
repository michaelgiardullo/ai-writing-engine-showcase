import hashlib
import json
from pathlib import Path
from types import MappingProxyType
from typing import Mapping

# Canonical fingerprint of the bundled, original showcase taxonomy.
TAXONOMY_PATH = Path(__file__).with_name("showcase_taxonomy.json")
APPROVED_TAXONOMY_SHA256 = "19517a1b2d1bba9fc197a452251c8af175ed8f20d010b53f27c1dea835baacc5"


def taxonomy_fingerprint(data: dict) -> str:
    """Fingerprint content independently of whitespace and JSON key order."""
    canonical = json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def load_taxonomy(path: Path = TAXONOMY_PATH) -> Mapping[str, str]:
    """Load only the approved taxonomy and expose immutable leaf IDs."""
    data = json.loads(path.read_text(encoding="utf-8"))
    if taxonomy_fingerprint(data) != APPROVED_TAXONOMY_SHA256:
        raise ValueError("Taxonomy differs from the approved version; classification blocked")

    # Preserve the exact ID construction used by the legacy classifier.
    categories = data["categories"]
    labels = {
        f"{category['id']}.{index:02}": f"{category['label']} / {subcategory}"
        for category in categories
        for index, subcategory in enumerate(category["subcategories"], 1)
    }
    if len(categories) != 16 or len(labels) != 120:
        raise ValueError("Approved taxonomy structure is invalid")
    return MappingProxyType(labels)
