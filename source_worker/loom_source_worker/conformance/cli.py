"""`loom-source-sync qualify`: prove the capability words a spec claims, on its recorded
fixtures (`--offline`) and then against its upstream (`--live`), print the digest a
spec pins its fixtures by (`--fixtures-digest`), or run the MCP conformance suite
against an MCP endpoint (`--mcp-conformance`).

    loom-source-sync qualify --offline (--profile FILE | --mapping FILE) [--namespace NS]
        [--item ID] [--json]
    loom-source-sync qualify --live --profile FILE [--namespace NS] [--item ID] [--json]
    loom-source-sync qualify --fixtures-digest DIR
    loom-source-sync qualify --mcp-conformance DIR --url URL [--credential-file FILE]
        [--json]

The spec is read as the source it serves: `--namespace` and `--item` name what its
assignment names, which a reader that serves only the namespaces and items its profile
lists checks (the `table` reader). A recording whose manifest names its own `scope` is
read as that item. A spec first passes the checks of `spec-check`, and one that does not
prints each finding. A read mapping is qualified on its recording alone, since its live
stage runs on its host's turn, and one with no block prints its digest and that it
loads. It reads no settings file, calls no Loom op and prints no upstream text but what
a field profile lets leave: a reason is a code. A spec with a field profile shows, after
its offline report, the first record of its recording as it would leave the worker:
the put's title, link, tags and text, control characters escaped, and what the profile
dropped and redacted. A proven `person_listing` line ends its outcome with whether
enumeration is complete. A spec that declares a link pattern shows the pattern's check on
its fixtures after the words, as a `link_pattern` line, and with `--json` as a top-level
`link_pattern_check`: its rule and the fixture file it broke on, never a link or an id.
Exit 0 when every claimed word is proven and a declared link pattern passed, a mapping
with no block included, since it claims none; 1 when one failed; 2 for a usage error, a
spec that cannot be read or is refused, a profile with no `conformance` block, or a
mapping with an HTTP request, which a host's channel does not send: its profile is
qualified instead.

`--mcp-conformance DIR` runs the read-only scenarios of the MCP conformance suite
installed in DIR (`npm ci` in `source_worker/conformance-suite/`, which needs node)
against the MCP endpoint at the https `--url`, through a loopback relay that adds the
bearer token `--credential-file` holds and sends no tool call (`mcp_relay`), and prints
the check `mcp_conformance`: exit 0 when it passed, 1 when it failed, 2 for a usage
error or a suite that could not run. With `--json`, what the suite printed, which names
the scenario that failed and can carry the server's text, is kept in a new file only its
owner may read, whose path the JSON names as `output`; without it, it is discarded.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import NamedTuple, NoReturn

from .. import spec_check
from .._startup import read_token
from .._syntax import escaped_for_terminal
from ..host_backend import READER, HostBackend
from ..mapping import digest
from ..mapping_budget import MAX_SPEC_BYTES
from ..mapping_read import transport
from ..service_backend import PROFILE_BYTES, ServiceBackend
from ..spec_check import Finding
from ..sync import text_put
from ..sync_binding import SyncBinding
from ..sync_types import Profiled, ReaderError, SyncDocument
from .fake_upstream import NO_FAULTS, FixtureMiss
from .fixtures import FixtureRefused, FixtureSet, fixtures_digest
from .harness import QUALIFY_BUDGET_S, CapabilityResult, CheckResult, Stage, Subject, qualified
from .mcp_suite import CHECK, LIVE_SCENARIOS, run_suite
from .watermark import STEPS

PROG = "loom-source-sync qualify"
_DESCRIPTION = (
    "Prove the capability words a spec's conformance block claims: --offline on its "
    "recorded fixtures, --live on them and then against its upstream; a declared link "
    "pattern is checked on the fixtures. Exit 0 when every claimed word is proven and the "
    "link pattern passed (a read mapping with no conformance block claims none), 1 when "
    "one failed, 2 for a usage error, a spec that cannot be qualified here, or a profile "
    "with no conformance block. --mcp-conformance runs the read-only scenarios of the MCP "
    "conformance suite against the MCP endpoint at --url, through a loopback relay that "
    "holds its token: exit 0 when the check passed, 1 when it failed, 2 for a usage error "
    "or a suite that could not run."
)
# What a read mapping that loads with no `conformance` block prints after its digest.
_LOADS = "the mapping loads, and holds no conformance block to qualify"
# A proven `person_listing`'s flag, after its outcome.
_ENUMERATION = {True: "enumeration complete", False: "enumeration incomplete"}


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
    stage.add_argument(
        "--mcp-conformance",
        type=Path,
        metavar="DIR",
        help="run the read-only scenarios of the MCP conformance suite installed in DIR "
        "against --url",
    )
    spec = parser.add_mutually_exclusive_group()
    spec.add_argument("--profile", type=Path, metavar="FILE", help="a service reader profile")
    spec.add_argument("--mapping", type=Path, metavar="FILE", help="a read mapping, offline only")
    parser.add_argument(
        "--namespace", default="", metavar="NS", help="the namespace the source is assigned in"
    )
    parser.add_argument("--item", default="", metavar="ID", help="the item the source lists")
    parser.add_argument("--url", metavar="URL", help="the MCP endpoint --mcp-conformance runs at")
    parser.add_argument(
        "--credential-file",
        type=Path,
        metavar="FILE",
        help="the bearer token --mcp-conformance's requests carry",
    )
    parser.add_argument("--json", action="store_true", help="print the report as JSON")
    parser.set_defaults(run=run)


class _Unclaimed(NamedTuple):
    """A read mapping that loads and holds no `conformance` block: it claims no word."""

    spec_digest: str


class _Report(NamedTuple):
    """A spec's report, and the lines that show its first recorded record leaving the
    worker."""

    result: CapabilityResult
    leaving: list[str]


def _usage(*messages: str) -> int:
    for message in messages:
        print(f"{PROG}: error: {message}", file=sys.stderr)
    return 2


def _line(name: str, outcome: str, reason: str, fixture: str) -> str:
    line = f"{name:<22} {outcome} {reason}".rstrip()
    return f"{line}  ({fixture})" if fixture else line


def _printed(result: CapabilityResult, as_json: bool) -> None:
    check = result.link_pattern_check()
    if as_json:
        shown = result.wire()
        if check is not None:
            shown["link_pattern_check"] = check
        print(json.dumps(shown, sort_keys=True))
        return
    print(f"spec {result.spec_digest}  stage {result.stage}")
    for word in result.results:
        if word.outcome != "not_claimed":
            line = _line(word.word, word.outcome, word.reason, "")
            if word.enumeration_complete is not None:
                line += f" · {_ENUMERATION[word.enumeration_complete]}"
            print(f"{line}  ({word.fixture})" if word.fixture else line)
    if check is not None:
        print(_line("link_pattern", check["outcome"], check["reason"], check["fixture"]))


def _passed(result: CapabilityResult) -> bool:
    """Whether every claimed word is proven and a declared link pattern passed."""
    check = result.link_pattern()
    return result.declared_proven() and (check is None or check.outcome == "passed")


def _binding(
    args: argparse.Namespace, reader: str, spec_digest: str, *, mirrored: bool = False
) -> SyncBinding:
    """A turn's binding names its source; one qualified here names only the namespace
    and item its assignment will, and whether that assignment is `mirrored`."""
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
        access="mirrored" if mirrored else "namespace",
    )


async def _report(subject: Subject, stage: Stage, *, leaving: bool) -> _Report:
    """The subject's report and, with `leaving`, the lines that show its first recorded
    record leaving the worker, read from the fixtures the report read."""
    deadline = asyncio.get_running_loop().time() + QUALIFY_BUDGET_S
    try:
        result, fixtures = await qualified(
            subject, stage=stage, deadline=deadline, now=lambda: datetime.now(UTC), steps=STEPS
        )
        if not leaving or fixtures is None:
            return _Report(result, [])
        return _Report(result, await _leaving(subject, fixtures, deadline))
    finally:
        await subject.aclose()


async def _leaving(subject: Subject, fixtures: FixtureSet, deadline: float) -> list[str]:
    """The lines that show the first record the first recorded epoch of `fixtures`
    lists as it would leave the worker, read by a reader with a field profile; none for
    a reader without one, or a recording that cannot be read. A record the profile
    refuses shows the code."""
    if not fixtures.epochs:
        return []
    head = "Leaving the worker (fixture record 1):"
    try:
        reader = await subject.make_reader(fixtures.epochs[0], NO_FAULTS)
        if not isinstance(reader, Profiled) or not reader.fields_digest:
            return []
        listed = None
        pages = reader.list_since(None, full=True, deadline=deadline)
        try:
            async for page in pages:
                if page.items:
                    listed = page.items[0]
                    break
        finally:
            close = getattr(pages, "aclose", None)
            if close is not None:
                await close()
        if listed is None:
            return []
        document = await reader.fetch(listed.id, deadline=deadline)
    except ReaderError as e:
        return [head, f"  nothing: {e.code}"]
    except FixtureMiss:
        return []
    return [head, *_shown(document), *_counted(reader)]


def _shown(document: SyncDocument) -> list[str]:
    """The put's title, link, tags and text, as the worker sends them, each control
    character and half of a surrogate pair escaped: the values are the upstream's,
    printed to a terminal."""
    sent = text_put(document, with_access=False, with_dates=False)
    lines = [f"  title: {sent['title']}"]
    if sent["source_link"]:
        lines.append(f"  link: {sent['source_link']}")
    if sent["tags"]:
        lines.append(f"  tags: {', '.join(sent['tags'])}")
    lines += ["  text:", *(f"    {line}" for line in document.text.splitlines())]
    return [escaped_for_terminal(line) for line in lines]


def _counted(reader: Profiled) -> list[str]:
    counts = reader.field_counts
    redactions = ", ".join(f"{form}={n}" for form, n in sorted(counts.redactions.items()))
    return [f"  dropped fields: {counts.fields_dropped}; redactions: {redactions or 'none'}"]


def _kept_output() -> Path:
    """A new file, which only its owner may read, to keep what the suite prints."""
    handle, name = tempfile.mkstemp(prefix="mcp-conformance-", suffix=".log")
    os.close(handle)
    return Path(name)


def _mcp_conformance(args: argparse.Namespace) -> int:
    """`--mcp-conformance`: the suite's live scenarios against `--url` through the
    relay, printed as the check `mcp_conformance`."""
    named_a_spec = args.profile is not None or args.mapping is not None
    if args.url is None or named_a_spec or args.namespace or args.item:
        return _usage("--mcp-conformance runs against --url URL alone")
    # Both load an HTTP server's modules: imported for this mode alone, so the sync
    # worker that registers `qualify` loads no listener.
    from ..mcp_client import MCPSourceError, endpoint_url
    from .mcp_relay import relay

    try:
        endpoint_url(args.url)
    except MCPSourceError:
        return _usage("--url is not an https URL the worker's MCP client sends to")
    try:
        token = "" if args.credential_file is None else read_token(args.credential_file)
    except OSError as e:
        return _usage(f"--credential-file: {e}")

    async def checked(output: Path | None) -> CheckResult:
        async with relay(args.url, token) as relayed:
            return await run_suite(
                relayed,
                suite_dir=args.mcp_conformance,
                scenarios=LIVE_SCENARIOS,
                baseline=None,
                output=output,
            )

    output = _kept_output() if args.json else None
    try:
        check = asyncio.run(checked(output))
    except OSError:
        # The relay could not listen, or the suite could not be started.
        check = CheckResult(CHECK, "not_run", "not_started")
    if args.json:
        # The check's fields as a report's `checks` carries them: this one names no fixture.
        shown = {"name": check.name, "outcome": check.outcome, "reason": check.reason}
        print(json.dumps({**shown, "output": str(output)}, sort_keys=True))
    else:
        print(f"{check.name} {check.outcome} {check.reason}".rstrip())
    return {"passed": 0, "failed": 1}.get(check.outcome, 2)


async def _profile_report(args: argparse.Namespace, stage: Stage) -> _Report | list[Finding] | str:
    """The report of the profile, the findings of the checks it fails, or why it cannot
    be qualified."""
    try:
        raw = spec_check.read(args.profile, PROFILE_BYTES)
    except OSError:
        return "the profile cannot be read"
    profile, findings = spec_check.check_profile(raw)
    if profile is None:
        return findings
    backend = ServiceBackend([profile])
    try:
        # A table whose rows carry their own access lists is assigned mirrored.
        mirrored = profile.config.get("access") == "per_document"
        binding = _binding(args, profile.reader, profile.digest, mirrored=mirrored)
        subject = backend.qualification_plan(binding)
        if subject is None:
            return "the profile holds no conformance block"
        return await _report(subject, stage, leaving=stage == "offline" and not args.json)
    finally:
        await backend.aclose()


async def _offline(*_: object) -> NoReturn:
    """A host function of a backend that allows no connection: never called."""
    raise ReaderError("tool_not_allowed")


async def _mapping_report(
    args: argparse.Namespace,
) -> _Report | _Unclaimed | list[Finding] | str:
    """The offline report of the mapping, its digest when it claims no word, the
    findings of the checks it fails, or why it cannot be qualified. A host backend that
    holds the mapping and allows no connection builds the subject a host's turn
    qualifies, so only the recording is read."""
    try:
        raw = spec_check.read(args.mapping, MAX_SPEC_BYTES)
    except OSError:
        return "the mapping cannot be read"
    mapping, findings = spec_check.check_mapping(raw)
    if mapping is None:
        return findings
    if transport(mapping) != "tool":
        return "a mapping with an HTTP request is qualified through its profile"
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
    return await _report(subject, "offline", leaving=not args.json)


def run(args: argparse.Namespace) -> int:
    if args.fixtures_digest is not None:
        try:
            print(fixtures_digest(args.fixtures_digest))
        except FixtureRefused as e:
            return _usage(f"fixtures refused: {e.rule}")
        return 0
    if args.mcp_conformance is not None:
        return _mcp_conformance(args)
    if args.url is not None or args.credential_file is not None:
        return _usage("--url and --credential-file run with --mcp-conformance")
    stage: Stage = "live" if args.live else "offline"
    if args.mapping is not None:
        if stage == "live":
            return _usage("a read mapping qualifies live on its host's turn")
        spec, result = args.mapping, asyncio.run(_mapping_report(args))
    elif args.profile is not None:
        spec, result = args.profile, asyncio.run(_profile_report(args, stage))
    else:
        return _usage("name the spec: --profile FILE or --mapping FILE")
    if isinstance(result, str):
        return _usage(result)
    if isinstance(result, list):
        return _usage(*(f"{spec}: {finding.line()}" for finding in result))
    if isinstance(result, _Unclaimed):
        if args.json:
            print(json.dumps({"conformance": None, "spec_digest": result.spec_digest}))
        else:
            print(f"spec {result.spec_digest}  {_LOADS}")
        return 0
    _printed(result.result, args.json)
    for line in result.leaving:
        print(line)
    return 0 if _passed(result.result) else 1
