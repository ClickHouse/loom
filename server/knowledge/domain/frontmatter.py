"""What a document's YAML frontmatter declares to Loom.

The anchor keys other tools already write (`paths`, `globs`, `applyTo`,
`fileMatchPattern`, `covers`), the link keys, the `loom-*` switches, and every other
top-level scalar as a property. A frontmatter is read with the hardened loader
(`server.core.yaml_shape`); one it refuses yields a `fault` and nothing else, and the
write that holds it is stored anyway.

Pure: no I/O, no cache (tenant text never outlives the request).
"""

from __future__ import annotations

import math
import types
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any

from server.core.yaml_shape import (
    FRONTMATTER_BYTES_MAX,
    YamlLoadError,
    YamlShapeError,
    load_mapping,
)
from server.knowledge.domain.section_split import frontmatter_block

ANCHOR_KEYS: tuple[str, ...] = ("paths", "globs", "applyTo", "fileMatchPattern", "covers")
LINK_KEYS: tuple[str, ...] = ("replaces", "supersedes")
LOOM_KEYS: tuple[str, ...] = ("loom-repo", "loom-auto-anchors", "loom-check")
PROPERTIES_MAX = 32  # not a setting: a property filter reads a bounded map
PROPERTY_KEY_CHARS_MAX = 64  # not a setting: a property filter reads a bounded map
PROPERTY_VALUE_CHARS_MAX = 256  # not a setting: a property filter reads a bounded map
PROPERTY_FILTERS_MAX = 4  # not a setting: the pairs one list matches, each a map lookup
TOO_LARGE = f"the frontmatter is over {FRONTMATTER_BYTES_MAX:,} bytes"


@dataclass(frozen=True)
class Frontmatter:
    found: bool
    body_offset: int  # where the body starts in the stored text
    anchors: tuple[tuple[str, tuple[str, ...]], ...] = ()  # (key, entries), in YAML order
    # ("replaces" | "supersedes", address as written; '' for an entry that is no scalar)
    links: tuple[tuple[str, str], ...] = ()
    repo: str = ""  # loom-repo; '' unset
    auto_anchors: bool | None = None  # loom-auto-anchors
    check: bool | None = None  # loom-check
    properties: Mapping[str, str] = field(default_factory=lambda: types.MappingProxyType({}))
    skipped: tuple[str, ...] = ()  # "key: why" for each property left out
    fault: str = ""  # '' or why the frontmatter was not read; then all else is empty
    fault_line: int = 0  # 0-based YAML line of the fault
    # (key, reason): reason is not_a_string, not_a_list or not_a_boolean
    bad_entries: tuple[tuple[str, str], ...] = ()


NO_FRONTMATTER = Frontmatter(found=False, body_offset=0)


def property_text(value: Any) -> str | None:
    """A scalar's served text: a str as is, a bool `true`/`false`, a number as its
    shortest repr without an exponent, a date or a datetime in ISO 8601; None for a
    list, a mapping or null."""
    if isinstance(value, str):
        return value
    if isinstance(value, bool):  # before int: a bool is an int
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            return str(value)
        # From the shortest repr, not format(value, "f"), which rounds to six decimals.
        return format(Decimal(repr(value)).normalize(), "f")
    if isinstance(value, date):  # a datetime is a date
        return value.isoformat()
    return None


def _split_commas(text: str) -> list[str]:
    """`text` split on the commas outside braces: `src/{a,b}/**, docs/x` is two entries."""
    parts: list[str] = []
    depth = start = 0
    for i, ch in enumerate(text):
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth = max(depth - 1, 0)
        elif ch == "," and depth == 0:
            parts.append(text[start:i])
            start = i + 1
    parts.append(text[start:])
    return parts


def entries(value: Any) -> tuple[tuple[str, ...], str]:
    """(entries, fault): an anchor key's entries, from a list of strings or one
    comma-separated string, each stripped and the empty ones dropped; fault '' or
    `not_a_list` / `not_a_string` (a list item that is no string; the strings are kept)."""
    if isinstance(value, str):
        return tuple(p.strip() for p in _split_commas(value) if p.strip()), ""
    if isinstance(value, list):
        kept = tuple(v.strip() for v in value if isinstance(v, str) and v.strip())
        fault = "" if all(isinstance(v, str) for v in value) else "not_a_string"
        return kept, fault
    return (), "not_a_list"


def link_entries(value: Any) -> tuple[str, ...]:
    """A link key's entries: one comma-separated string's parts, or a list's items, each
    stripped. A scalar item is its served text; any other item is '' (not an address);
    a key with no value names none."""
    if value is None:
        return ()
    if isinstance(value, str):
        return tuple(p.strip() for p in _split_commas(value) if p.strip())
    items = value if isinstance(value, list) else [value]
    return tuple((property_text(v) or "").strip() for v in items)


class _Reading:
    """What `read_frontmatter` gathers while it walks the keys in YAML order."""

    def __init__(self) -> None:
        self.anchors: list[tuple[str, tuple[str, ...]]] = []
        self.links: list[tuple[str, str]] = []
        self.repo = ""
        self.switches: dict[str, bool] = {}
        self.properties: dict[str, str] = {}
        self.skipped: list[str] = []
        self.bad: list[tuple[str, str]] = []

    def take(self, key: str, value: Any) -> None:
        if key in ANCHOR_KEYS:
            found, fault = entries(value)
            self.anchors.append((key, found))
            if fault:
                self.bad.append((key, fault))
        elif key in LINK_KEYS:
            self.links.extend((key, entry) for entry in link_entries(value))
        elif key == "loom-repo":
            if isinstance(value, str):
                self.repo = value.strip()
            else:
                self.bad.append((key, "not_a_string"))
        elif key in LOOM_KEYS:
            if isinstance(value, bool):
                self.switches[key] = value
            else:
                self.bad.append((key, "not_a_boolean"))
        else:
            self.property(key, value)

    def property(self, key: str, value: Any) -> None:
        text = property_text(value)
        if text is None:
            self.skipped.append(f"{key}: not a single value")
        elif len(key) > PROPERTY_KEY_CHARS_MAX:
            self.skipped.append(
                f"{key[:PROPERTY_KEY_CHARS_MAX]}…: key over {PROPERTY_KEY_CHARS_MAX} characters"
            )
        elif len(text) > PROPERTY_VALUE_CHARS_MAX:
            self.skipped.append(f"{key}: value over {PROPERTY_VALUE_CHARS_MAX} characters")
        elif len(self.properties) >= PROPERTIES_MAX:
            self.skipped.append(f"{key}: more than {PROPERTIES_MAX} properties")
        else:
            self.properties[key] = text


def read_frontmatter(text: str) -> Frontmatter:
    """What the frontmatter at the start of `text` declares; NO_FRONTMATTER when it has
    none. A frontmatter over the byte bound or refused by the loader yields only its
    `fault` and `fault_line`."""
    yaml_start, yaml_end, body_start = frontmatter_block(text)
    if not body_start:
        return NO_FRONTMATTER
    block = text[yaml_start:yaml_end]
    if len(block.encode("utf-8")) > FRONTMATTER_BYTES_MAX:
        return Frontmatter(found=True, body_offset=body_start, fault=TOO_LARGE)
    if not block.strip():
        return Frontmatter(found=True, body_offset=body_start)
    try:
        root, data = load_mapping(block)
    except (YamlShapeError, YamlLoadError) as e:
        line = e.line if e.line is not None else 0
        return Frontmatter(found=True, body_offset=body_start, fault=e.rule, fault_line=line)
    reading = _Reading()
    for key_node, _ in root.value:
        reading.take(key_node.value, data[key_node.value])
    return Frontmatter(
        found=True,
        body_offset=body_start,
        anchors=tuple(reading.anchors),
        links=tuple(reading.links),
        repo=reading.repo,
        auto_anchors=reading.switches.get("loom-auto-anchors"),
        check=reading.switches.get("loom-check"),
        properties=types.MappingProxyType(reading.properties),
        skipped=tuple(reading.skipped),
        bad_entries=tuple(reading.bad),
    )
