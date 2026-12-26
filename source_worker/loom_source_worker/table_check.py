"""`loom-source-sync table-check`: prove, before a table profile is approved, that the
table it names and its database user meet the table contract.

    loom-source-sync table-check --profile FILE [--item ID]
        [--rows N | --row ID ...] [--max-bytes N]

It reads the profile the way `spec-check` does, then connects to the profile's origin
with the profile's user and password file, and runs every check of the contract in order
(`readers.table_kit`): the profile, the connection, `readonly = 2`, the user's grants,
the mapped columns' types and the kept columns, the access columns, the clock, unique
ids, a snapshot table's row count and a per-document table's access freshness. It prints
one line a check, `PASS <check>: <text>`, `FAIL <check>: <text>` or
`INFO <check>: <text>`, then `table-check: <n> passed, <m> failed`. A failed profile,
connection, `readonly` or grant check runs no further one: a later check would run as a
user no turn reads with.

A profile of objects (`body_format: object`) is checked further: the types of its object
columns, beside the mapped columns' (`object_columns`), its hosts and its credential file
(`object_endpoint`), then the objects of its `--rows` newest current rows, or of the rows
each `--row` names, each read whole through the reader a turn reads with and checked
against its row, while the bytes read stay within `--max-bytes` and the checks' time
lasts (`object_rows`). That check prints one line, with an indented line under it for
each row that failed, naming the row's id and why; the closing line counts the check
once.

A table with a container column is checked over one item, `--item` or the profile's
first. No line holds a row's value but a failed row's id, a user's name or a
credential. Exit 0 when no check fails, 1 when one does, 2 when the profile file cannot
be read or `--item` is not one of the profile's items.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Final

import httpx

from . import spec_check
from .readers.table import (
    MAX_OBJECT_BYTES,
    MAX_SAMPLE_ROWS,
    SAMPLE_BYTES,
    SAMPLE_ROWS,
    ObjectSample,
    TableSource,
)
from .readers.table_kit import Finding
from .service_backend import PROFILE_BYTES, Profile
from .sync_types import ORIGINAL_MIN_BYTES_PER_S
from .upstream_http import Resolver

PROG: Final = "loom-source-sync table-check"
_DESCRIPTION: Final = (
    "Check that a table profile's table and database user meet the table contract, and "
    "that a manifest's rows match their objects: one PASS, FAIL or INFO line a check. Exit "
    "0 when no check fails, 1 when one does, 2 when the profile cannot be read."
)
# The seconds the checks may take together, besides the reads of a manifest's objects:
# the rows `object_rows` has not reached by then are counted as not fetched, and fail it.
CHECK_SECONDS: Final = 120
# The seconds a sampled row's read may take besides its bytes: the request's round trip
# to the store, with room for a slow one. `object_rows` reads its rows one at a time.
ROW_SECONDS: Final = 2
_NOT_TABLE: Final = "table-check reads a table profile"


def add_parser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Register `table-check` on the entry point's subcommands."""
    parser = sub.add_parser(
        "table-check",
        help="check that a table meets the table contract",
        description=_DESCRIPTION,
    )
    parser.add_argument(
        "--profile", type=Path, required=True, metavar="FILE", help="a table profile"
    )
    parser.add_argument(
        "--item", default="", metavar="ID", help="the container item to check; the profile's first"
    )
    rows = parser.add_mutually_exclusive_group()
    rows.add_argument(
        "--rows",
        type=_whole(1, MAX_SAMPLE_ROWS),
        default=SAMPLE_ROWS,
        metavar="N",
        help=f"the newest rows whose objects a profile of objects checks; {SAMPLE_ROWS}",
    )
    rows.add_argument(
        "--row",
        action="append",
        default=[],
        dest="row_ids",
        metavar="ID",
        help="a row whose object to check, in place of the newest; repeatable",
    )
    parser.add_argument(
        "--max-bytes",
        type=_whole(1, MAX_SAMPLE_ROWS * MAX_OBJECT_BYTES),
        default=SAMPLE_BYTES,
        metavar="N",
        help="the bytes of objects the check reads at most; 1 GiB",
    )
    parser.set_defaults(run=run)


def _whole(low: int, high: int) -> Callable[[str], int]:
    """An argument's type: a whole number from `low` to `high`."""

    def parse(text: str) -> int:
        try:
            value = int(text)
        except ValueError:
            raise argparse.ArgumentTypeError(f"{text!r} is not a whole number") from None
        if not low <= value <= high:
            raise argparse.ArgumentTypeError(f"{value} is not from {low} to {high}")
        return value

    return parse


def _profile(raw: bytes) -> tuple[Profile | None, list[Finding]]:
    """The table profile `raw` holds, or None and a FAIL for each finding `spec-check`
    names."""
    profile, found = spec_check.check_profile(raw)
    if profile is not None and profile.reader != "table":
        profile, found = None, [spec_check.Finding("$.reader", _NOT_TABLE, "invalid")]
    return profile, [Finding("profile", "FAIL", f"{f.code}: {f.path}: {f.message}") for f in found]


async def run_checks(
    raw: bytes,
    *,
    item: str = "",
    sample: ObjectSample,
    transport: httpx.AsyncBaseTransport | None = None,
    resolve: Resolver | None = None,
    object_transport: httpx.AsyncBaseTransport | None = None,
    object_resolve: Resolver | None = None,
) -> list[Finding] | None:
    """Every check of the profile `raw` over `item`, the profile's first item when '',
    and over the objects of the rows `sample` names for a profile of objects; None for an
    item the profile does not name. `transport` and `resolve` are the statements' and the
    origin's, `object_transport` and `object_resolve` the objects', a test's own; the
    worker passes none."""
    profile, found = _profile(raw)
    if profile is None:
        return found
    source = TableSource(
        profile,
        transport=transport,
        resolve=resolve,
        object_transport=object_transport,
        object_resolve=object_resolve,
    )
    try:
        if item and item not in source.items:
            return None
        profiled = Finding("profile", "PASS", source.declared())
        seconds: float = CHECK_SECONDS
        if source.reads_objects:
            # Each object is read whole, at the slowest rate a turn plans for, by a
            # request of its own.
            rows = len(sample.ids) or sample.rows
            seconds += sample.max_bytes / ORIGINAL_MIN_BYTES_PER_S + rows * ROW_SECONDS
        deadline = asyncio.get_running_loop().time() + seconds
        checked = await source.check(item or source.items[0], deadline=deadline, sample=sample)
        return [profiled, *checked]
    finally:
        await source.aclose()


def run(args: argparse.Namespace) -> int:
    try:
        raw = spec_check.read(args.profile, PROFILE_BYTES)
    except OSError:
        print(f"{PROG}: error: {args.profile} cannot be read", file=sys.stderr)
        return 2
    sample = ObjectSample(rows=args.rows, ids=tuple(args.row_ids), max_bytes=args.max_bytes)
    findings = asyncio.run(run_checks(raw, item=args.item, sample=sample))
    if findings is None:
        print(f"{PROG}: error: the profile names no item {args.item!r}", file=sys.stderr)
        return 2
    failed = sum(found.status == "FAIL" for found in findings)
    passed = sum(found.status == "PASS" for found in findings)
    for found in findings:
        print(found.line())
    print(f"table-check: {passed} passed, {failed} failed")
    return 1 if failed else 0
