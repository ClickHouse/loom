"""The `SKILL.md` a draft built from memories holds, and why a memory is left out.

`render` is the whole template: the frontmatter, then one section a memory under its
key. No model writes or edits the text. `refusal` names the three reasons a memory
fills no draft; a memory that does not exist and one the caller cannot read give the
same code and the same message.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any

NOT_FOUND = "memory_not_found"
SENSITIVITY_HIGH = "memory_sensitivity_high"
FILED_UNDER_USER = "memory_filed_under_user"

_MESSAGES = {
    NOT_FOUND: "no memory {pair} that this token reads",
    SENSITIVITY_HIGH: "{pair} is labelled high: a skill draft does not copy it",
    FILED_UNDER_USER: (
        "{pair} is filed under a user: a skill's text is erased with its namespace only, "
        "so that user's erasure would not reach a copy"
    ),
}


def refusal(*, sensitivity: str, user_id: str) -> str:
    """The code that refuses a row with this label and this user; "" for a row a draft
    may copy. A skill's rows have no user axis, so a copy of a row filed under a user
    would outlive that user's erasure."""
    if sensitivity == "high":
        return SENSITIVITY_HIGH
    if user_id not in ("", "-"):
        return FILED_UNDER_USER
    return ""


def message(code: str, namespace: str, key: str) -> str:
    """The refusal in words. It names the memory as the caller sent it."""
    return _MESSAGES[code].format(pair=f"{namespace}/{key}")


def _frontmatter_line(key: str, value: str) -> str:
    # A JSON string is a YAML double-quoted scalar, so a colon or a `#` in it loads.
    return f"{key}: {json.dumps(value, ensure_ascii=False)}" if value else f"{key}:"


def _section(key: str, value: Any) -> str:
    if isinstance(value, str):
        body = value.rstrip()
    else:
        body = "```json\n" + json.dumps(value, indent=2, ensure_ascii=False) + "\n```"
    return f"## {key}\n\n{body}" if body else f"## {key}"


def render(name: str, description: str, memories: Sequence[tuple[str, Any]]) -> str:
    """The `SKILL.md` built from `memories`, each a key and its value, in the order
    given.

    The frontmatter holds `name` as given and `description` as a JSON string; an empty
    one is the bare key. A string value is written as it is, without its trailing white
    space; any other value as a fenced JSON block, keys in their stored order. Sections
    are one empty line apart and the text ends with one line feed."""
    name_line = f"name: {name}" if name else "name:"
    head = ["---", name_line, _frontmatter_line("description", description), "---"]
    sections = [_section(key, value) for key, value in memories]
    return "\n\n".join(["\n".join(head), *sections]) + "\n"
