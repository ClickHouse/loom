"""The MCP protocol revisions this build speaks, and the rule `mcp_protocol_versions`
holds a value to.

Pure: the settings validator and the MCP transport both read it, and the settings
package may not import the transport.
"""

from __future__ import annotations

# Every revision the MCP endpoint can serve, latest first. `mcp_protocol_versions`
# narrows the served set to a subset of this tuple; an empty value serves all of it, so
# a revision added here is served with no setting change.
BUILT_PROTOCOL_VERSIONS: tuple[str, ...] = (
    "2026-07-28",
    "2025-11-25",
    "2025-06-18",
    "2025-03-26",
    "2024-11-05",
)
# The stateless revisions: no `initialize` and no session, and each request names its
# revision, client and capabilities in its own `_meta`.
MODERN_PROTOCOL_VERSIONS: frozenset[str] = frozenset({"2026-07-28"})


def named_revisions(value: str) -> tuple[str, ...]:
    """The entries of a comma-separated value, each stripped, empty ones left out."""
    return tuple(entry for entry in (part.strip() for part in value.split(",")) if entry)


def check_revisions(value: str) -> str:
    """`value` when it is empty or names built revisions only, each once and none empty;
    ValueError naming the built revisions otherwise."""
    if not value.strip():
        if value:
            raise ValueError(_refusal("the value names no revision"))
        return value
    entries = [part.strip() for part in value.split(",")]
    if "" in entries:
        raise ValueError(_refusal("an entry is empty"))
    unknown = [entry for entry in entries if entry not in BUILT_PROTOCOL_VERSIONS]
    if unknown:
        raise ValueError(_refusal(f"{', '.join(map(repr, unknown))} is not a built revision"))
    if len(set(entries)) != len(entries):
        raise ValueError(_refusal("a revision is named twice"))
    return value


def _refusal(what: str) -> str:
    built = ", ".join(BUILT_PROTOCOL_VERSIONS)
    return f"{what}: name some of {built}, or leave it empty for all"
