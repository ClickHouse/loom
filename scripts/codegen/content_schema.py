"""Generate and check `schemas/content_schema.sql`: every content shard table as the numbered
files of `schemas/content_migrations/` leave it, one `CREATE TABLE` each, by name, then each
materialized view.

    python scripts/codegen/content_schema.py          # rewrite the file
    python scripts/codegen/content_schema.py --check  # exit 1 when it is stale

It reads the files' text, with no server: a `CREATE TABLE` as written, then an
`ALTER TABLE … ADD COLUMN IF NOT EXISTS` of one column, an
`ALTER TABLE … ADD INDEX IF NOT EXISTS` of one index or an `ALTER TABLE … MODIFY SETTING`
folded into it, an `ALTER TABLE … MODIFY TTL` of one line replacing its TTL (a trailing
`SETTINGS materialize_ttl_after_modify = 0` changes no definition), and a
`DROP TABLE IF EXISTS` removing it; a `CREATE MATERIALIZED VIEW … TO` as written; a
`SELECT throwIf(…)`, which refuses a shard and changes no table, it skips; an
`ALTER TABLE … MODIFY COLUMN` of a column the table has replaces that column's line.
ClickHouse merges such a change into the column's definition, keeping the type, default,
codec, comment, statistics, TTL or settings it does not name, so the generator refuses one
that does not start with the type (a `REMOVE`, `MODIFY SETTING` or `RESET SETTING` form
among them), that leaves out a clause the column has, or that moves the column with `FIRST`
or `AFTER`; it reads clauses outside string literals. It refuses any other statement, so a
file that needs one extends this first. The runner's `{free_entries_to_lower_merges}` stays
as written.
"""

from __future__ import annotations

import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:  # run as a file
    sys.path.insert(0, str(ROOT))

from scripts.codegen.common import GeneratedFile, generator_main  # noqa: E402
from server.core.schema.content_migrate import migration_files  # noqa: E402
from server.core.schema.journal import split_statements  # noqa: E402

COMMAND = "python scripts/codegen/content_schema.py"
TARGET = GeneratedFile(ROOT / "schemas" / "content_schema.sql", COMMAND)

_CREATE = re.compile(r"CREATE TABLE IF NOT EXISTS (\w+)\n\(\n(.*?)\n\)\n(.*)", re.DOTALL)
_ADD = re.compile(r"ALTER TABLE (\w+) ADD COLUMN IF NOT EXISTS (`\w+` .+)", re.DOTALL)
_ADD_INDEX = re.compile(r"ALTER TABLE (\w+) ADD INDEX IF NOT EXISTS (\w+) (.+)", re.DOTALL)
_MODIFY = re.compile(r"ALTER TABLE (\w+) MODIFY SETTING (.+)", re.DOTALL)
_MODIFY_COLUMN = re.compile(r"ALTER TABLE (\w+) MODIFY COLUMN (`\w+` .+)", re.DOTALL)
# The TTL stops before any `SETTINGS`, so only the one setting that changes no definition
# may follow it, on its line or the next.
_MODIFY_TTL = re.compile(
    r"ALTER TABLE (\w+) MODIFY TTL ((?:(?!\bSETTINGS\b)[^\n])+?)"
    r"(?:\s+SETTINGS materialize_ttl_after_modify = 0)?"
)
_DROP = re.compile(r"DROP TABLE IF EXISTS (\w+)")
_REFUSAL = re.compile(r"SELECT throwIf\(.+", re.DOTALL)
_VIEW = re.compile(r"CREATE MATERIALIZED VIEW IF NOT EXISTS (\w+) TO (\w+)\nAS (.+)", re.DOTALL)
_COLUMN = re.compile(r"`(\w+)` (.+)")
# The clauses of a column's definition after its type, one a kind: `DEFAULT`,
# `MATERIALIZED`, `ALIAS` and `EPHEMERAL` set its default.
_CLAUSE = re.compile(
    r"\b(DEFAULT|MATERIALIZED|ALIAS|EPHEMERAL|CODEC|COMMENT|STATISTICS|TTL|SETTINGS)\b"
)
_DEFAULTS = frozenset({"DEFAULT", "MATERIALIZED", "ALIAS", "EPHEMERAL"})
# A `MODIFY COLUMN` that changes one part of a column and names no type.
_PART_CHANGE = re.compile(r"(REMOVE|MODIFY|RESET)\b")
_MOVE = re.compile(r"\b(FIRST|AFTER)\b")
_STRING = re.compile(r"'(?:[^'\\]|\\.)*'")
_INDEX = re.compile(r"INDEX (\w+) (.+)")
_SETTING = re.compile(r"(\w+) = (.+)")


@dataclass
class Table:
    """A content table's definition: its column and index lines, its clauses from
    `ENGINE` to `TTL`, and its settings in order."""

    name: str
    columns: dict[str, str] = field(default_factory=dict)
    indexes: dict[str, str] = field(default_factory=dict)
    clauses: list[str] = field(default_factory=list)
    settings: dict[str, str] = field(default_factory=dict)

    def clause(self, keyword: str) -> str:
        """The text after `keyword` (`ENGINE =`, `ORDER BY`, `PARTITION BY`, `TTL`), or ''."""
        for line in self.clauses:
            if line.startswith(keyword + " "):
                return line[len(keyword) + 1 :]
        return ""

    def set_ttl(self, ttl: str) -> None:
        """Replace the table's `TTL` clause with `ttl`, or add it after the others."""
        line = f"TTL {ttl}"
        at = next((i for i, c in enumerate(self.clauses) if c.startswith("TTL ")), None)
        if at is None:
            self.clauses.append(line)
        else:
            self.clauses[at] = line

    def render(self) -> str:
        body = [f"    `{n}` {t}" for n, t in self.columns.items()]
        body += [f"    INDEX {n} {t}" for n, t in self.indexes.items()]
        lines = [f"CREATE TABLE {self.name}", "(", ",\n".join(body), ")", *self.clauses]
        settings = ", ".join(f"{k} = {v}" for k, v in self.settings.items())
        return "\n".join(lines) + f"\nSETTINGS {settings};\n"


def _settings(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for item in text.split(", "):
        found = _SETTING.fullmatch(item.strip())
        if found is None:
            raise ValueError(f"unreadable setting {item!r}")
        out[found[1]] = found[2]
    return out


def _created(found: re.Match[str]) -> Table:
    table = Table(found[1])
    for line in found[2].split("\n"):
        line = line.strip().removesuffix(",")
        column, index = _COLUMN.fullmatch(line), _INDEX.fullmatch(line)
        if column:
            table.columns[column[1]] = column[2]
        elif index:
            table.indexes[index[1]] = index[2]
        else:
            raise ValueError(f"{table.name}: unreadable line {line!r}")
    for line in found[3].split("\n"):
        if line.startswith("SETTINGS "):
            table.settings = _settings(line.removeprefix("SETTINGS "))
        else:
            table.clauses.append(line.strip())
    return table


def _unquoted(definition: str) -> str:
    """`definition` with its string literals emptied, so a keyword in one reads as none."""
    return _STRING.sub("''", definition)


def _clauses(definition: str) -> set[str]:
    return {"DEFAULT" if c in _DEFAULTS else c for c in _CLAUSE.findall(_unquoted(definition))}


def _modified(where: str, old: str, new: str) -> str:
    """`new`, a `MODIFY COLUMN`'s definition of a column defined as `old`, when it restates
    the column whole and in place: its type and every clause `old` has."""
    if _CLAUSE.match(new) or _PART_CHANGE.match(new):
        raise ValueError(f"{where}: a MODIFY COLUMN names no type")
    if _MOVE.search(_unquoted(new)):
        raise ValueError(f"{where}: a MODIFY COLUMN moves the column")
    missing = _clauses(old) - _clauses(new)
    if missing:
        raise ValueError(f"{where}: a MODIFY COLUMN drops {', '.join(sorted(missing))}")
    return new


def tables(files: list[Path] | None = None) -> dict[str, Table]:
    """Every content table the files leave, by name."""
    out: dict[str, Table] = {}
    for f in files or migration_files():
        for statement in split_statements(f.read_text()):
            if found := _CREATE.fullmatch(statement):
                out[found[1]] = _created(found)
            elif found := _ADD.fullmatch(statement):
                column = _COLUMN.fullmatch(found[2].strip())
                assert column is not None
                out[found[1]].columns.setdefault(column[1], column[2])
            elif found := _ADD_INDEX.fullmatch(statement):
                out[found[1]].indexes.setdefault(found[2], found[3].strip())
            elif found := _MODIFY.fullmatch(statement):
                out[found[1]].settings.update(_settings(found[2]))
            elif found := _MODIFY_COLUMN.fullmatch(statement):
                column = _COLUMN.fullmatch(found[2].strip())
                assert column is not None
                columns = out[found[1]].columns
                if column[1] not in columns:
                    raise ValueError(f"{f.name}: {found[1]} has no column {column[1]} to modify")
                where = f"{f.name}: {found[1]}.{column[1]}"
                columns[column[1]] = _modified(where, columns[column[1]], column[2])
            elif found := _MODIFY_TTL.fullmatch(statement):
                out[found[1]].set_ttl(found[2].strip())
            elif found := _DROP.fullmatch(statement):
                out.pop(found[1], None)
            elif not (_VIEW.fullmatch(statement) or _REFUSAL.fullmatch(statement)):
                raise ValueError(f"{f.name}: a statement this generator does not fold")
    return out


def views(files: list[Path] | None = None) -> dict[str, str]:
    """Every materialized view the files make, by name, as its statement."""
    out: dict[str, str] = {}
    for f in files or migration_files():
        for statement in split_statements(f.read_text()):
            if found := _VIEW.fullmatch(statement):
                out[found[1]] = (
                    f"CREATE MATERIALIZED VIEW {found[1]} TO {found[2]}\nAS {found[3]};\n"
                )
    return out


def render() -> str:
    head = (
        "-- Every content shard table as `schemas/content_migrations/` leaves it, by name, then\n"
        "-- each materialized view.\n"
        f"-- Generated by {COMMAND}: do not edit.\n"
        "-- The migration runner fills in {free_entries_to_lower_merges} on each writer service.\n"
    )
    found, made = tables(), views()
    return (
        head
        + "".join(f"\n{found[name].render()}" for name in sorted(found))
        + "".join(f"\n{made[name]}" for name in sorted(made))
    )


def main(argv: list[str] | None = None) -> int:
    return generator_main(__doc__, TARGET, render, argv)


if __name__ == "__main__":
    raise SystemExit(main())
