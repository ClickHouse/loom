"""The databases Loom's statements name, and the one place that says where they are.

SQL in `server/` and `schemas/migrations/` is written against two aliases: `loom`, the
schema, and `loom_telemetry`, what Loom derives from its own tables. `qualify` maps
each to its configured database (`LOOM_CH_DATABASE`, `LOOM_CH_TELEMETRY_DATABASE`)
where a statement reaches the driver, so a migration file's text, and the checksum
its ledger keeps, stay as written. At the defaults it returns the statement as it
is. DDL read back from ClickHouse (`create_table_query`, `SHOW CREATE`) names the
configured databases; `unqualify` turns it back into the aliases the code parses. A
name passed as a value (`system.tables` filters, rows read back from it) goes through
`physical`, `logical` or `split_table`; ClickStack's OTel tables are `otel_table(name)`.
"""

from __future__ import annotations

import functools
import re
from collections.abc import Callable
from typing import Any

from server.settings import settings

# The aliases the SQL is written against.
SCHEMA = "loom"
TELEMETRY = "loom_telemetry"
# The read-only reader user when LOOM_CH_READER_USER names none.
DEFAULT_READER = "loom_reader"
# The name prefix of a provider transition's copies, which it creates and drops while the
# server serves (server/insights/store/provider_staging.py).
PROVIDER_COPY_PREFIX = "_provider_rebuild_"
# One copy's name: its job id, the live table it copies and its kind.
PROVIDER_COPY_NAME = re.compile(
    rf"^{PROVIDER_COPY_PREFIX}(?P<job>[0-9a-f]{{32}})_(?P<table>[a-z_]+)_"
    r"(?P<kind>source|target|publish|backup)$"
)

_PLAIN = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def database() -> str:
    """The database Loom's schema lives in."""
    return str(settings.ch_database)


def telemetry_database() -> str:
    """The database Loom's derived telemetry (`sli_minute`) lives in."""
    return str(settings.ch_telemetry_database)


def otel_database() -> str:
    """The database ClickStack's OTel tables live in, which the exporter writes to."""
    return str(settings.clickstack_database) or "default"


def otel_table(name: str) -> str:
    """`otel_traces` → `<otel database>.otel_traces`, quoted when it must be."""
    return f"{quote(otel_database())}.{name}"


def quote(name: str, mark: str = "`") -> str:
    """A database name as SQL spells it: bare when it is a plain identifier, else between
    `mark`s (a double quote where the text around it uses backticks)."""
    return name if _PLAIN.fullmatch(name) else f"{mark}{name}{mark}"


def physical(db: str) -> str:
    """The database an alias names in this deployment; any other name as it is."""
    return {SCHEMA: database(), TELEMETRY: telemetry_database()}.get(db, db)


def logical(db: str) -> str:
    """The alias a configured database is known by in code; any other name as it is."""
    return {database(): SCHEMA, telemetry_database(): TELEMETRY}.get(db, db)


def _spelled(name: str) -> str:
    e = re.escape(name)
    return f'(?:{e}|`{e}`|"{e}")'


@functools.lru_cache(maxsize=256)
def table_pattern(databases: tuple[str, ...], names: tuple[str, ...]) -> re.Pattern[str]:
    """A whole qualified name `<database>.<name>` of a database of `databases` and a table
    of `names`, each bare, between backticks or between double quotes, with spaces allowed
    around the dot. Group `name` is the table's name as written."""
    dbs = "|".join(_spelled(d) for d in dict.fromkeys(databases))
    tables = "|".join(_spelled(n) for n in names)
    return re.compile(rf'(?<![\w.`"])(?:{dbs})\s*\.\s*(?P<name>{tables})(?![\w`"])')


def split_table(table: str) -> tuple[str, str]:
    """`loom.memory` → (database, name) as `system.tables` and `system.parts` name
    them; a bare name is a schema table."""
    db, _, name = table.rpartition(".")
    return (physical(db) if db else database(), name)


@functools.cache
def _tokens(names: tuple[str, ...], keeper: str) -> re.Pattern[str]:
    """What a statement holds, for mapping the database `names`: a KeeperMap path
    under `keeper` (its keys live in Keeper, outside any database, so two schemas on
    one service must not share them); a string literal (doubled quote or backslash
    escapes) or a comment, left alone; a name that qualifies another (`loom.memory`,
    `` `loom`.memory ``, `"loom".memory`) or follows DATABASE (`CREATE DATABASE IF
    NOT EXISTS loom_telemetry`); any other quoted identifier, left alone."""
    alt = "|".join(re.escape(n) for n in sorted(names, key=len, reverse=True))
    name = rf"(?:`(?P<bt{{0}}>{alt})`|\"(?P<dq{{0}}>{alt})\"|(?P<bare{{0}}>{alt}))"
    path = re.escape(keeper) if keeper else r"(?!)"
    return re.compile(
        rf"""(?P<keeper>\bKeeperMap\s*\(\s*')/{path}/(?P<path>(?:[^'\\]|\\.|'')*')
        |'(?:[^'\\]|\\.|'')*'
        |--[^\n]*
        |/\*.*?\*/
        |(?<![\w.`"$]){name.format(1)}(?=\.)
        |(?P<ddl>\b(?i:DATABASE\s+(?:IF\s+(?:NOT\s+)?EXISTS\s+)?)){name.format(2)}(?![\w.`"$])
        |`(?:[^`\\]|\\.|``)*`
        |"(?:[^"\\]|\\.)*\"""",
        re.S | re.X,
    )


def _translate(sql: str, pairs: list[tuple[str, str]]) -> str:
    """`sql` with each database name replaced by its pair's second; the first pair is
    the schema's, whose KeeperMap paths move with it."""
    mapping = {old: new for old, new in pairs if old != new}
    if not mapping or not any(old in sql for old in mapping):
        return sql
    keeper = pairs[0][0] if pairs[0][0] in mapping else ""

    def swap(m: re.Match[str]) -> str:
        if m["keeper"] is not None:
            return f"{m['keeper']}/{mapping[keeper]}/{m['path']}"
        # A name is written as `quote` spells it, however the statement quoted it.
        for i, prefix in (("1", ""), ("2", m["ddl"] or "")):
            old = m[f"bt{i}"] or m[f"dq{i}"] or m[f"bare{i}"]
            if old is not None:
                return prefix + quote(mapping[old])
        return m.group(0)

    return _tokens(tuple(mapping), keeper).sub(swap, sql)


def qualify(sql: str) -> str:
    """`sql` with every `loom.` and `loom_telemetry.` qualifier naming its configured
    database, and a KeeperMap path under `/loom/` under the schema's database. String
    literals, comments and other quoted identifiers are left as written."""
    return _translate(sql, [(SCHEMA, database()), (TELEMETRY, telemetry_database())])


def unqualify(sql: str) -> str:
    """DDL read back from ClickHouse, naming the aliases where it names the
    configured databases: the inverse of `qualify`."""
    return _translate(sql, [(database(), SCHEMA), (telemetry_database(), TELEMETRY)])


# The words and marks of a statement: a string literal, a comment and a quoted identifier
# are one each.
_LEXEMES = re.compile(
    r"""'(?:[^'\\]|\\.|'')*'|--[^\n]*|/\*.*?\*/|`(?:[^`\\]|\\.|``)*`|"(?:[^"\\]|\\.)*"|[\w$]+|[^\s\w]""",
    re.S,
)
# The words that begin a clause, by whether it lists tables. ClickHouse writes the keywords
# of the DDL it stores in capitals.
_CLAUSES = dict.fromkeys(("TO", "FROM", "JOIN"), True) | dict.fromkeys(
    ("SELECT", "WITH", "PREWHERE", "WHERE", "GROUP", "HAVING", "WINDOW", "QUALIFY", "ORDER")
    + ("LIMIT", "SETTINGS"),
    False,
)
# What a query's first word, SELECT or WITH, follows; a WITH of a clause (`WITH FILL`)
# follows none of them.
_QUERY_STARTS = frozenset(("AS", "(", "UNION", "INTERSECT", "EXCEPT", "ALL", "DISTINCT"))
_IN = re.compile(r"(?:global)?(?:not)?(?:null)?in(?:ignoreset)?", re.IGNORECASE)


def _identifier(word: str) -> str:
    """The name a word of a statement spells, or "" when it is none or holds an escape."""
    name = word[1:-1] if word[:1] in ("`", '"') else word
    return "" if "\\" in name or "`" in name or not re.match(r"[\w`\"]", word) else name


def _source(words: list[str], i: int) -> tuple[str, str] | None:
    """The table (database, name) that the word at `i` of a clause that lists tables names,
    or is the alias of; None when it is another thing, such as the alias of a subquery. A
    table that has an alias of its own is not known by its name alone."""
    if words[i - 1] == "AS":
        i -= 2
    elif words[i + 1] == "AS":
        return None
    listed = i > 3 and words[i - 1] == "." and (words[i - 3] in _CLAUSES or words[i - 3] == ",")
    table = _identifier(words[i - 2]), _identifier(words[i])
    return table if listed and all(table) else None


def names_schema(ddl: str, has_column: Callable[[str, str, str], bool]) -> bool | None:
    """Whether the DDL of a materialized view, read back from ClickHouse, names a table of
    the schema's configured database: as its `TO` table, in a `FROM` or a join, or as the
    set of an `IN`. A column qualified by an alias or a table spelled as the database is
    (`SELECT loom.org FROM reports.source AS loom`) names none. `IN (loom.x)` can be
    either: ClickHouse reads the column `x` when the query itself gives the name to a source
    that has one, and else the table `x`. An alias of an enclosing query does not reach it,
    and the view's own name and its definer are no alias. `has_column(database, table,
    column)` says whether a source has the column. None when the DDL gives the name to a
    source that is not seen to have it, or to anything but one table: a subquery, a query of
    a WITH, an expression."""
    db = database()
    spelled = {db, f"`{db}`", f'"{db}"'}
    words = [w for w in _LEXEMES.findall(ddl) if not w.startswith(("--", "/*"))]
    words = ["", *words, "", "", ""]
    bound: dict[int, list[tuple[str, str] | None]] = {}  # by query, what it gives the name to
    sets: list[tuple[int, str]] = []  # the query and `x` of each `IN (loom.x)`
    queries = 0
    # For each open parenthesis: the word before it, its query, and whether the clause it
    # is in lists tables.
    within: list[tuple[str, int, bool]] = [("", 0, False)]
    for i, w in enumerate(words[1:-3], 1):
        before, after = words[i - 1], words[i + 1]
        opener, query, tables = within[-1]
        if w == "(":
            within.append((before, query, False))
        elif w == ")" and len(within) > 1:
            within.pop()
        elif w in ("SELECT", "WITH") and before in _QUERY_STARTS:
            queries += 1
            within[-1] = (opener, queries, False)
        elif w in _CLAUSES and before != "DISTINCT":  # not `IS DISTINCT FROM`
            within[-1] = (opener, query, _CLAUSES[w] and before != "ARRAY")
        elif w in spelled:
            listed = tables and (before in _CLAUSES or before == ",")
            if after == "." and listed:
                return True
            if after == "." and before in ("(", ",") and _IN.fullmatch(opener):
                # A longer path (`loom.x.y`) is looked up as no column.
                sets.append((query, "" if words[i + 3] == "." else _identifier(words[i + 2])))
            # An alias, a query of a WITH, or a table of another database.
            # `ON a.loom = b.k` has a column there, so the word before the database counts.
            other = tables and before == "." and (words[i - 3] in _CLAUSES or words[i - 3] == ",")
            if after != "." and (before == "AS" or listed or other):
                bound.setdefault(query, []).append(_source(words, i) if tables else None)
    if any(query not in bound for query, _ in sets):
        return True
    for query, column in sets:
        source = bound[query][0] if len(bound[query]) == 1 else None
        if not (source and column and has_column(*source, column)):
            return None
    return False


# The driver methods that take a statement first, positionally or by name.
_SQL_METHODS = {
    "query": "query",
    "command": "cmd",
    "raw_query": "query",
    "raw_stream": "query",
    "query_df": "query",
    "query_arrow": "query",
    "query_column_block_stream": "query",
    "query_row_block_stream": "query",
    "query_rows_stream": "query",
}
# The driver methods that take an insert target first, positionally or as `table`.
_INSERT_METHODS = frozenset({"insert", "create_insert_context", "insert_df", "insert_arrow"})


class NamedClient:
    """A clickhouse-connect client, sync or async, whose statements and insert targets
    name the configured databases: `qualify` applied where each call reaches the
    driver. Every other attribute is the client's own. On a client of a ClickHouse
    that holds another deployment's schema (a deployment move's source or target),
    `schema` is the database the `loom` alias names there."""

    __slots__ = ("_inner", "_schema")

    def __init__(self, inner: Any, *, schema: str | None = None) -> None:
        object.__setattr__(self, "_inner", inner)
        object.__setattr__(self, "_schema", schema)

    def _qualify(self, sql: str) -> str:
        if self._schema is None:
            return qualify(sql)
        return _translate(sql, [(SCHEMA, self._schema)])

    def _physical(self, db: str) -> str:
        if self._schema is None:
            return physical(db)
        return self._schema if db == SCHEMA else db

    def __getattr__(self, name: str) -> Any:
        attr = getattr(self._inner, name)
        keyword = _SQL_METHODS.get(name)
        if keyword is None and name in _INSERT_METHODS:
            keyword = "table"
        if keyword is None:
            return attr

        def run(*args: Any, **kwargs: Any) -> Any:
            if args and isinstance(args[0], str):
                args = (self._qualify(args[0]), *args[1:])
            elif isinstance(kwargs.get(keyword), str):
                kwargs[keyword] = self._qualify(kwargs[keyword])
            if keyword == "table" and kwargs.get("database"):
                kwargs["database"] = self._physical(str(kwargs["database"]))
            return attr(*args, **kwargs)

        return run

    def __setattr__(self, name: str, value: Any) -> None:
        setattr(self._inner, name, value)
