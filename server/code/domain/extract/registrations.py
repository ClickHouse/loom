"""The registration facts of one file as rows for `loom.code_registrations`: where a
function is put in a table that other code calls through, and where such a call is made.
A function reached only that way has no caller in the edges.

| Role | States | Key |
|---|---|---|
| `field` | a struct's member `f`, the i-th, holds a function | `T#i` and `*.f` |
| `table` | a function is an entry of a table | `T.f`, `T#i`, `name[]` or `MACRO()` |
| `field_call` | a call through a struct's member | `T.f`, or `*.f` when the type is unknown |
| `list_call` | a call through an array's element | `name[]` |
| `file` | the path was read, at the blob in `symbol` | empty |

A fact is what the text says, never a `calls` edge: which function a call reaches is a
guess the reader makes from two rows that share a key.

Outside the extractor stamp: the per-file ingest writes the rows, and the fill step
(`server/code/app/index/registration_fill.py`) reads the files whose `file` row is
missing, of another blob or of a lower `FACTS_VERSION`. Not `registration.py`, whose
factory registrations are edges and inside the stamp.
"""

from __future__ import annotations

import logging
from collections import Counter
from dataclasses import dataclass, replace

from server.code.domain.extract.treesitter import ParsedFile

logger = logging.getLogger("loom.code_index.registrations")

# The fill step reads every file again when this is raised, which nothing else makes it do:
# raise it for a change of any rule here or in `registrations_c.py`, of the C++ names in
# `treesitter.py`, of `cpp_receivers.py` or of the tree-sitter-cpp grammar.
FACTS_VERSION = 1
UNREAD = 0  # the `facts_version` of a `file` row whose bytes were missing or did not parse
FACT_LANGS = frozenset({"cpp"})  # C parses with the C++ grammar
FILE_ROLE = "file"
# not settings: a file over the size states nothing, a longer key is dropped (a cut one
# would be a key nothing states), and the facts of a file past the count are cut
MAX_SOURCE_BYTES = 512 * 1024
MAX_KEY = 200
MAX_FACTS_PER_FILE = 2_000


@dataclass(frozen=True, slots=True)
class Registration:
    role: str
    key: str
    line: int
    symbol: str = ""  # the function registered, or the one that holds the call
    container: str = ""  # the table's variable, or the struct of a `field`
    receiver: str = ""  # the path of an array no other file can name
    ordinal: int = 0  # counts equal (key, role, line) in source order


def registrations(pf: ParsedFile, path: str) -> list[Registration]:
    """The facts of `path`, at most `MAX_FACTS_PER_FILE`. Never raises: a file they
    cannot be read from states none."""
    from server.code.domain.extract.registrations_c import table_facts

    if pf.tree is None or pf.lang not in FACT_LANGS or len(pf.source) > MAX_SOURCE_BYTES:
        return []
    try:
        found = [f for f in table_facts(pf, path) if len(f.key) <= MAX_KEY]
    except Exception as e:  # noqa: BLE001 — facts must not fail the file's ingest
        logger.debug("registration facts of %s failed: %s", path, e)
        return []
    if len(found) > MAX_FACTS_PER_FILE:
        logger.debug("%s: %d registration facts cut to %d", path, len(found), MAX_FACTS_PER_FILE)
        del found[MAX_FACTS_PER_FILE:]
    seen: Counter[tuple[str, str, int]] = Counter()
    for i, fact in enumerate(found):
        at = (fact.key, fact.role, fact.line)
        if seen[at]:
            found[i] = replace(fact, ordinal=seen[at])
        seen[at] += 1
    return found
