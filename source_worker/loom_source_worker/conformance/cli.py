"""`loom-source-sync qualify`: prove the capability words a spec claims, on its recorded
fixtures (`--offline`) and then against its upstream (`--live`), or print the digest a
spec pins its fixtures by (`--fixtures-digest`).

    loom-source-sync qualify (--offline | --live) --profile FILE [--namespace NS]
        [--item ID] [--json]
    loom-source-sync qualify --fixtures-digest DIR

The profile is read as the source it serves: `--namespace` and `--item` name what its
assignment names, which a reader that serves only the namespaces and items its profile
lists checks (the `table` reader). A recording whose manifest names its own `scope` is
read as that item. It reads no settings file, calls no Loom op and prints no fixture or
upstream text: a reason is a code. Exit 0 when every claimed word is proven, 1 when one
failed, 2 for a usage error, a profile that cannot be read or one with no `conformance`
block. The command reads a service profile; a read mapping's `conformance` block is
qualified by the worker that holds the mapping, in its turn.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

from .._startup import read_file
from ..service_backend import PROFILE_BYTES, ServiceBackend, parse_profile
from ..sync_binding import SyncBinding
from .fixtures import FixtureRefused, fixtures_digest
from .harness import QUALIFY_BUDGET_S, CapabilityResult, Stage, qualify

PROG = "loom-source-sync qualify"
_DESCRIPTION = (
    "Prove the capability words a profile's conformance block claims: --offline on its "
    "recorded fixtures, --live on them and then against its upstream. Exit 0 when every "
    "claimed word is proven, 1 when one failed, 2 for a usage error or a profile with no "
    "conformance block."
)


def add_parser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Register `qualify` on the entry point's subcommands."""
    parser = sub.add_parser(
        "qualify", help="prove a spec's capability words", description=_DESCRIPTION
    )
    stage = parser.add_mutually_exclusive_group(required=True)
    stage.add_argument("--offline", action="store_true", help="on the recorded fixtures alone")
    stage.add_argument("--live", action="store_true", help="on the fixtures, then live")
    stage.add_argument(
        "--fixtures-digest", type=Path, metavar="DIR", help="print a fixtures directory's digest"
    )
    parser.add_argument("--profile", type=Path, metavar="FILE", help="a service reader profile")
    parser.add_argument(
        "--namespace", default="", metavar="NS", help="the namespace the source is assigned in"
    )
    parser.add_argument("--item", default="", metavar="ID", help="the item the source lists")
    parser.add_argument("--json", action="store_true", help="print the report as JSON")
    parser.set_defaults(run=run)


def _usage(message: str) -> int:
    print(f"{PROG}: error: {message}", file=sys.stderr)
    return 2


def _printed(result: CapabilityResult, as_json: bool) -> None:
    if as_json:
        print(json.dumps(result.wire(), sort_keys=True))
        return
    print(f"spec {result.spec_digest}  stage {result.stage}")
    for word in result.results:
        if word.outcome != "not_claimed":
            line = f"{word.word:<22} {word.outcome} {word.reason}".rstrip()
            print(f"{line}  ({word.fixture})" if word.fixture else line)


async def _qualified(args: argparse.Namespace, stage: Stage) -> CapabilityResult | str:
    """The report of the profile, or why it cannot be qualified."""
    try:
        profile = parse_profile(read_file(args.profile, PROFILE_BYTES))
        backend = ServiceBackend([profile])
    except (OSError, ValueError, TypeError, RecursionError):
        return "the profile cannot be read"
    try:
        # A turn's binding names its source; one qualified here names only the namespace
        # and item its assignment will.
        binding = SyncBinding(
            org="",
            namespace=args.namespace,
            name="",
            source_id="",
            reader=profile.reader,
            profile_digest=profile.digest,
            ref="",
            generation=1,
            selection="listed",
            changed_since=False,
            items=(args.item,) if args.item else (),
        )
        subject = backend.qualification_plan(binding)
        if subject is None:
            return "the profile holds no conformance block, or its reader does not run here"
        deadline = asyncio.get_running_loop().time() + QUALIFY_BUDGET_S
        return await qualify(subject, stage=stage, deadline=deadline, now=lambda: datetime.now(UTC))
    finally:
        await backend.aclose()


def run(args: argparse.Namespace) -> int:
    if args.fixtures_digest is not None:
        try:
            print(fixtures_digest(args.fixtures_digest))
        except FixtureRefused as e:
            return _usage(f"fixtures refused: {e.rule}")
        return 0
    if args.profile is None:
        return _usage("name the profile: --profile FILE")
    stage: Stage = "live" if args.live else "offline"
    result = asyncio.run(_qualified(args, stage))
    if isinstance(result, str):
        return _usage(result)
    _printed(result, args.json)
    return 0 if result.declared_proven() else 1
