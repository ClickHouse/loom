"""The string lists a dashboard source file declares, read as the page sends them, the keys
of a record it declares, and the bound a wire model puts on a field, which a number of the
page or of its documentation must equal."""

from __future__ import annotations

import re
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]


def page_list(path: str, name: str) -> list[str]:
    """The items of `const <name> = [...]` in `path`, in order: a string as it is, and a
    `...OTHER` item as the items of the list `OTHER` of the same file. Any other item fails,
    so a form this reader does not know is never read as fewer names."""
    # Without its comments first: a comment that holds `];` would end a list early. A `//`
    # after other text, as in a URL, is no comment.
    src = (_ROOT / path).read_text(encoding="utf-8")
    return _items(re.sub(r"(?<!\S)//[^\n]*", "", src), name, path)


def _items(src: str, name: str, path: str) -> list[str]:
    found = re.search(rf"\b{name} = \[(.*?)\];", src, re.S)
    assert found, f"{path}: no list {name}"
    items: list[str] = []
    for part in (p.strip() for p in found.group(1).split(",")):
        if text := re.fullmatch(r'"([^"]*)"', part):
            items.append(text.group(1))
        elif spread := re.fullmatch(r"\.\.\.(\w+)", part):
            items.extend(_items(src, spread.group(1), path))
        else:
            assert not part, f"{path}: {name} holds {part!r}, which is no string or spread"
    return items


def record_keys(path: str, name: str) -> list[str]:
    """The keys of the record `const <name> = {...}` in `path`, in order: the record opens
    at the start of a line, closes with `};` at the start of one, and each key starts a line
    two spaces in. Any other line at that depth but a comment or a closing bracket fails, so
    a key this reader does not know (a quoted one, a spread) is never read as fewer keys."""
    src = (_ROOT / path).read_text(encoding="utf-8")
    found = re.search(rf"^(?:export )?const {name}\b[^=]*= \{{\n(.*?)^\}};", src, re.M | re.S)
    assert found, f"{path}: no record {name}"
    keys: list[str] = []
    for line in re.findall(r"^  (?! )(.*)$", found.group(1), re.M):
        if key := re.match(r"(\w+):", line):
            keys.append(key.group(1))
            continue
        other = re.match(r"//|/\*|[})\]]", line)
        assert other, f"{path}: {name} holds {line!r}, which is no key"
    return keys


def field_bound(model: type, field: str, bound: str) -> int:
    """The `bound` (`le`, `max_length`, ...) the wire model puts on `field`. A field that
    carries none fails, and so does one that carries several: Pydantic applies each, so the
    first is not the field's bound."""
    held = [getattr(m, bound) for m in model.model_fields[field].metadata if hasattr(m, bound)]
    assert len(held) == 1, f"{model.__name__}.{field} has {len(held)} {bound} bounds"
    return int(held[0])
