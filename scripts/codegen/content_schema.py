"""Generate and check `schemas/content_schema.sql`: every content shard table as the numbered
files of `schemas/content_migrations/` leave it, one `CREATE TABLE` each, by name, then each
materialized view.

    python scripts/codegen/content_schema.py          # rewrite the file
    python scripts/codegen/content_schema.py --check  # exit 1 when it is stale

It reads the files' text, with no server: a `CREATE TABLE` as written, then an
`ALTER TABLE … ADD COLUMN IF NOT EXISTS` of one column, an `ALTER TABLE … MODIFY COLUMN` of
one column it holds, or an `ALTER TABLE … MODIFY SETTING` folded into it, and a
`DROP TABLE IF EXISTS` removing it; a `CREATE MATERIALIZED VIEW … TO` as written; a
`SELECT throwIf(…)`, which refuses a shard and changes no table, it skips. It refuses any
other statement, so a file that needs one extends this first. The runner's
`{free_entries_to_lower_merges}` stays as written.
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
_MODIFY = re.compile(r"ALTER TABLE (\w+) MODIFY SETTING (.+)", re.DOTALL)
_RETYPE = re.compile(r"ALTER TABLE (\w+) MODIFY COLUMN (`\w+` .+)", re.DOTALL)
_DROP = re.compile(r"DROP TABLE IF EXISTS (\w+)")
_REFUSAL = re.compile(r"SELECT throwIf\(.+", re.DOTALL)
_VIEW = re.compile(r"CREATE MATERIALIZED VIEW IF NOT EXISTS (\w+) TO (\w+)\nAS (.+)", re.DOTALL)
_COLUMN = re.compile(r"`(\w+)` (.+)")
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
            elif found := _RETYPE.fullmatch(statement):
                column = _COLUMN.fullmatch(found[2].strip())
                assert column is not None
                columns = out[found[1]].columns
                if column[1] not in columns:
                    raise ValueError(f"{f.name}: {found[1]} has no column {column[1]}")
                columns[column[1]] = column[2]
            elif found := _MODIFY.fullmatch(statement):
                out[found[1]].settings.update(_settings(found[2]))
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
