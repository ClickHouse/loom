"""A user erasure matches a stored name under each of the user's spellings as `lowerUTF8`
folds both. The spellings are lowered in Python, and `str.lower()` keeps some capitals
that `lowerUTF8` lowers (`clickhouse_local.NEWER_CAPITAL`), so a term that folds the column
alone matches no row of a user whose id holds one: the step leaves the row and a census by
the same term counts none. The census and a step run as real SQL on clickhouse-local; the
last case reads every term the erasure's store modules build."""

from __future__ import annotations

import importlib
import pkgutil
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

import server.erasure.store as erasure_store
from server.erasure.store import census as erasure_census
from server.erasure.store import steps_discussion_turns
from server.erasure.store.predicates import UID, user_params
from server.memory.domain.trust import names_user
from tests.unit.clickhouse_local import (
    CLICKHOUSE,
    NEWER_CAPITAL,
    KeptCH,
    assert_folds_apart,
    ddl,
    ddl_less_vector_codec,
    run,
)

needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse not installed")

ORG = "o"
# A user id of ASCII alone, and one that starts with a capital Python keeps and `lowerUTF8`
# lowers; each erased under its spelling as `folded_spellings` gives it, `str.lower()`.
ASCII_ID, NEWER_ID = "emile", f"{NEWER_CAPITAL}mile"
# The user-scope census rows whose predicate folds a column with `lowerUTF8`.
FOLDING = tuple(
    s
    for s in erasure_census._CENSUS
    if s.counted_in("user_id") and any("lowerUTF8" in p for p in s.counted("user_id"))
)
# A table's CHECK constraints, which a row of one value in every column breaks.
_CONSTRAINT = re.compile(r"\n\s*CONSTRAINT [^\n]*")


def _tables() -> list[str]:
    return [
        _CONSTRAINT.sub("", ddl_less_vector_codec(t.removeprefix("loom.")))
        for t in sorted({s.table for s in FOLDING})
    ]


def _quoted(value: str) -> str:
    return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"


def _rows_naming(tables: list[str], uid: str) -> list[str]:
    """One row in each table that names `uid` in every column of a name: each String
    column holds it, and each Array(String) column holds it alone; `org` holds the org."""
    columns = run(
        tables,
        "SELECT table, name, type FROM system.columns WHERE database = 'loom'"
        " AND default_kind NOT IN ('MATERIALIZED', 'ALIAS') ORDER BY table, position",
    )
    values: dict[str, dict[str, str]] = {}
    for c in columns:
        row = values.setdefault(c["table"], {})
        if c["name"] == "org":
            row["org"] = _quoted(ORG)
        elif c["type"] in ("String", "LowCardinality(String)"):
            row[c["name"]] = _quoted(uid)
        elif c["type"] in ("Array(String)", "Array(LowCardinality(String))"):
            row[c["name"]] = f"[{_quoted(uid)}]"
    return [
        f"INSERT INTO loom.{t} ({', '.join(row)}) VALUES ({', '.join(row.values())})"
        for t, row in values.items()
    ]


def _census(uid: str) -> dict[str, int]:
    """Per table of `FOLDING`, the rows a user census of `uid` counts in a world of one row
    naming `uid` per table, the user's spellings bound as `folded_spellings` binds them."""
    tables = _tables()
    params = {
        "org": ORG,
        "recorded_at": "2100-01-01 00:00:00",
        **user_params(ORG, uid, [uid.lower()], []),
    }
    counts = " UNION ALL ".join(
        f"SELECT '{s.table}' AS t, count() AS n FROM {s.table} WHERE org = {{org:String}} AND {p}"
        for s in FOLDING
        for p in s.counted("user_id")
    )
    out: dict[str, int] = {}
    for r in run([*tables, *_rows_naming(tables, uid)], counts, params):
        out[r["t"]] = out.get(r["t"], 0) + int(r["n"])
    return out


@needs_clickhouse
def test_the_census_counts_a_user_whose_id_holds_a_capital_python_keeps_as_one_of_ascii() -> None:
    """Each user-scope census count whose predicate folds a column with `lowerUTF8` finds the
    row of a user whose id starts with `NEWER_CAPITAL` as it finds the row of one whose id
    is ASCII. Fails when a term compares `lowerUTF8` of a column with the spellings as Python
    lowered them: the count reads 0, so the saga passes its census with the row in place,
    and the step that deletes by the same term never reaches it."""
    assert_folds_apart()
    ascii_counts, newer_counts = _census(ASCII_ID), _census(NEWER_ID)
    assert newer_counts == ascii_counts
    # The generic row reaches the tables whose terms match a bare id; the others need a
    # prefix or a kind it does not write, and count 0 in both worlds.
    assert {
        "loom.read_receipts",
        "loom.search_misses",
        "loom.knowledge_reports",
        "loom.corrections",
        "loom.documents",
        "loom.document_drafts",
        "loom.item_links",
        "loom.item_derivations",
    } <= {t for t, n in ascii_counts.items() if n}


_TURNS = (
    "INSERT INTO loom.discussion_turns (org, namespace, user_id, source_uri, revision, doc_id,"
    " kind, item_type, time_precision, turn_speaker, turn_speaker_ref, turn_start_ms,"
    " turn_end_ms) VALUES"
    " ('o', 'ns', {uid:String}, 'doc://mine', 1, generateUUIDv4(), 'call', 'call', 'day',"
    " [], [], [], []),"
    " ('o', 'ns', 'bob', 'doc://bobs', 1, generateUUIDv4(), 'call', 'call', 'day',"
    " [], [], [], [])"
)


@needs_clickhouse
@pytest.mark.asyncio
@pytest.mark.parametrize("uid", [ASCII_ID.capitalize(), NEWER_ID], ids=["ascii", "newer capital"])
async def test_the_users_discussion_turns_go_whatever_capital_their_id_holds(
    tmp_path: Path, uid: str
) -> None:
    """The discussion turns step deletes the turns filed under the user's id and keeps
    another user's, and the census then counts none. Fails for an id that starts with
    `NEWER_CAPITAL` when the step compares `lowerUTF8(user_id)` with the spellings as
    Python lowered them: the step deletes nothing, and the census, which counts by the id
    as stored (`UID`), fails the saga at every run."""
    assert_folds_apart()
    ch = KeptCH(tmp_path, ddl("discussion_turns"))
    await ch.execute(_TURNS, {"uid": uid})
    (turns,) = (s for s in erasure_census._CENSUS if s.table == "loom.discussion_turns")
    assert turns.predicate("user_id") == UID

    async def left() -> int:
        row = await ch.query_one(
            f"SELECT count() AS n FROM loom.discussion_turns WHERE org = {{org:String}} AND {UID}",
            {"org": ORG, "uid": uid},
        )
        return int(row["n"])

    assert await left() == 1
    assert await steps_discussion_turns.delete_by_user(ORG, [uid.lower()], ch=ch) == 1
    assert await left() == 0
    kept = await ch.query_all("SELECT user_id FROM loom.discussion_turns")
    assert kept == [{"user_id": "bob"}]


# --------------------------------------------------------------- every term


_LIST = re.compile(r"\{\w+:Array\(String\)\}")
# A bound list each of whose names a term folds with `lowerUTF8` (`trust.folded_names`).
_FOLDED_LIST = re.compile(r"arrayMap\(u -> lowerUTF8\(u\), \{\w+:Array\(String\)\}\)")


def _close(sql: str, start: int) -> int:
    """The index past the parenthesis that closes the one at `start`, quotes read."""
    depth, quote, i = 0, "", start
    while i < len(sql):
        c = sql[i]
        if quote:
            if c == "\\":
                i += 1
            elif c == quote:
                quote = ""
        elif c == "'":
            quote = c
        elif c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    return len(sql)


def _args(sql: str, start: int) -> list[str]:
    """The arguments of the call whose parenthesis opens at `start`."""
    end = _close(sql, start)
    out: list[str] = []
    part: list[str] = []
    depth, quote = 0, ""
    for c in sql[start + 1 : end - 1]:
        if quote:
            quote = "" if c == quote else quote
        elif c == "'":
            quote = c
        elif c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
        elif c == "," and depth == 0:
            out.append("".join(part))
            part = []
            continue
        part.append(c)
    return [*out, "".join(part)]


def _unfolded_terms(sql: str) -> list[str]:
    """The terms of `sql` that compare a value folded with `lowerUTF8` with a bound list
    of names the term does not fold as `trust.folded_names` does: `lowerUTF8(x) IN {list}` or
    `NOT IN`, or a `has`/`hasAny` one of whose arguments folds a value and the other holds
    such a list."""
    sql = _FOLDED_LIST.sub("folded", sql)
    found: list[str] = []
    for m in re.finditer(r"lowerUTF8\(", sql):
        end = _close(sql, m.end() - 1)
        if listed := re.match(r" (?:NOT )?IN \{\w+:Array\(String\)\}", sql[end:]):
            found.append(sql[m.start() : end + listed.end()])
    for m in re.finditer(r"\bhas(?:Any)?\(", sql):
        args = _args(sql, m.end() - 1)
        if len(args) == 2 and any(
            _LIST.search(a) and "lowerUTF8(" in b for a, b in (args, args[::-1])
        ):
            found.append(sql[m.start() : _close(sql, m.end() - 1)])
    return found


def _strings(value: Any) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, (tuple, list, frozenset, set)):
        for v in value:
            yield from _strings(v)
    elif isinstance(value, dict):
        for v in value.values():
            yield from _strings(v)


def test_no_erasure_term_folds_a_column_and_not_the_names_it_compares_it_with() -> None:
    """Every term the erasure's store modules hold that folds a column with `lowerUTF8`
    folds the bound names it compares that column with too (`trust.folded_names`), as does the
    principal term they share (`trust.names_user`). Fails when a term compares
    `lowerUTF8(column)` with the spellings as Python lowered them."""
    found: set[str] = set()
    for info in pkgutil.iter_modules(erasure_store.__path__):
        module = importlib.import_module(f"{erasure_store.__name__}.{info.name}")
        for value in vars(module).values():
            for sql in _strings(value):
                found.update(_unfolded_terms(sql))
    found.update(_unfolded_terms(names_user("actor")))
    assert sorted(found) == []
