"""Schema checks: what a definition declares about a registered source.

A check is evidence about a source, kept beside the content it was written for. It
names the databases, tables, columns and types a shared memory or a document depends
on, as its maintainer wrote them: no model reads or extends the list. A check changes
no belief: no read, rank, expiry or pin path reads one.

This module holds the vocabulary a row stores and the rules a declaration passes. The
values of `target_kind` and `event` are plain strings in the table, so a value a later
build adds needs no column change; a row whose event a build does not know is skipped
by every read.
"""

from __future__ import annotations

import json
import re
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from typing import Literal, get_args

from server.core.errors import ValidationError
from server.tracker.domain.contract import unwrap

TargetKind = Literal["memory", "document"]
TARGET_KINDS: tuple[TargetKind, ...] = get_args(TargetKind)

DEFINE = "define"
REMOVE = "remove"

# not a setting: the wire model carries the bound, so every SDK validates the same count.
MAX_OBJECTS = 200
# not a setting: one run reads each declared table's columns, so the bound is the run's.
MAX_TABLES = 20
# not a setting: one request reads a namespace's attached checks, so the bound is the list's.
MAX_CHECKS = 500
# not a setting: a declared type is a family, an exact type or '', and longer text is none.
TYPE_MAX_CHARS = 128
# An identifier that needs no quoting, 128 characters at most: a name with a backtick,
# a dot or a space is refused, so a declared name is never read as two.
_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}")


def writer_lease_name(org: str) -> str:
    """The durable write fence every schema-check write and both erasers of the table
    take."""
    return f"schema_checks.writer/{org}"


@dataclass(frozen=True, order=True)
class DeclaredObject:
    """One column a definition depends on. `type` is '' (the column must exist), a type
    family or an exact type, stored without a `Nullable` or `LowCardinality` wrapper."""

    database: str
    table: str
    column: str
    type: str = ""


def canonical(
    objects: Sequence[tuple[str, str, str, str]], allowed_databases: Collection[str]
) -> list[DeclaredObject]:
    """The declaration as it is stored: every entry checked, its type stripped and
    unwrapped, the list sorted by (database, table, column), so the same objects sent
    in another order are one definition. Each refusal names the entry and the field."""
    if len(objects) > MAX_OBJECTS:
        raise ValidationError(f"objects: at most {MAX_OBJECTS} entries")
    out: list[DeclaredObject] = []
    seen: set[tuple[str, str, str]] = set()
    tables: set[tuple[str, str]] = set()
    for i, (database, table, column, declared) in enumerate(objects):
        for field, name in (("database", database), ("table", table), ("column", column)):
            if not _NAME.fullmatch(name):
                raise ValidationError(
                    f"objects[{i}].{field}: a name is a letter or an underscore, then up "
                    "to 127 letters, digits or underscores"
                )
        if database not in allowed_databases:
            raise ValidationError(
                f"objects[{i}].database: {database} is not a database of the source"
            )
        if (database, table, column) in seen:
            raise ValidationError(
                f"objects[{i}].column: {database}.{table}.{column} is declared twice"
            )
        seen.add((database, table, column))
        tables.add((database, table))
        if len(tables) > MAX_TABLES:
            raise ValidationError(f"objects[{i}].table: at most {MAX_TABLES} tables in one check")
        if len(declared) > TYPE_MAX_CHARS:
            raise ValidationError(f"objects[{i}].type: at most {TYPE_MAX_CHARS} characters")
        out.append(DeclaredObject(database, table, column, unwrap(declared)))
    return sorted(out)


def encode(objects: Sequence[DeclaredObject]) -> str:
    """The stored text of a canonical declaration: compact JSON, the keys `database`,
    `table`, `column`, `type` in that order. Two equal declarations store equal text."""
    return json.dumps(
        [
            {"database": o.database, "table": o.table, "column": o.column, "type": o.type}
            for o in objects
        ],
        separators=(",", ":"),
        ensure_ascii=False,
    )


def decode(stored: str) -> list[DeclaredObject]:
    """The declaration a `define` row stores."""
    return [
        DeclaredObject(o["database"], o["table"], o["column"], o["type"])
        for o in json.loads(stored)
    ]
