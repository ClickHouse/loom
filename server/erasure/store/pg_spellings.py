"""A user's spellings as a user erasure's Postgres statements bind them, so that each matches
a person as its ClickHouse-only statement does with lowerUTF8 (`predicates.names_user`),
whatever the database's locale.

Postgres's lower() follows the database's locale, and under C it keeps `É` as it is. So a
statement folds a person under "C" (`predicates.pg_names_user`), which lowers ASCII letters
alone in any locale, and binds the user's spellings together with that fold of each value
its rows hold that `str.lower()` lowers to one of them: for `josé@x.io`, a writer
`human:JOSÉ@x.io` adds `josÉ@x.io`. Only a value longer in bytes than in characters can
keep a capital the fold leaves, so those are the values read (`wide_values`). An added
fold lowers to one of the spellings, so it matches no other person.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from server.core.ascii_case import ascii_lower
from server.erasure.domain.scopes import MEMORY_ACTS, PERSON_COLUMNS, WRITER
from server.erasure.store.predicates import PRINCIPAL_KINDS

_KINDS = re.compile(PRINCIPAL_KINDS)
_HEADS, _OWED = "loom.knowledge_heads", "loom.knowledge_deliveries"
_DOCUMENT = ("user_id", *(f"row->>'{k}'" for k in PERSON_COLUMNS))
_ACTS = (WRITER, *MEMORY_ACTS)

# Per table, the values a user erasure matches a person in: a document's user and the
# people it names; a memory's writer, and with `MEMORY_PEOPLE` the principal of each act.
DOCUMENT_PEOPLE: Mapping[str, Sequence[str]] = {_HEADS: _DOCUMENT, _OWED: _DOCUMENT}
MEMORY_WRITERS: Mapping[str, Sequence[str]] = {
    "loom.memory_current": (f"row->>'{WRITER}'",),
    "loom.memory_journal": (WRITER,),
}
MEMORY_PEOPLE: Mapping[str, Sequence[str]] = {
    "loom.memory_current": tuple(f"row->>'{c}'" for c in _ACTS),
    # The journal's writer column holds its row's writer.
    "loom.memory_journal": (WRITER, *(f"payload->'row'->>'{c}'" for c in MEMORY_ACTS)),
}


def widened(spellings: Iterable[str], values: Iterable[str]) -> list[str]:
    """`spellings` (lower-cased) with the ASCII fold (`ascii_lower`, as Postgres's lower()
    folds under "C") of each of `values`, whole or without its kind, that lowers to one of
    them as lowerUTF8 lowers it."""
    wanted = set(spellings)
    out = set(wanted)
    for value in values:
        for name in (value, _KINDS.sub("", value, count=1)):
            if name.lower() in wanted:
                out.add(ascii_lower(name))
    return sorted(out)


async def wide_values(
    conn: Any, values: Mapping[str, Sequence[str]], where: str, *args: Any
) -> list[str]:
    """The values of each table of `values` that the rows `where` selects (over `args`) hold
    and that are longer in bytes than in characters, each once, read on `conn`: what
    `widened` widens a statement's spellings by."""
    reads = " UNION ".join(
        f"SELECT v FROM {table}, unnest(ARRAY[{', '.join(columns)}]) AS v "
        f"WHERE {where} AND octet_length(v) > length(v)"
        for table, columns in values.items()
    )
    return [str(r["v"]) for r in await conn.fetch(reads, *args)]
