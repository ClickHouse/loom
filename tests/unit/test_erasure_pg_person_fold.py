"""A user erasure matches a person in a writer or person column as ClickHouse-only's
lowerUTF8 does, whatever the Postgres database's locale: a Postgres statement folds the
column under "C", which lowers ASCII letters alone, and binds the user's spellings widened
by the fold of each value of its rows that lowers to one (`pg_spellings`). Postgres's bare
lower() follows the database's locale and, under C, keeps `É`, so the census fails on one
over such a column in any erasure module's statement."""

from __future__ import annotations

import ast
import asyncio
import re
from pathlib import Path
from typing import Any

import pytest

from server.erasure.domain.scopes import MEMORY_ACTS, PERSON_COLUMNS
from server.erasure.store import pg_spellings
from server.erasure.store.predicates import names_user
from tests.unit.clickhouse_local import CLICKHOUSE, run

ROOT = Path(__file__).resolve().parents[2]
ERASURE = ROOT / "server" / "erasure"

# A column that names a person: a writer, a user id, a document's people, the principal of
# a memory's act, or the principal `predicates.pg_names_user` is given.
_PERSON = re.compile(
    r"\b(?:" + "|".join(["actor", "user_id", *PERSON_COLUMNS, *MEMORY_ACTS]) + r")\b|\{principal\}"
)
# An SQL lower(), not lowerUTF8() nor Python's str.lower().
_LOWER = re.compile(r"(?<![\w.])lower\(")


def _template(node: ast.Constant | ast.JoinedStr) -> str:
    """A string literal's text, each f-string field as `{<its expression>}`."""
    if isinstance(node, ast.Constant):
        return str(node.value)
    parts = [
        str(v.value) if isinstance(v, ast.Constant) else "{" + ast.unparse(v.value) + "}"  # type: ignore[attr-defined]
        for v in node.values
    ]
    return "".join(parts)


def _argument(text: str, start: int) -> str:
    """The text inside the parenthesis that opens at `start`, to its match or the end."""
    depth = 0
    for i in range(start, len(text)):
        depth += {"(": 1, ")": -1}.get(text[i], 0)
        if depth == 0:
            return text[start + 1 : i]
    return text[start + 1 :]


def bare_person_folds(source: str) -> list[tuple[int, str]]:
    """Each lower() over a person column in `source`'s string literals that is not under
    "C", with its line."""
    tree = ast.parse(source)
    inside = {id(v) for n in ast.walk(tree) if isinstance(n, ast.JoinedStr) for v in n.values}
    found = []
    for node in ast.walk(tree):
        literal = isinstance(node, ast.Constant) and isinstance(node.value, str)
        if id(node) in inside or not (literal or isinstance(node, ast.JoinedStr)):
            continue
        text = _template(node)  # type: ignore[arg-type]
        for m in _LOWER.finditer(text):
            folded = _argument(text, m.end() - 1)
            if _PERSON.search(folded) and 'COLLATE "C"' not in folded:
                found.append((node.lineno, f"lower({folded})"))
    return found


def test_no_erasure_statement_folds_a_person_by_the_databases_locale() -> None:
    """Fails on a bare lower() of a writer, a user id or a person column in a statement of
    an erasure module: under a C database it leaves a capital beyond ASCII, which
    ClickHouse-only's lowerUTF8 folds, so the two modes erase different rows."""
    found = [
        f"{path.relative_to(ROOT)}:{line}: {fold}"
        for path in sorted(ERASURE.rglob("*.py"))
        for line, fold in bare_person_folds(path.read_text())
    ]
    assert found == []


def test_the_census_finds_a_bare_fold_and_passes_one_under_c() -> None:
    """The census reads f-strings and plain literals, and passes lowerUTF8, Python's lower()
    and a column it does not know."""
    source = """
KINDS = "^(human:)"
A = f"lower(regexp_replace({principal}, '{KINDS}', '')) = ANY($2)"
B = "lower(h.user_id) = ANY($6) AND lower(row->>'published_by') = $1"
C = 'lower(row->>\\'actor\\' COLLATE "C") = ANY($3)'
D = "lowerUTF8(actor) AND lower(e.v) = $2"
E = name.lower()
"""
    assert sorted(line for line, _ in bare_person_folds(source)) == [3, 4, 4]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_clickhouse_only_matches_a_capital_beyond_ascii() -> None:
    """The answer the Postgres statements match: ClickHouse-only's `names_user`, which the
    count of what a user erasure leaves and the document people's rewrite both use, folds
    `É` (run on clickhouse-local)."""
    rows = run(
        [],
        f"SELECT p, {names_user('p')} AS named FROM (SELECT arrayJoin(['human:JOSÉ@x.io',"
        " 'JOSÉ@X.IO', 'human:Josè@x.io']) AS p) ORDER BY p",
        {"spellings": ["josé@x.io"]},
    )
    assert {r["p"]: r["named"] for r in rows} == {
        "human:JOSÉ@x.io": 1,
        "JOSÉ@X.IO": 1,
        "human:Josè@x.io": 0,
    }


# ---- the spellings a statement binds ----------------------------------------------------


def test_a_value_that_lowers_to_a_spelling_adds_its_fold_under_c() -> None:
    """A writer, a person or a user id whose capital lies beyond ASCII adds the fold
    Postgres's lower() makes of it under "C", with its kind or without; another person's
    adds nothing, and every added fold lowers to a spelling."""
    spellings = ["josé@x.io", "process:sa:bót"]
    values = [
        "human:JOSÉ@x.io",  # a writer: its subject, kind stripped
        "Josè@x.io",  # another person: è is not é
        "process:SA:BÓT",  # a token's writer, matched whole
        "ÁNN@x.io",
        "human:user:josÉ@X.IO",
    ]
    widened = pg_spellings.widened(spellings, values)
    assert widened == sorted(["josé@x.io", "josÉ@x.io", "process:sa:bót", "process:sa:bÓt"])
    assert {s.lower() for s in widened} == set(spellings)
    # A value whose ASCII fold is already a spelling adds nothing new.
    assert pg_spellings.widened(spellings, ["JOSé@x.io"]) == sorted(spellings)


def test_a_capital_ascii_letter_beyond_ascii_is_matched_too() -> None:
    """The Kelvin sign lowers to an ASCII k, which the fold under "C" leaves as it is."""
    assert pg_spellings.widened(["kim@x.io"], ["Kim@x.io"]) == ["kim@x.io", "Kim@x.io"]


def test_the_values_read_are_the_wide_ones_of_each_table() -> None:
    """One statement over every table of the values, each row's values unnested, only those
    longer in bytes than in characters, each once, with the caller's condition."""
    sent: list[tuple[str, tuple[Any, ...]]] = []

    class _Conn:
        async def fetch(self, sql: str, *args: Any) -> list[dict[str, str]]:
            sent.append((sql, args))
            return [{"v": "JOSÉ@x.io"}]

    values = asyncio.run(
        pg_spellings.wide_values(_Conn(), pg_spellings.DOCUMENT_PEOPLE, "org = $1", "o")
    )
    assert values == ["JOSÉ@x.io"]
    [(sql, args)] = sent
    assert args == ("o",)
    reads = sql.split(" UNION ")
    assert [r.split(", unnest(")[0] for r in reads] == [
        "SELECT v FROM loom.knowledge_heads",
        "SELECT v FROM loom.knowledge_deliveries",
    ]
    for read in reads:
        assert read.endswith("WHERE org = $1 AND octet_length(v) > length(v)")
        for key in PERSON_COLUMNS:
            assert f"row->>'{key}'" in read
        assert "ARRAY[user_id, " in read
