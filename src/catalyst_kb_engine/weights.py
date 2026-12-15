"""A knowledge base's search weights (`eng-SEARCH-000004`; KBM `kbm-MODEL-000003`): the entity types whose passages a
search ranks lower, each with a weight from 0 to 1. The knowledge base names them in its `Search weights` field, for
example `FR 0.7, STEP 0.7, TEST 0.7`; the engine names no module's types itself (law L9). A build records them in its
manifest (`search.weights`) and every search of it uses them; a type they do not name weighs 1."""

from __future__ import annotations

import math
import re
from typing import Any

from catalyst_kb_engine.build.folders import BuildError

_PREFIX = re.compile(r"[A-Z][A-Z0-9]*")
"""An entity type's prefix, as in its IDs (`FR`, `STEP`, `KSOURCE`): a rule's lowercase prefix is no entity type."""
_ENTITY = re.compile(r"([A-Z][A-Z0-9]*)-\d")
"""The type prefix at the start of an entity ID (`FR-000012-Ab3xR9pQ` is an `FR`)."""


def parse(text: str | None) -> dict[str, float]:
    """`<PREFIX> <weight>` pairs, comma-separated, as a type-to-weight mapping; empty text means none. A malformed
    value is refused, naming the pair, so a build is never made with weights other than those meant."""
    weights: dict[str, float] = {}
    for pair in (text or "").split(","):
        if not pair.strip():
            continue
        words = pair.split()
        if len(words) != 2 or not _PREFIX.fullmatch(words[0]):
            raise BuildError(f"search weights: `{pair.strip()}` is not `<PREFIX> <weight>`, e.g. `FR 0.7`")
        prefix, value = words
        if prefix in weights:
            raise BuildError(f"search weights: `{prefix}` is named twice")
        weights[prefix] = _weight(value, prefix)
    return weights


def from_manifest(manifest: dict[str, Any]) -> dict[str, float]:
    """The weights a build records (`search.weights`), checked as when it was built; none for an older build."""
    recorded = (manifest.get("search") or {}).get("weights") or {}
    if not isinstance(recorded, dict):
        raise BuildError("the build's manifest records `search.weights` as something other than a mapping")
    weights = {}
    for prefix, value in recorded.items():
        if not _PREFIX.fullmatch(str(prefix)):
            raise BuildError(f"the build's manifest weighs `{prefix}`, which is no entity type's prefix")
        weights[str(prefix)] = _weight(str(value), str(prefix))
    return weights


def entity_type(entity: str | None) -> str | None:
    """An entity ID's type prefix, or None for a rule, a domain or a document that is no entity."""
    match = _ENTITY.match(entity or "")
    return match.group(1) if match else None


def _weight(value: str, prefix: str) -> float:
    try:
        weight = float(value)
    except ValueError:
        raise BuildError(f"search weights: `{prefix}`'s weight `{value}` is not a number") from None
    if not (math.isfinite(weight) and 0.0 <= weight <= 1.0):
        raise BuildError(f"search weights: `{prefix}`'s weight {value} is not from 0 to 1")
    return weight
