"""Which first-party client build sent a request, from its `X-Loom-SDK: <client>/<version>`.

Each first-party client keeps a version of its own, so the first build of each that
serves the per-item read defaults is an entry per client (`PER_ITEM_RELEASE`). A
request is from a build of that release or a later one when its header names a client
in the map at or above that client's entry (`at_least`); an absent header, one that
does not parse, and a client the map does not name are no build.

An entry is the next minor above the highest version any release tag gives its client,
so neither a released build nor a later patch of an earlier release line reaches it. A
client whose released builds sent no header (the coding-agent plugins and their hook
package, the Java and .NET SDKs, the Hermes provider, the n8n nodes) takes the version
at which it first sent one, since no build before it names itself at all.
The entries are fixed: a later server keeps them, so a client of this release keeps the
defaults it was built for. `tests/unit/test_client_build.py` recomputes them from
`tests/fixtures/previous_release.json` and checks that this tree's version of each
client reaches its entry; `loom-py`, `loom-ts`, `loom-dashboard` and `loom-cli` (the
server package's `loom` command) carry the server's version, which only the release pull
request sets, so `scripts/release/prepare.py check` refuses a release below their entries
instead.

Pure: no I/O.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final

# `<client>/<version>`: a lowercase name, then X.Y or X.Y.Z with an optional suffix
# (`-rc.1`, `+local`, `.dev1`), which compares as the release it precedes or follows.
# Each number has at most 9 digits, so a header never reaches the limit `int` puts on the
# digits it converts, and a suffix starts with no digit, so a longer number is no version.
_HEADER: Final = re.compile(
    r"(?P<client>[a-z0-9-]{1,32})/(?P<major>\d{1,9})\.(?P<minor>\d{1,9})"
    r"(?:\.(?P<patch>\d{1,9}))?(?:[-+][0-9A-Za-z.-]*|\.[A-Za-z][0-9A-Za-z.-]*)?"
)

# The first version of each first-party client that serves the per-item read defaults,
# one `"<client>": "<version>",` line each: the release check reads the lines of the
# clients that carry the server's version by pattern (`prepare.entry_pin`).
PER_ITEM_RELEASE: Final[Mapping[str, str]] = {
    "loom-claude-code-plugin": "1.2.800",
    "loom-cli": "1.5.0",
    "loom-code-hook": "1.2.800",
    "loom-codex-plugin": "1.2.800",
    "loom-dashboard": "1.5.0",
    "loom-dotnet": "0.1.0",
    "loom-go": "0.2.0",
    "loom-hermes": "0.1.0",
    "loom-java": "0.1.0",
    "loom-n8n": "0.1.0",
    "loom-py": "1.5.0",
    "loom-ruby": "0.2.0",
    "loom-rust": "0.2.0",
    "loom-ts": "1.5.0",
}

# The reads that an earlier release's stores, sessions, recall callbacks and plugin hooks
# make on their own and that can serve a row a label or a kept entry carries: a question,
# a keyed read, a code answer's lessons, a namespace check's samples, a tracker record or
# match. Over HTTP, from no build at or above its client's entry and with no
# `include_per_item`, they serve the caller's own per-item rows alone and count what they
# left out. The code reads, `namespace.validate` and `tracker.duplicate_check` read those
# rows on no table that names its writer and count nothing, so they serve none of them,
# the caller's own included, and no count.
EARLIER_AUTOMATIC_READS: Final = frozenset({
    "code.bisect_candidates", "code.callees", "code.callers", "code.edit_context",
    "code.enclosing", "code.grep", "code.impact", "code.outline", "code.read", "code.search",
    "code.symbol", "conversation.get", "conversation.threads", "knowledge.get",
    "knowledge.list", "knowledge.search", "memory.get", "memory.proposals", "memory.search",
    "memory.user_corrections.list", "namespace.validate", "session.brief_list",
    "tracker.duplicate_check",
})  # fmt: skip

# The reads an earlier release's framework stores make of their own rows. Over HTTP, from
# no build at or above its client's entry, with no `include_per_item` and unless a
# dashboard session sends them, they read back the caller's kept saves under any user
# (`per_item_scope._reads_back_own_saves`).
EARLIER_STORE_READS: Final = frozenset({"memory.bulk_get", "memory.get", "memory.list"})


@dataclass(frozen=True, slots=True)
class ClientBuild:
    """A client's name and its version as (major, minor, patch)."""

    client: str
    version: tuple[int, int, int]


def parse(header: str | None) -> ClientBuild | None:
    """The build `X-Loom-SDK` names, or None for an absent or malformed header."""
    match = _HEADER.fullmatch(header or "")
    if match is None:
        return None
    major, minor, patch = (int(match[k] or 0) for k in ("major", "minor", "patch"))
    return ClientBuild(match["client"], (major, minor, patch))


def _entry(client: str, version: str) -> tuple[int, int, int]:
    build = parse(f"{client}/{version}")
    if build is None:
        raise ValueError(f"PER_ITEM_RELEASE gives {client} {version!r}, which is no version")
    return build.version


# Each client's entry as a version, parsed once.
_ENTRIES: Final = {client: _entry(client, v) for client, v in PER_ITEM_RELEASE.items()}


def at_least(build: ClientBuild | None) -> bool:
    """Whether `build` is its client's `PER_ITEM_RELEASE` entry or later; False for no
    build and for a client the map does not name."""
    if build is None:
        return False
    entry = _ENTRIES.get(build.client)
    return entry is not None and build.version >= entry
