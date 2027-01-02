"""A user's spellings as a user erasure's Postgres statements bind them, so that each
matches a stored name that `str.lower()` lowers to it, whatever the database's locale. A
ClickHouse-only statement folds the stored name and the spelling with lowerUTF8 instead
(`ch_params.spelled`); the two agree but on a capital Python keeps and lowerUTF8 lowers (such
as U+A7DC), which the Postgres tables keep apart from its lower case.

Postgres's lower() follows the database's locale, and under C it keeps `É` as it is. So a
statement folds a person under "C" (`predicates.pg_names_user`), which lowers ASCII letters
alone in any locale, and binds the user's spellings together with that fold of each value
its rows hold that `str.lower()` lowers to one of them: for `josé@x.io`, a writer
`human:JOSÉ@x.io` adds `josÉ@x.io`. Only a value longer in bytes than in characters can keep
a capital the fold leaves. A step reads those values once (`wide_values`) and widens each of
its statements by them. A fold read from a column a statement does not match still lowers to
one of the spellings, so it matches no other person. A read that needs only the values that
may be one person's matches each value's fold against a LIKE pattern of each name
(`like_pattern`) and lowers those it reads in Python.
"""

from __future__ import annotations

from collections.abc import Container, Iterable, Mapping, Sequence
from typing import Any

from server.core.ascii_case import DOTTED_I, ascii_lower
from server.erasure.domain.scopes import MEMORY_ACTS, PERSON_COLUMNS, WRITER
from server.memory.domain.trust import principal_subject

_HEADS, _OWED = "loom.knowledge_heads", "loom.knowledge_deliveries"
_DOCUMENT = ("user_id", *(f"row->>'{k}'" for k in PERSON_COLUMNS))
# A memory head's writer.
HEAD_WRITER = f"row->>'{WRITER}'"

# Per table, the values a user erasure matches a person in: a document's user and the people
# it names; a memory's writer, and with `MEMORY_PEOPLE` the principal of each act and the
# writer who committed a revision, which its delivery and delivery marker name; and all of
# them (`PEOPLE`).
DOCUMENT_PEOPLE: Mapping[str, Sequence[str]] = {_HEADS: _DOCUMENT, _OWED: _DOCUMENT}
MEMORY_WRITERS: Mapping[str, Sequence[str]] = {
    "loom.memory_current": (HEAD_WRITER,),
    "loom.memory_journal": (WRITER,),
}
MEMORY_PEOPLE: Mapping[str, Sequence[str]] = {
    "loom.memory_current": (HEAD_WRITER, *(f"row->>'{c}'" for c in MEMORY_ACTS)),
    # The journal's writer column holds its row's writer.
    "loom.memory_journal": (WRITER, *(f"payload->'row'->>'{c}'" for c in MEMORY_ACTS)),
    # Who committed a revision, which a copy's journal row does not hold: a delete or a
    # pin of another writer's memory keeps that writer there.
    "loom.memory_deliveries": (WRITER,),
    "loom.memory_unconfirmed": (WRITER,),
}
PEOPLE: Mapping[str, Sequence[str]] = {**DOCUMENT_PEOPLE, **MEMORY_PEOPLE}


def lowers_to(value: str, wanted: Container[str]) -> bool:
    """Whether `value`, lowered by `str.lower()`, is one of `wanted`."""
    return value.lower() in wanted


def widened(spellings: Iterable[str], values: Iterable[str]) -> list[str]:
    """`spellings` (lower-cased) with the ASCII fold (`ascii_lower`, as Postgres's lower()
    folds under "C") of each of `values`, whole or without its kind, that lowers to one of
    them."""
    wanted = set(spellings)
    out = set(wanted)
    for value in values:
        for name in (value, principal_subject(value)):
            if lowers_to(name, wanted):
                out.add(ascii_lower(name))
    return sorted(out)


def like_pattern(name: str) -> str | None:
    """A LIKE pattern matched by the fold under "C" (`pg_registry.folded`) of every text
    that `str.lower()` lowers to `name`, or None when that fold is always `name` itself.
    `k` (which the Kelvin sign lowers to) and each character beyond ASCII that has an upper
    case stand for any one character (`_`), since a character beyond ASCII may lower to
    them. The `i̇` that `İ` lowers to stands for any run (`%`), and every other character
    stands for itself."""
    if DOTTED_I not in name and not any(map(_lowered_from_wide, name)):
        return None
    return "%".join("".join(map(_like_char, part)) for part in name.split(DOTTED_I))


def _lowered_from_wide(c: str) -> bool:
    """Whether a character beyond ASCII, kept by the fold under "C", may lower to `c`."""
    return c == "k" or (not c.isascii() and c.upper() != c)


def _like_char(c: str) -> str:
    """The character `c` of a name in its LIKE pattern (`like_pattern`)."""
    if _lowered_from_wide(c):
        return "_"
    return f"\\{c}" if c in "\\%_" else c


async def wide_values(
    conn: Any,
    org: str,
    tables: Mapping[str, Sequence[str]],
    *,
    namespaces: Sequence[str] | None = None,
) -> list[str]:
    """The values of each table of `tables` that the rows of org `org` hold, in `namespaces`
    when given, and that are longer in bytes than in characters, each once, read on `conn`
    in one statement: what `widened` widens a statement's spellings by."""
    where = "org = $1"
    args: list[Any] = [org]
    if namespaces is not None:
        where += " AND namespace = ANY($2::text[])"
        args.append(list(namespaces))
    reads = " UNION ".join(
        f"SELECT v FROM {table}, unnest(ARRAY[{', '.join(columns)}]) AS v "
        f"WHERE {where} AND octet_length(v) > length(v)"
        for table, columns in tables.items()
    )
    return [str(r["v"]) for r in await conn.fetch(reads, *args)]
