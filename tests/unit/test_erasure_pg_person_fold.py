"""A user erasure matches a person in a writer or person column as ClickHouse-only's
lowerUTF8 does, whatever the Postgres database's locale: a Postgres statement folds the
column under "C", which lowers ASCII letters alone, and binds the user's spellings widened
by the fold of each value of its rows that lowers to one (`pg_spellings`). Postgres's bare
lower() follows the database's locale and, under C, keeps `É`, so the census fails on one
over such a column in any erasure module's statement."""

from __future__ import annotations

import ast
import asyncio
import contextlib
import re
import sys
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from server.core import pg
from server.core.ascii_case import ascii_lower
from server.erasure.domain.scopes import MEMORY_ACTS, PERSON_COLUMNS
from server.erasure.store import memory_names, pg_spellings, predicates, steps_pg
from server.erasure.store.predicates import resolver_pattern
from server.memory.domain.trust import names_user
from tests.unit._pg_counts import counting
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


def _like(text: str, pattern: str) -> bool:
    """Whether `text` is LIKE `pattern`, as Postgres reads it: `_` is one character, `%` any
    run, and a backslash makes the next character itself."""
    parts, chars = [], iter(pattern)
    for c in chars:
        if c == "\\":
            parts.append(re.escape(next(chars)))
        else:
            parts.append({"_": ".", "%": ".*"}.get(c, re.escape(c)))
    return re.fullmatch("".join(parts), text, re.DOTALL) is not None


def _folds_into(text: str) -> bool:
    """Whether `text` folded under "C" (`ascii_lower`) matches the pattern of the spelling
    `str.lower()` lowers it to, or is that spelling when it has none."""
    spelling, fold = text.lower(), ascii_lower(text)
    pattern = pg_spellings.like_pattern(spelling)
    return fold == spelling if pattern is None else _like(fold, pattern)


def test_a_pattern_keeps_every_text_that_lowers_to_its_spelling() -> None:
    """Each text that `str.lower()` lowers to a spelling, folded under "C", matches the
    spelling's pattern, or is the spelling itself when it has none: checked for every
    character with a lower case of its own, the Kelvin sign (lower case `k`) and the dotted
    capital I (two characters in lower case) among them. A character LIKE reads as a
    wildcard stands only for itself."""
    for c in map(chr, range(sys.maxunicode + 1)):
        if c.lower() != c:
            assert _folds_into(f"a{c}b"), hex(ord(c))
    kelvin = "\u212aemal.\u0130nce@x.io"
    assert kelvin.lower() == "kemal.i\u0307nce@x.io" and len(kelvin) < len(kelvin.lower())
    assert _folds_into(kelvin)
    assert pg_spellings.like_pattern("王伟_1%\\@é.io") == "王伟\\_1\\%\\\\@_.io"
    assert not _like("王伟x1y\\@é.io", "王伟\\_1\\%\\\\@_.io")
    # No character of it is one another lowers to: each text lowering to it folds to it.
    assert pg_spellings.like_pattern("王伟_1%\\@x.io") is None


class _WideConn:
    """A connection whose every read answers `values` as the wide values, and records it."""

    def __init__(self, values: list[str]) -> None:
        self.values = values
        self.sent: list[tuple[str, tuple[Any, ...]]] = []

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, str]]:
        self.sent.append((sql, args))
        return [{"v": v} for v in self.values]


def test_the_values_read_are_the_wide_ones_of_each_table() -> None:
    """One statement over every table of the values, each row's values unnested, only those
    longer in bytes than in characters, each once, of the org's rows, in the namespaces when
    given."""
    conn = _WideConn(["JOSÉ@x.io"])
    values = asyncio.run(pg_spellings.wide_values(conn, "o", pg_spellings.DOCUMENT_PEOPLE))
    assert values == ["JOSÉ@x.io"]
    [(sql, args)] = conn.sent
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

    conn.sent.clear()
    asyncio.run(pg_spellings.wide_values(conn, "o", pg_spellings.PEOPLE, namespaces=("n",)))
    [(sql, args)] = conn.sent
    assert args == ("o", ["n"]) and len(sql.split(" UNION ")) == len(pg_spellings.PEOPLE) == 6
    assert sql.count("WHERE org = $1 AND namespace = ANY($2::text[]) AND octet_length") == 6
    # Who committed a revision, read where a delivery and a delivery marker name them.
    for table in ("loom.memory_deliveries", "loom.memory_unconfirmed"):
        assert f"SELECT v FROM {table}, unnest(ARRAY[actor]) AS v" in sql


# ---- the steps that bind them -----------------------------------------------------------

SPELLING = "josé@x.io"
# The person under a capital beyond ASCII, and another person.
WIDE = ["human:JOSÈ@x.io", "human:JOSÉ@x.io"]
BOUND = ["josÉ@x.io", SPELLING]


def test_a_users_postgres_census_binds_the_spellings_widened_by_one_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a count of a user's Postgres residue binds their spellings alone: in a
    database of the C locale a memory `human:JOSÉ@x.io` checked, or a document naming them,
    is left out for `josé@x.io`, which ClickHouse-only's lowerUTF8 counts. One read of every
    table's wide values serves the memories naming the user and the counts of the principals
    and of the documents; the pattern of a marker stays of the spellings."""
    conn = counting(monkeypatch)
    reads: list[tuple[str, tuple[Any, ...]]] = []
    given: list[Any] = []

    async def fetch(sql: str, *args: Any, **_: Any) -> list[dict[str, str]]:
        if "octet_length(v) > length(v)" in sql:
            reads.append((sql, args))
            return [{"v": v} for v in WIDE]
        return []

    async def named(*_: Any, **kw: Any) -> memory_names.Named:
        given.append(kw["wide"])
        return memory_names.Named()

    monkeypatch.setattr(conn, "fetch", fetch)
    monkeypatch.setattr(memory_names, "named_memories", named)
    asyncio.run(steps_pg.pg_residue("o", "user_id", "u", spellings=[SPELLING]))
    [(sql, args)] = reads
    assert args == ("o",) and len(sql.split(" UNION ")) == len(pg_spellings.PEOPLE)
    assert given == [WIDE]
    principals = [a for s, a in conn.asked if "FILTER (WHERE" in s]
    assert len(principals) == 2  # the heads and the journal
    assert all(a[1:3] == (BOUND, resolver_pattern([SPELLING])) for a in principals)
    documents = [a for s, a in conn.asked if "(user_id = $2 OR (" in s]
    assert documents == [("o", "u", BOUND)] * 2  # the heads and the owed rows


def test_a_committer_spelled_beyond_ascii_in_a_delivery_alone_is_rewritten_and_counted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A user whose only commit in the org is a copy, a delete or a pin of another writer's
    memory: the copy's journal row keeps that writer, and its delivery and delivery marker
    alone name the user, as `human:JOSÉ@x.io`. Fails when the erasure widens the user's
    spellings by the memory heads' and journal's values alone: in a database of the C
    locale the rewrite of the deliveries' and markers' writer and its census then miss
    the name for `josé@x.io`, and the saga completes with it stored."""
    conn = counting(monkeypatch)
    reads: list[str] = []

    async def fetch(sql: str, *args: Any, **_: Any) -> list[dict[str, str]]:
        if "octet_length(v) > length(v)" not in sql:
            return []
        reads.append(sql)
        # The person's spelling beyond ASCII is held by a delivery's writer alone.
        held = "SELECT v FROM loom.memory_deliveries, unnest(ARRAY[actor]) AS v" in sql
        return [{"v": v} for v in WIDE] if held else []

    async def wait_out(_leases: list[float]) -> None:
        return None

    monkeypatch.setattr(conn, "fetch", fetch)
    monkeypatch.setattr(pg, "wait_out", wait_out)
    asyncio.run(steps_pg.scrub_pg_principals("o", [SPELLING]))
    asyncio.run(steps_pg.pg_residue("o", "user_id", "u", spellings=[SPELLING]))
    assert len(reads) == 2  # the scrub's, and the census's
    writers = [(s.split(" w WHERE ")[0], a) for s, a in conn.asked if " w WHERE w.org = $1 " in s]
    # The rewrite of the deliveries' and the markers' writer, then the census's counts.
    assert [a for _, a in writers] == [("o", BOUND)] * 4
    assert [sql.split()[-1] for sql, _ in writers] == [
        "loom.memory_deliveries",
        "loom.memory_unconfirmed",
    ] * 2


def test_the_memories_naming_the_user_are_read_by_widened_spellings_and_tokens(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when `memory_names` reads the heads or the journal by the user's spellings or
    tokens alone: in a database of the C locale a memory `human:JOSÉ@x.io` wrote is not
    found the user's own for `josé@x.io`, nor one their token `process:SA:BÓT` wrote. It
    reads the writers' wide values itself, unless its caller passes those it read."""
    sent: list[tuple[str, tuple[Any, ...]]] = []

    class _Conn:
        async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
            sent.append((sql, args))
            if "FROM loom.service_accounts" in sql:
                return [{"sa_subject": "sa:bót", "created_by_folded": SPELLING, "lineage": []}]
            if "octet_length(v) > length(v)" in sql:
                return [{"v": v} for v in [*WIDE, "process:SA:BÓT"]]
            return []

    class _NoHistory:
        async def query_all(self, *_: Any, **__: Any) -> list[dict[str, Any]]:
            return []

    monkeypatch.setattr(pg, "enabled", lambda: True)
    for wide in (None, [*WIDE, "process:SA:BÓT"]):
        sent.clear()
        asyncio.run(
            memory_names.named_memories(
                "o",
                [SPELLING],
                ch=_NoHistory(),  # type: ignore[arg-type]
                conn=_Conn(),
                wide=wide,
            )
        )
        reads = [s for s, _ in sent if "octet_length(v) > length(v)" in s]
        # The writers alone, read here only when not given.
        assert len(reads) == (wide is None) and not any("verified_by" in s for s in reads)
        bound = dict(sent)
        assert bound[memory_names._PG_HEADS] == ("o", BOUND)
        assert bound[memory_names._PG_JOURNAL] == ("o", BOUND, resolver_pattern([SPELLING]))
        tokens = ["process:sa:bÓt", "process:sa:bót"]
        assert bound[memory_names._PG_FIRST] == ("o", BOUND, [], tokens)


def test_the_pre_copy_binds_the_spellings_widened_by_the_copys_rows() -> None:
    """Fails when the census and the removal of a user's rows in a pre-copy bind their
    spellings alone: in a database of the C locale a copied head that `human:JOSÉ@x.io`
    checked, or a document naming them so, is left for `josé@x.io`. The wide values are read
    on the copy's connection from the tables the predicates match a person in, the acts'
    principals among them, and nothing is read without a spelling."""
    conn = _WideConn(WIDE)
    assert asyncio.run(steps_pg.pg_people_spellings(conn, "o", [SPELLING])) == BOUND
    [(sql, args)] = conn.sent
    assert args == ("o",)
    reads = sql.split(" UNION ")
    assert [r.split(", unnest(")[0] for r in reads] == [
        "SELECT v FROM loom.knowledge_heads",
        "SELECT v FROM loom.memory_current",
    ]
    assert all(f"row->>'{c}'" in reads[0] for c in PERSON_COLUMNS)
    assert all(f"row->>'{c}'" in reads[1] for c in MEMORY_ACTS)
    conn.sent.clear()
    assert asyncio.run(steps_pg.pg_people_spellings(conn, "o", [])) == []
    assert conn.sent == []


def test_the_count_of_the_documents_naming_the_user_binds_the_widened_spellings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the count of the document heads and owed rows naming a user binds their
    spellings alone: in a database of the C locale a document that names `JOSÉ@x.io` is left
    out for `josé@x.io`, which ClickHouse-only's lowerUTF8 counts. The wide values are read
    from both tables, on the count's own connection."""
    conn = counting(monkeypatch)
    reads: list[str] = []

    async def fetch(sql: str, *args: Any, **_: Any) -> list[dict[str, str]]:
        reads.append(sql)
        return [{"v": v} for v in WIDE]

    monkeypatch.setattr(conn, "fetch", fetch)
    before = datetime(2026, 3, 1, tzinfo=UTC)
    assert asyncio.run(steps_pg.count_pg_document_people("o", [SPELLING], before=before)) == 1
    [read] = reads
    assert [r.split(", unnest(")[0] for r in read.split(" UNION ")] == [
        "SELECT v FROM loom.knowledge_heads",
        "SELECT v FROM loom.knowledge_deliveries",
    ]
    [(_, args)] = conn.asked
    assert args == ("o", BOUND, datetime(2026, 3, 1))


def test_a_reconciles_count_of_the_acts_binds_the_spellings_widened_by_their_principals(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the count of the acts naming a user made after their erasure, which a
    restore's reconcile runs, widens the spellings by the memories' writers alone: in a
    database of the C locale a memory `human:JOSÉ@x.io` checked or locked since is not
    counted for `josé@x.io`. Here the user only checked one, so only a read of the acts'
    principals finds the value."""
    conn = counting(monkeypatch)
    reads: list[str] = []

    async def fetch(sql: str, *args: Any, **_: Any) -> list[dict[str, str]]:
        if "octet_length(v) > length(v)" not in sql:
            return []
        reads.append(sql)
        return [{"v": v} for v in WIDE] if "->>'verified_by'" in sql else []

    monkeypatch.setattr(conn, "fetch", fetch)
    after = datetime(2026, 3, 1, tzinfo=UTC)
    step = {"pg_memory_principals.scrub"}
    asyncio.run(steps_pg.pg_written_after("o", "user_id", "u", after, step, spellings=[SPELLING]))
    [read] = reads
    assert all(f"->>'{c}'" in read for c in MEMORY_ACTS)
    # The heads and the journal, then the deliveries and the markers by their writer.
    acts, writers = conn.asked[:2], conn.asked[2:]
    assert len(acts) == len(steps_pg._PG_MEMORY_ROWS)
    assert all(a[1:3] == (BOUND, resolver_pattern([SPELLING])) for _, a in acts)
    assert [a for _, a in writers] == [("o", BOUND, datetime(2026, 3, 1))] * 2


def test_the_held_heads_a_delivery_owes_bind_the_spellings_widened_by_the_documents(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the read of the held heads that a delivery still owes ClickHouse binds a
    user's spellings alone: in a database of the C locale a head `human:JOSÉ@x.io` wrote, or
    a delivery naming them so, is not found the user's for `josé@x.io`. The wide values are
    read from the documents of the scope's namespaces."""
    sent: list[tuple[str, tuple[Any, ...]]] = []

    async def fetch(sql: str, *args: Any) -> list[dict[str, str]]:
        sent.append((sql, args))
        return [{"v": v} for v in WIDE] if "octet_length(v) > length(v)" in sql else []

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch", fetch)
    read = steps_pg.held_unpublished_heads
    asyncio.run(read("o", ["n"], ["source:plans"], [], [], spellings=[SPELLING]))
    [(wide, wide_args), (heads, args)] = sent
    assert [r.split(", unnest(")[0] for r in wide.split(" UNION ")] == [
        "SELECT v FROM loom.knowledge_heads",
        "SELECT v FROM loom.knowledge_deliveries",
    ]
    assert wide_args == ("o", ["n"])
    assert "= ANY($6::text[])" in heads and args[5] == BOUND


# ---- a marker naming the user -----------------------------------------------------------

# Each spelling, lower-cased as `folded_spellings` gives it, with names that fold to it
# letter by letter as RE2 folds them under `(?i)` and names that do not: a capital beyond
# ASCII, a sharp s, a dotless ı whose capital is not I, a final sigma, a `k` and an `s` that
# fold with the Kelvin sign and the long s, and the simple folds of ΐ and ﬆ, which Python's
# str methods do not show.
_MARKER_CASES = {
    "josé@x.io": (["JOSÉ@x.io", "josé@X.IO", "JoSé@x.io"], ["josè@x.io", "JOSE@x.io"]),
    "straße@x.io": (["STRAẞE@x.io", "Straße@x.io"], ["STRASSE@x.io", "strasse@x.io"]),
    "yılmaz@x.io": (["YıLMAZ@x.io", "yılmaz@X.IO"], ["YILMAZ@x.io", "yilmaz@x.io", "yİlmaz@x.io"]),
    "οδος@x.io": (["ΟΔΟΣ@x.io", "οδοσ@x.io", "Οδος@x.io"], ["οδοc@x.io"]),
    "kosé@x.io": (["KOSÉ@x.io", "\u212aO\u017fÉ@x.io"], ["kose@x.io"]),
    "\u0390da@x.io": (["\u1fd3DA@x.io", "\u0390da@X.IO"], ["\u03cada@x.io", "ida@x.io"]),
    "ma\ufb06@x.io": (["MA\ufb05@x.io", "ma\ufb06@X.IO"], ["mast@x.io", "MAST@x.io"]),
}


def test_a_marker_pattern_brackets_each_letter_beyond_ascii_by_its_case_class() -> None:
    """Each letter beyond ASCII is the bracket of every character that folds as it does,
    and so are the `k` and the `s` of such a spelling; a letter with no other case stays as
    it is, and a spelling of ASCII alone gives the pattern it always gave, so
    ClickHouse-only binds the same and Postgres leaves a Kelvin sign in its marker."""
    assert predicates._any_case("josé@x.io") == "jo[Ss\u017f][Éé]\\@x\\.io"
    assert predicates._any_case("straße") == "[Ss\u017f]tra[ßẞ]e"
    assert predicates._any_case("yılmaz") == "yılmaz"
    assert predicates._any_case("οδος") == "[Οο][Δδ][Οο][Σςσ]"
    assert predicates._any_case("kosé") == "[Kk\u212a]o[Ss\u017f][Éé]"
    assert predicates._any_case("\u1fd3") == predicates._any_case("\u0390") == "[\u0390\u1fd3]"
    assert predicates._any_case("\u03b0") == "[\u03b0\u1fe3]"
    assert predicates._any_case("\ufb05") == "[\ufb05\ufb06]"
    assert resolver_pattern(["bo@x.io", "bo"]) == (
        "(?is)(resolve:.*?(?:[^a]|[^s]a|[^:]sa):(?:human:(?:user:)?|process:)?)"
        "(?:bo|bo\\@x\\.io)( \\| |\\nmoved:|$)"
    )
    # RE2 finds this marker for `kim@x.io`; Postgres under "C" does not.
    kelvin = "resolve:keep:human:\u212aim@x.io"
    assert not re.search(resolver_pattern(["kim@x.io"]), kelvin, re.ASCII)


@pytest.mark.parametrize("spelling", list(_MARKER_CASES))
def test_postgres_under_c_finds_a_marker_as_its_letters_fold(spelling: str) -> None:
    """Fails when a marker's pattern leaves a letter beyond ASCII to `(?i)`: Postgres under
    "C" folds ASCII letters alone (as Python's `re.ASCII` does), so `JOSÉ` is left for
    `josé`, which ClickHouse-only's RE2 rewrites. The pattern finds each name that folds to
    the spelling letter by letter, and no other."""
    pattern = re.compile(resolver_pattern([spelling]), re.ASCII)
    folding, other = _MARKER_CASES[spelling]
    for name in folding:
        trace = f"resolve:keep:human:{name}"
        assert pattern.sub(predicates.RESOLVER_ERASED, trace) == "resolve:keep:human:<erased>"
    assert not any(pattern.search(f"resolve:keep:human:{name}") for name in other)


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_clickhouse_only_reads_a_bracketed_marker_as_it_read_the_spelling() -> None:
    """ClickHouse-only's RE2 finds with the bracketed pattern exactly the markers it found
    with the spelling as it is, so its statements keep their behaviour (run on
    clickhouse-local)."""
    # The pattern a spelling gave before: as it is, its punctuation escaped.
    as_is = "|".join(predicates._PUNCTUATION.sub(r"\\\1", s) for s in sorted(_MARKER_CASES))
    rows = run(
        [],
        "SELECT t, match(t, {new:String}) AS new, match(t, {old:String}) AS old "
        "FROM (SELECT arrayJoin({traces:Array(String)}) AS t)",
        {
            "traces": [
                f"resolve:keep:human:{name}"
                for spelling, (folding, other) in _MARKER_CASES.items()
                for name in [*folding, *other]
            ],
            "new": resolver_pattern(list(_MARKER_CASES)),
            "old": resolver_pattern(["zz"]).replace("(?:zz)", f"(?:{as_is})"),
        },
    )
    assert [(r["t"], r["new"]) for r in rows] == [(r["t"], r["old"]) for r in rows]
    folding = {f"resolve:keep:human:{n}" for f, _ in _MARKER_CASES.values() for n in f}
    assert {r["t"] for r in rows if r["new"]} == folding


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_each_case_class_holds_every_character_re2_folds_with_it() -> None:
    """Fails when a bracket and RE2's `(?i)` match different characters (ΐ, ΰ and ﬅ fold by
    `S` entries of CaseFolding.txt alone): Postgres under "C" then leaves a marker
    ClickHouse-only rewrites, or takes one it leaves. For each character with another case,
    RE2 matches exactly the characters of its bracket, or, with no bracket, the character
    and its ASCII cases (run on clickhouse-local)."""
    points = map(chr, range(sys.maxunicode + 1))
    cased = [c for c in points if len({c, c.lower(), c.upper(), c.casefold()}) > 1]
    rows = run(
        [],
        "SELECT c, arrayStringConcat(arrayFilter(d -> match(d, concat('(?i)^', c, '$')), "
        "{cased:Array(String)})) AS orbit FROM (SELECT arrayJoin({cased:Array(String)}) AS c)",
        {"cased": cased},
    )
    classes = predicates._case_classes()

    def bracketed(c: str) -> str:
        if c in classes:
            return classes[c][1:-1]
        return "".join(sorted({c, c.lower(), c.upper()})) if c.isascii() else c

    assert {r["c"]: r["orbit"] for r in rows} == {c: bracketed(c) for c in cased}


# ---- a label set naming the user --------------------------------------------------------


def test_a_users_label_sets_are_deleted_by_the_names_widened_by_their_persons(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the delete of a user's label sets binds their spellings alone: the person
    of an entry `user:JOSÉ@x.io` folds to `josÉ@x.io` under "C", whatever the database's
    locale (the column's collation is "C"), so it is left for `josé@x.io`, which
    ClickHouse-only's lowerUTF8 deletes. The persons beyond ASCII are read first, on a
    connection of their own, and each name widened by them is deleted. The publication
    requests naming those names go next, one column at a time, so the holders' index serves
    the first; only the last marks the step."""
    conn = _WideConn(["josÉ@x.io", "josÈ@x.io"])
    paged: list[Any] = []

    @contextlib.asynccontextmanager
    async def dedicated(**_: Any) -> AsyncIterator[_WideConn]:
        yield conn

    async def pages(
        org: str, delete: str, pred: str, values: Any, user_id: Any, *, marks: bool = True
    ) -> int:
        paged.append((pred, values, user_id, marks))
        return 2

    monkeypatch.setattr(pg, "dedicated", dedicated)
    monkeypatch.setattr(steps_pg, "_erase_in_pages", pages)
    assert asyncio.run(steps_pg.delete_pg_label_sets_by_user("o", "U", [SPELLING])) == 6
    [(sql, args)] = conn.sent
    assert sql == steps_pg._LABEL_SET_WIDE and args == ("o",)
    names = ["josÉ@x.io", SPELLING, "u"]
    assert paged == [
        (steps_pg._LABEL_SET_OF_USER, names, "U", False),
        (steps_pg._REQUEST_HOLDING, names, "U", False),
        (steps_pg._REQUEST_ASKED_BY, names, "U", True),
    ]


def test_a_users_label_sets_are_counted_by_the_same_widened_names() -> None:
    """The census counts the label sets and the publication requests the delete deletes, by
    the same names."""
    conn = _WideConn(["josÉ@x.io"])
    asked: list[tuple[Any, ...]] = []

    async def fetchval(sql: str, *args: Any) -> int:
        asked.append((sql, *args))
        return 1

    conn.fetchval = fetchval  # type: ignore[attr-defined]
    counted = asyncio.run(steps_pg._scope_label_state(conn, "o", "user_id", "u", [SPELLING]))
    assert counted == {"pg:loom.label_sets": 1, "pg:loom.publication_requests": 1}
    names = ["josÉ@x.io", SPELLING, "u"]
    [(sets, _, set_names), (requests, _, request_names)] = asked
    assert steps_pg._LABEL_SET_OF_SPELLINGS in sets and set_names == names
    assert steps_pg._REQUEST_OF_NAMES in requests and request_names == names
