"""The generated agent setups and the tools a client should receive for each."""

from __future__ import annotations

from urllib.parse import parse_qs, urlsplit

LOOKUP = frozenset({"loom_memory_get", "loom_search"})
SAVE = frozenset({"loom_memory_set", "loom_memory_update"})
CODE = frozenset(
    {
        "loom_code_search",
        "loom_code_read",
        "loom_code_grep",
        "loom_code_symbol",
        "loom_code_impact",
        "loom_code_callers",
    }
)
EXTRA = {"notes-save": SAVE, "project": CODE, "project-save": CODE | SAVE}


def connection_tools(url: str) -> frozenset[str] | None:
    """None for a manual setup, an empty set for a malformed guided setup."""
    parts = urlsplit(url)
    params = parse_qs(parts.query, keep_blank_values=True)
    if "connect" not in params:
        return LOOKUP if params.get("toolset") == ["recall"] else None
    selection = params["connect"][0]
    if (
        params != {"toolset": ["recall"], "schema_profile": ["compact"], "connect": [selection]}
        or selection not in EXTRA
    ):
        return frozenset()
    return LOOKUP | EXTRA[selection]
