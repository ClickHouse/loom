"""`loom contracts check | report`: a deployment's consumer census of its bots' ops held
against this build's stable contracts (server/operations/consumer_census.py). `check` reads
the file alone; `report` also reads each bot's calls in the ledger."""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict
from pathlib import Path
from typing import TYPE_CHECKING, Any

from server.cli._ch import ClickHouseUnreachable, reads, run_connected

if TYPE_CHECKING:
    from server.core.ch import CHClient
    from server.operations.consumer_census import ConsumerCensus, OpCalls

# The exit code of a census that cannot be loaded and of a ledger that cannot be read;
# 1 is a finding.
EXIT_UNREAD = 2
DAYS_DEFAULT = 14
DAYS_MAX = 90  # not a setting: one report's reach into the ledger


def register_contracts_cli(sub: Any) -> None:
    p_contracts = sub.add_parser(
        "contracts", help="Hold a census of bots' operations against the stable contracts."
    )
    contracts = p_contracts.add_subparsers(dest="subcommand", required=True)
    p_check = contracts.add_parser(
        "check",
        help="Check a census file against this build's operations, with no connection. Exits "
        "1 with a line per finding, such as an experimental op called at run time with no "
        "disposition.",
    )
    _add_census(p_check)
    p_check.set_defaults(func=_cmd_check)
    p_report = contracts.add_parser(
        "report",
        help="List each op every census bot called in its org, from the ledger, with its "
        "maturity, disposition and verdict. Exits 1 when a migrated bot's calls have a "
        "finding, and 2 when the ledger cannot be read.",
    )
    _add_census(p_report)
    p_report.add_argument(
        "--days",
        type=_days,
        default=DAYS_DEFAULT,
        help=f"How far back the ledger is read, 1 to {DAYS_MAX} days",
    )
    p_report.add_argument("--principal", metavar="NAME", help="Report this bot alone")
    p_report.add_argument("--json", action="store_true", help="One JSON document on stdout")
    p_report.set_defaults(func=_cmd_report)


def _add_census(p: argparse.ArgumentParser) -> None:
    p.add_argument(
        "--census", required=True, type=Path, metavar="FILE", help="The census, a YAML file"
    )


def _days(text: str) -> int:
    try:
        value = int(text)
    except ValueError:
        value = 0
    if not 1 <= value <= DAYS_MAX:
        raise argparse.ArgumentTypeError(f"must be an integer from 1 to {DAYS_MAX}")
    return value


def _load(path: Path) -> ConsumerCensus | None:
    from server.operations.consumer_census import load

    try:
        return load(path)
    except (OSError, ValueError) as e:
        print(f"  ✗ {e}", file=sys.stderr)
        return None


def _cmd_check(args: argparse.Namespace) -> int:
    from server.operations.consumer_census import check
    from server.operations.registry import OPERATIONS_BY_NAME

    if (census := _load(args.census)) is None:
        return EXIT_UNREAD
    findings = check(census, ops=OPERATIONS_BY_NAME)
    for finding in findings:
        print(finding.line())
    return 1 if findings else 0


def _cmd_report(args: argparse.Namespace) -> int:
    from server.insights.store.principal_calls import principal_op_calls
    from server.operations.consumer_census import OpCalls, judge_calls
    from server.operations.registry import OPERATIONS_BY_NAME

    if (census := _load(args.census)) is None:
        return EXIT_UNREAD
    principals = [p for p in census.principals if args.principal in (None, p.principal)]
    if not principals:
        print(f"  ✗ {args.census}: no principal {args.principal}", file=sys.stderr)
        return EXIT_UNREAD

    async def _read(ch: CHClient) -> list[list[OpCalls]]:
        read: list[list[OpCalls]] = []
        for p in principals:
            rows = await principal_op_calls(ch, org=p.org, bot=p.principal, days=args.days)
            read.append([OpCalls(*row) for row in rows])
        return read

    # Every bot is read before anything is printed: a failed read prints no report.
    try:
        calls = run_connected(_read, org_free=reads("reads the call ledger"))
    except ClickHouseUnreachable as e:
        return _unread(str(e).lstrip(" ✗"))
    except Exception as e:  # noqa: BLE001 — a ledger not read exits 2, never an empty report
        return _unread(f"{type(e).__name__}: {e}")
    failed = False
    document: list[dict[str, Any]] = []
    for p, called in zip(principals, calls, strict=True):
        rows, findings = judge_calls(p, called, ops=OPERATIONS_BY_NAME)
        failed = failed or (p.migrated and bool(findings))
        for finding in findings:
            # Before its cutover a bot's findings are warnings.
            print(finding.line() if p.migrated else f"warning: {finding.line()}", file=sys.stderr)
        if args.json:
            document.append(
                {
                    "principal": p.principal,
                    "org": p.org,
                    "migrated": p.migrated,
                    "rows": [row.as_dict() for row in rows],
                    "findings": [asdict(finding) for finding in findings],
                }
            )
        else:
            for row in rows:
                print(row.line())
    if args.json:
        print(json.dumps({"days": args.days, "principals": document}, indent=2))
    return 1 if failed else 0


def _unread(reason: str) -> int:
    print(f"the call ledger could not be read: {reason}", file=sys.stderr)
    return EXIT_UNREAD
