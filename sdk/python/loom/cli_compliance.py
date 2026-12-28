"""`loom compliance export | verify | declassify`: an org's evidence pack, exported and
checked offline, and a person's governance decisions over labelled rows.

  loom compliance export --from 2026-01-01 --to 2026-01-31
  loom compliance export --from 2026-01-01 --to 2026-01-31 --check
  loom compliance verify evidence-acme-20260101-20260201.zip
  loom compliance declassify --namespace eng --run run-1 --drop legal --dry-run

`export` asks `compliance.export` for the plan (the window as the pack covers it and each
file's size estimate), prints it, then streams the pack from POST /v1/compliance/pack into
the file through `<file>.partial`, renamed once the stream ended. A date --from starts at
that day's 00:00 UTC and a date --to covers its whole day; a time is taken as given, UTC
when it names no zone. --check stops after the plan. Org admin of the org, or platform
admin for any org (--org). A plan the server made without a --sections or --read-rows
it was sent prints only `not applied by this server: <field>; try again after the
upgrade` on standard error, and no pack is written. Exit 0 when written, 1 on a refusal,
a server out of reach, a plan made without a field sent or a file that could not be
written, 2 when the stream was cut short (the partial file is deleted).

`verify` needs no login, no configuration and no network: it checks the manifest's
signature under the pack's key history (or the keys --trusted-key pins), the manifest's
digest and every file's digest and size. Exit 0 verified, 1 altered or signed by another
key, 2 incomplete or unreadable.

`declassify` (`loom.cli_declassify`) removes namespaces from the labels of a target's
labelled rows, or marks a run's Declared complete writes reviewed, after a dry run (`loom
compliance declassify --help`).

The operator's `loom compliance verify-chain` is a server command: it checks the audit
checkpoint chain with database access, and is not part of this family.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from datetime import UTC, date, datetime, timedelta
from typing import Any, Final

from loom import cli_declassify
from loom.compliance_verify import verify_pack

SECTIONS: Final = (
    "audit",
    "reads_summary",
    "erasures",
    "grants",
    "bots",
    "credentials",
    "governance",
    "residency",
    "canaries",
)
_UNITS: Final = ("KiB", "MiB", "GiB", "TiB")
EXIT_OK, EXIT_REFUSED, EXIT_CUT = 0, 1, 2


def readable_bytes(n: int) -> str:
    """'812 KiB', '1.4 GiB': binary units, one decimal from MiB up."""
    if n < 1024:
        return f"{n} B"
    value = float(n)
    for i, unit in enumerate(_UNITS):
        value /= 1024
        if value < 1024 or unit == _UNITS[-1]:
            return f"{value:.0f} {unit}" if i == 0 else f"{value:.1f} {unit}"
    raise AssertionError("unreachable")


def _bound(text: str, *, end: bool) -> datetime:
    try:
        day = date.fromisoformat(text)
    except ValueError:
        at = datetime.fromisoformat(text.replace("Z", "+00:00"))
        return at if at.tzinfo is not None else at.replace(tzinfo=UTC)
    start = datetime(day.year, day.month, day.day, tzinfo=UTC)
    return start + timedelta(days=1) if end else start


def window_of(from_: str, to: str) -> tuple[datetime, datetime]:
    """[since, until) of --from and --to: a date --from starts at its 00:00 UTC, a date
    --to ends at the next day's 00:00 UTC (until is exclusive, so the day is covered); a
    time is taken as given, UTC when it names no zone. ValueError for neither."""
    return _bound(from_, end=False), _bound(to, end=True)


def _when(text: str) -> str:
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).strftime("%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return text


def _filename(plan: dict[str, Any]) -> str:
    since = datetime.fromisoformat(str(plan["since"]).replace("Z", "+00:00"))
    until = datetime.fromisoformat(str(plan["until"]).replace("Z", "+00:00"))
    return f"evidence-{plan['org']}-{since:%Y%m%d}-{until:%Y%m%d}.zip"


def _sections(text: str) -> list[str]:
    names = [s.strip() for s in text.split(",") if s.strip()]
    wrong = [s for s in names if s not in SECTIONS]
    if wrong or not names:
        raise argparse.ArgumentTypeError(
            f"sections are {', '.join(SECTIONS)}; --read-rows adds the read-audit rows"
        )
    return list(dict.fromkeys(names))


def _datetime_arg(text: str) -> str:
    try:
        _bound(text, end=False)
    except ValueError as e:
        raise argparse.ArgumentTypeError(f"{text!r} is no date or ISO 8601 time") from e
    return text


def add_parser(sub: Any) -> None:
    from loom.cli_curator import _session_options

    p = sub.add_parser(
        "compliance",
        help="export an org's evidence pack, verify a pack offline, and declassify labelled rows",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    cmds = p.add_subparsers(dest="action", required=True, metavar="ACTION")
    export = cmds.add_parser(
        "export",
        help="write the org's evidence pack for a window to a file",
        description="Ask compliance.export for the pack's plan, print the window and each "
        "file's size estimate, then stream the pack from /v1/compliance/pack into the file. "
        "A plan the server made without a --sections or --read-rows it was sent prints only "
        "`not applied by this server: <field>; try again after the upgrade` on standard "
        "error, and no pack is written. Exit 0 when written, 1 on a refusal, a server out "
        "of reach, a plan made without a field sent or a file that could not be written, "
        "2 when the stream was cut short.",
    )
    export.add_argument(
        "--from",
        dest="from_",
        required=True,
        type=_datetime_arg,
        metavar="DATE",
        help="window start: a date (its 00:00 UTC) or an ISO 8601 time",
    )
    export.add_argument(
        "--to",
        required=True,
        type=_datetime_arg,
        metavar="DATE",
        help="window end: a date (the whole day is covered) or an ISO 8601 time (excluded)",
    )
    export.add_argument(
        "--sections",
        type=_sections,
        metavar="A,B",
        help=f"the sections, of {', '.join(SECTIONS)} (default: every section)",
    )
    export.add_argument(
        "--read-rows",
        action="store_true",
        help="add the read-audit rows file after the summary (default: the summary only)",
    )
    export.add_argument(
        "--out", metavar="FILE", help="the pack's file (default: the server's name)"
    )
    export.add_argument("--check", action="store_true", help="print the plan only; write no file")
    export.add_argument(
        "--json", action="store_true", help="print the plan, with path and bytes once written"
    )
    _session_options(export)
    verify = cmds.add_parser(
        "verify",
        help="check a pack offline: its signature, manifest and every file",
        description="Check an evidence pack with no login, configuration or network. Exit 0 "
        "verified, 1 altered or signed by another key, 2 incomplete or unreadable.",
    )
    verify.add_argument("pack", metavar="PACK", help="the pack's zip file")
    verify.add_argument(
        "--trusted-key",
        action="append",
        default=[],
        metavar="VKEY",
        help="a verifier key the signature must be by (repeatable; default: the pack's "
        "key history)",
    )
    cli_declassify.add_declassify_parser(cmds)


def run(args: argparse.Namespace, base_url: str | None) -> int:
    """Run `loom compliance`; its exit code."""
    if args.action == "declassify":
        return cli_declassify.run_declassify(args, base_url)
    if args.action == "verify":
        result = verify_pack(args.pack, trusted_keys=tuple(args.trusted_key))
        print(result.message, file=sys.stdout if result.code == 0 else sys.stderr)
        return result.code
    return asyncio.run(_export(args, base_url))


def _print_plan(plan: dict[str, Any]) -> None:
    print(f"Window: {_when(str(plan['since']))} to {_when(str(plan['until']))} (the end excluded)")
    for estimate in plan.get("sections") or []:
        print(f"  {estimate['section']}: about {readable_bytes(int(estimate['bytes']))}")
    print(
        f"About {readable_bytes(int(plan['estimated_bytes']))} of at most "
        f"{readable_bytes(int(plan['max_bytes']))}"
    )


async def _export(args: argparse.Namespace, base_url: str | None) -> int:
    from loom import cli_output
    from loom.cli_curator import _session
    from loom.compliance import PackIncomplete
    from loom.errors import LoomError

    since, until = window_of(args.from_, args.to)
    args.namespace = None
    try:
        async with _session(args, base_url, quiet=True) as agent:
            plan = await agent.compliance.plan(
                org=args.org or None,
                since=since,
                until=until,
                sections=args.sections,
                read_rows=args.read_rows,
            )
            # The op has no row of `APPLIED_FIELDS`, so the transport passes a plan made
            # without a field sent; its pack would be another than the one asked for.
            sent = [name for name in ("sections", "read_rows") if getattr(args, name)]
            if (code := cli_output.refuse_unapplied(plan, sent)) is not None:
                return code
            if not args.json:
                _print_plan(plan)
            if args.check:
                if args.json:
                    print(json.dumps(plan, indent=2))
                else:
                    cli_output.print_notes(plan)
                return EXIT_OK
            exported = await agent.compliance.export(args.out or _filename(plan), plan=plan)
    except PackIncomplete as e:
        print(f"loom compliance export: {e}", file=sys.stderr)
        return EXIT_CUT
    except LoomError as e:
        cli_output.report("compliance export", e, args)
        return EXIT_REFUSED
    except OSError as e:  # the local file: a full disk, a directory not writable
        print(f"loom compliance export: {e}", file=sys.stderr)
        return EXIT_REFUSED
    if args.json:
        print(json.dumps(exported, indent=2))
    else:
        # `verify` reads the file alone and takes no session option.
        verify = cli_output.printed_command(["loom", "compliance", "verify", exported["path"]], [])
        print(f"Wrote {exported['path']} ({readable_bytes(exported['bytes'])}).")
        print(f"Check it with: {verify}")
        cli_output.print_notes(exported)
    return EXIT_OK
