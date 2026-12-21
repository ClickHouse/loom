"""`loom-source-sync qualify`: prove the capability words a spec claims, on its recorded
fixtures (`--offline`) and then against its upstream (`--live`), or print the digest a
spec pins its fixtures by (`--fixtures-digest`).

    loom-source-sync qualify --offline (--profile FILE | --mapping FILE) [--namespace NS]
        [--item ID] [--json]
    loom-source-sync qualify --live --profile FILE [--namespace NS] [--item ID] [--json]
    loom-source-sync qualify --fixtures-digest DIR

The spec is read as the source it serves: `--namespace` and `--item` name what its
assignment names, which a reader that serves only the namespaces and items its profile
lists checks (the `table` reader). A recording whose manifest names its own `scope` is
read as that item. A read mapping is qualified on its recording alone, since its live
stage runs on its host's turn; one the complexity budget or the format refuses prints
the reason a host's run stops on it, and one with no block prints its digest and that
it loads. It reads no settings file, calls no Loom op and prints no fixture or upstream
text: a reason is a code. Exit 0 when every claimed word is proven, a mapping with no
block included, since it claims none; 1 when one failed; 2 for a usage error, a spec
that cannot be read or is refused, a profile with no `conformance` block, or a mapping
with a feature this worker does not run.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import NamedTuple, NoReturn

from .._startup import read_file
from ..host_backend import READER, HostBackend
from ..mapping import Mapping, digest, load
from ..mapping_budget import MAX_SPEC_BYTES, MappingRefused
from ..mapping_read import unsupported
from ..service_backend import PROFILE_BYTES, ServiceBackend, parse_profile
from ..sync_binding import SyncBinding
from ..sync_types import ReaderError
from .fixtures import FixtureRefused, fixtures_digest
from .harness import QUALIFY_BUDGET_S, CapabilityResult, Stage, Subject, qualify

PROG = "loom-source-sync qualify"
_DESCRIPTION = (
    "Prove the capability words a spec's conformance block claims: --offline on its "
    "recorded fixtures, --live on them and then against its upstream. Exit 0 when every "
    "claimed word is proven (a read mapping with no conformance block claims none), 1 when "
    "one failed, 2 for a usage error, a spec that cannot be qualified here, or a profile "
    "with no conformance block."
)
# What a read mapping that loads with no `conformance` block prints after its digest.
_LOADS = "the mapping loads, and holds no conformance block to qualify"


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
    spec = parser.add_mutually_exclusive_group()
    spec.add_argument("--profile", type=Path, metavar="FILE", help="a service reader profile")
    spec.add_argument("--mapping", type=Path, metavar="FILE", help="a read mapping, offline only")
    parser.add_argument(
        "--namespace", default="", metavar="NS", help="the namespace the source is assigned in"
    )
    parser.add_argument("--item", default="", metavar="ID", help="the item the source lists")
    parser.add_argument("--json", action="store_true", help="print the report as JSON")
    parser.set_defaults(run=run)


class _Unclaimed(NamedTuple):
    """A read mapping that loads and holds no `conformance` block: it claims no word."""

    spec_digest: str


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


def _binding(args: argparse.Namespace, reader: str, spec_digest: str) -> SyncBinding:
    """A turn's binding names its source; one qualified here names only the namespace
    and item its assignment will."""
    return SyncBinding(
        org="",
        namespace=args.namespace,
        name="",
        source_id="",
        reader=reader,
        profile_digest=spec_digest,
        ref="",
        generation=1,
        selection="listed",
        changed_since=False,
        items=(args.item,) if args.item else (),
    )


async def _report(subject: Subject, stage: Stage) -> CapabilityResult:
    deadline = asyncio.get_running_loop().time() + QUALIFY_BUDGET_S
    return await qualify(subject, stage=stage, deadline=deadline, now=lambda: datetime.now(UTC))


async def _profile_report(args: argparse.Namespace, stage: Stage) -> CapabilityResult | str:
    """The report of the profile, or why it cannot be qualified."""
    try:
        profile = parse_profile(read_file(args.profile, PROFILE_BYTES))
        backend = ServiceBackend([profile])
    except (OSError, ValueError, TypeError, RecursionError):
        return "the profile cannot be read"
    try:
        subject = backend.qualification_plan(_binding(args, profile.reader, profile.digest))
        if subject is None:
            return "the profile holds no conformance block, or its reader does not run here"
        return await _report(subject, stage)
    finally:
        await backend.aclose()


def _read_mapping(path: Path) -> Mapping:
    """The mapping at `path`; a file past the budget's size is refused by its rule
    before it is read."""
    try:
        raw = read_file(path, MAX_SPEC_BYTES)
    except OSError:
        if path.is_file() and path.stat().st_size > MAX_SPEC_BYTES:
            raise MappingRefused("size", "$") from None
        raise
    return load(raw)


async def _offline(*_: object) -> NoReturn:
    """A host function of a backend that allows no connection: never called."""
    raise ReaderError("tool_not_allowed")


async def _mapping_report(args: argparse.Namespace) -> CapabilityResult | _Unclaimed | str:
    """The offline report of the mapping, its digest when it claims no word, or why it
    cannot be qualified. A host backend that holds the mapping and allows no connection
    builds the subject a host's turn qualifies, so only the recording is read."""
    try:
        mapping = _read_mapping(args.mapping)
    except MappingRefused as e:
        return str(e)
    except ValueError as e:
        # The reason a host's run stops on the file. It echoes no value: the format's
        # errors hide their input, a key written twice is named by its key path, and
        # bad JSON names none.
        return f"the mapping is refused: {e}"
    except OSError:
        return "the mapping cannot be read"
    if missing := unsupported(mapping):
        return f"this worker does not run {', '.join(missing)}"
    spec_digest = digest(mapping)
    backend = HostBackend(
        _offline,
        _offline,
        mappings={spec_digest: mapping},
        allowed_refs=frozenset(),
        home_namespace=args.namespace,
    )
    subject = backend.qualification_plan(_binding(args, READER, spec_digest))
    if subject is None:
        return _Unclaimed(spec_digest)
    return await _report(subject, "offline")


def run(args: argparse.Namespace) -> int:
    if args.fixtures_digest is not None:
        try:
            print(fixtures_digest(args.fixtures_digest))
        except FixtureRefused as e:
            return _usage(f"fixtures refused: {e.rule}")
        return 0
    stage: Stage = "live" if args.live else "offline"
    if args.mapping is not None:
        if stage == "live":
            return _usage("a read mapping qualifies live on its host's turn")
        result = asyncio.run(_mapping_report(args))
    elif args.profile is not None:
        result = asyncio.run(_profile_report(args, stage))
    else:
        return _usage("name the spec: --profile FILE or --mapping FILE")
    if isinstance(result, str):
        return _usage(result)
    if isinstance(result, _Unclaimed):
        if args.json:
            print(json.dumps({"conformance": None, "spec_digest": result.spec_digest}))
        else:
            print(f"spec {result.spec_digest}  {_LOADS}")
        return 0
    _printed(result, args.json)
    return 0 if result.declared_proven() else 1
