"""`loom-source-sync table-check`: prove, before a table profile is approved, that the
table it names and its database user meet the table contract.

    loom-source-sync table-check --profile FILE [--item ID]

It reads the profile the way `spec-check` does, then connects to the profile's origin
with the profile's user and password file, and runs every check of the contract in order
(`readers.table_kit`): the profile, the connection, `readonly = 2`, the user's grants,
the mapped columns' types and the kept columns, the access columns, the clock, unique
ids, a snapshot table's row count and a per-document table's access freshness. It prints
one line a check, `PASS <check>: <text>`, `FAIL <check>: <text>` or
`INFO <check>: <text>`, then `table-check: <n> passed, <m> failed`. A failed profile,
connection, `readonly` or grant check runs no further one: a later check would run as a
user no turn reads with.

A table with a container column is checked over one item, `--item` or the profile's
first. No line holds a row's value, a user's name or the password. Exit 0 when no check
fails, 1 when one does, 2 when the profile file cannot be read or `--item` is not one of
the profile's items.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path
from typing import Final

import httpx

from . import spec_check
from .readers.table import TableSource
from .readers.table_kit import Finding
from .service_backend import PROFILE_BYTES, Profile
from .upstream_http import Resolver

PROG: Final = "loom-source-sync table-check"
_DESCRIPTION: Final = (
    "Check that a table profile's table and database user meet the table contract: one "
    "PASS, FAIL or INFO line a check. Exit 0 when no check fails, 1 when one does, 2 when "
    "the profile cannot be read."
)
# The seconds the checks may take together.
CHECK_SECONDS: Final = 120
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
    parser.set_defaults(run=run)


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
    transport: httpx.AsyncBaseTransport | None = None,
    resolve: Resolver | None = None,
) -> list[Finding] | None:
    """Every check of the profile `raw` over `item`, the profile's first item when '';
    None for an item the profile does not name. `transport` and `resolve` are the
    statements' and the origin's, a test's own; the worker passes none."""
    profile, found = _profile(raw)
    if profile is None:
        return found
    source = TableSource(profile, transport=transport, resolve=resolve)
    try:
        if item and item not in source.items:
            return None
        profiled = Finding("profile", "PASS", source.declared())
        deadline = asyncio.get_running_loop().time() + CHECK_SECONDS
        return [profiled, *await source.check(item or source.items[0], deadline=deadline)]
    finally:
        await source.aclose()


def run(args: argparse.Namespace) -> int:
    try:
        raw = spec_check.read(args.profile, PROFILE_BYTES)
    except OSError:
        print(f"{PROG}: error: {args.profile} cannot be read", file=sys.stderr)
        return 2
    findings = asyncio.run(run_checks(raw, item=args.item))
    if findings is None:
        print(f"{PROG}: error: the profile names no item {args.item!r}", file=sys.stderr)
        return 2
    failed = sum(found.status == "FAIL" for found in findings)
    passed = sum(found.status == "PASS" for found in findings)
    for found in findings:
        print(found.line())
    print(f"table-check: {passed} passed, {failed} failed")
    return 1 if failed else 0
