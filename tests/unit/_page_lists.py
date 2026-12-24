"""The string lists a dashboard source file declares, read as the page sends them."""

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
    return _items(re.sub(r"(?<!\S)//[^\n]*", "", (_ROOT / path).read_text()), name, path)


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
