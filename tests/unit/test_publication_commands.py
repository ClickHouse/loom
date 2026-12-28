"""The commands that publish what they read to people no per-item check runs for: a bundle
committed to a repository, a pull request's description, a repository's instruction
files, a file a person downloads (`server.operations.per_item_census.CLIENT_COMMANDS`).
Each read such a command makes serves no row that carries a per-item item: a bulk read
sends `include_per_item: false`, and a rendered block takes no field and serves none
(`server.core.per_item_scope`).

The table lists each command's source, the bulk and rendered reads it posts with the
field it sends, and every other census op it posts with why no row that op serves reaches
what the command publishes. A source's reads are the census ops it names; one the table
leaves out, or names as another class, fails, and so does a scanned source that names one
and is neither a publication command nor one that shows what it reads only to the person
who runs it (`per_item_census.CALLER_COMMANDS`). `loom export` is run against a stand-in
through its real client, so the field is checked as sent; `loom import` sends no field,
since its reads of its target reach no bundle. The scheduled copy reads the source only
through `loom export`. The dashboard's snapshot download is read for the field here, and
`frontend/src/api/maintenance.snapshot.test.ts` checks it as sent and that the saved file
keeps none of the answer's counts."""

from __future__ import annotations

import argparse
import ast
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from server.cli import okf as cli_okf
from server.core.per_item_scope import FIELD, CensusClass
from server.operations.content import CENSUS
from server.operations.per_item_census import CALLER_COMMANDS, CLIENT_COMMANDS, Command
from tests.unit.cli_notes import okf_client_over
from tests.unit.okf_fakes import TOKEN, FakeLoom, bundle, entry

ROOT = Path(__file__).resolve().parents[2]
# Where client commands live: every source here that names a census op is a row of the
# table or a command for the person who runs it alone.
SCANNED = (
    "server/cli/okf.py",
    "sdk/python/loom/cli_pr_decisions.py",
    "integrations/*/bin/*.mjs",
)
# What a read of each class sends: `false` on a bulk read, nothing on a rendered one.
SENT = {CensusClass.BULK: False, CensusClass.RENDERED: None}
# A quoted op name, or its endpoint's path.
_QUOTED = re.compile(r"""["'`](?:/v1/)?([a-z_]+(?:\.[a-z_]+)+)["'`]""")
SNAPSHOT_DOWNLOAD = "frontend/src/api/maintenance.ts"


def _names(path: Path) -> set[str]:
    """The string literals a source holds, an endpoint's path as its op: Python constants
    by its syntax tree, a script's quoted words."""
    text = path.read_text(encoding="utf-8")
    if path.suffix != ".py":
        return set(_QUOTED.findall(text))
    return {
        node.value.removeprefix("/v1/")
        for node in ast.walk(ast.parse(text))
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
    }


def _reads(path: Path) -> dict[str, CensusClass]:
    """The census ops a source names, with their class."""
    return {name: cls for name in _names(path) if (cls := CENSUS.get(name))}


def _listed(path: Path) -> tuple[dict[str, bool | None], set[str]]:
    """What a command of the source must list: each bulk or rendered read with the field
    its class sends (`Command.reads`), and the other census ops (`Command.unpublished`)."""
    reads = _reads(path)
    return (
        {op: SENT[cls] for op, cls in reads.items() if cls in SENT},
        {op for op, cls in reads.items() if cls not in SENT},
    )


def _sources() -> Iterator[Path]:
    for pattern in SCANNED:
        yield from sorted(ROOT.glob(pattern))


def test_every_scanned_source_that_names_a_census_op_is_classified() -> None:
    """Fails when a scanned source posts a census op and is neither a publication command
    nor one for the person who runs it alone, is both, or a listed source no longer
    exists."""
    published = {c.source for c in CLIENT_COMMANDS}
    named = {str(p.relative_to(ROOT)) for p in _sources() if _reads(p)}
    assert named - published - CALLER_COMMANDS.keys() == set(), "classify each in per_item_census"
    assert published & CALLER_COMMANDS.keys() == set()
    assert all((ROOT / source).is_file() for source in published | CALLER_COMMANDS.keys())
    assert all(CALLER_COMMANDS.values())


@pytest.mark.parametrize("command", CLIENT_COMMANDS, ids=lambda c: c.source)
def test_each_read_sends_what_its_class_asks(command: Command) -> None:
    """Fails when a command's reads differ from what its source names, a read is listed
    with a field its class does not take, or another census op it posts says no reason:
    a publication command posts no read whose per-item content reaches what it
    publishes."""
    assert _listed(ROOT / command.source) == (command.reads, set(command.unpublished))
    assert all(command.unpublished.values())


def test_a_search_added_to_a_publication_command_is_caught(tmp_path: Path) -> None:
    """Fails when the check above misses a read a publication command posts and names no
    reason for: here a `memory.search` whose hits would reach a pull request's
    description."""
    command = next(c for c in CLIENT_COMMANDS if c.command == "loom-pr-decisions")
    source = tmp_path / "loom-pr-decisions.mjs"
    added = 'const hits = await post("memory.search", { query: block });\n'
    source.write_text((ROOT / command.source).read_text(encoding="utf-8") + added)
    published, other = _listed(source)
    assert published == command.reads
    assert other - set(command.unpublished) == {"memory.search"}


def test_only_the_export_and_the_snapshot_download_post_a_bulk_read() -> None:
    """Fails when another publication command posts a bulk read: only the export's and the
    snapshot download's fields are checked (below), so a new one needs a check of its own."""
    bulk = {c.source for c in CLIENT_COMMANDS if False in c.reads.values()}
    assert bulk == {"server/cli/okf.py", SNAPSHOT_DOWNLOAD}


def test_the_snapshot_download_posts_include_per_item_false() -> None:
    """Fails when the dashboard's snapshot download posts its read without
    `include_per_item: false`: a saved file reaches whoever it is handed to."""
    source = (ROOT / SNAPSHOT_DOWNLOAD).read_text(encoding="utf-8")
    call = re.search(r'post(?:<[^(]*>)?\("/v1/namespace\.snapshot", \{(?P<body>[^}]*)\}', source)
    assert call is not None
    assert re.search(rf"^\s*{FIELD}: false,$", call["body"], re.M), call["body"]


class _Sent:
    """A stand-in server that keeps each request as the client sent it."""

    def __init__(self, loom: FakeLoom) -> None:
        self.loom = loom
        self.requests: list[tuple[str, dict[str, Any]]] = []

    async def post(self, op: str, body: dict[str, Any]) -> dict[str, Any]:
        self.requests.append((op, body))
        return await self.loom.post(op, body)


@pytest.mark.parametrize(
    "flags",
    [
        (),
        ("--no-evidence",),
        ("--include-high",),
        ("--include-tombstoned",),
        ("--own",),
        ("--no-links",),
        ("--dry-run",),
    ],
)
def test_every_read_of_an_export_sends_include_per_item_false(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, flags: tuple[str, ...]
) -> None:
    """Fails when `loom export` sends a read without `include_per_item: false`, under any
    flag, or posts a read the table does not list."""
    loom = FakeLoom()
    loom.put("writer-a", "a", value="The queue drains nightly.", status="active")
    loom.put("writer-a", "b", value="The index rebuilds weekly.", status="active")
    loom.link("a", "b", "supports", author="x", why="")
    sent = _Sent(loom)
    okf_client_over(monkeypatch, sent, {})
    monkeypatch.setattr(cli_okf, "_server_build", lambda _url: "")
    parser = argparse.ArgumentParser()
    cli_okf.register_okf_cli(parser.add_subparsers())
    args = parser.parse_args(
        ["export", "--server-url", "http://loom", "--token", "t", "--org", "acme"]
        + ["--namespace", "dst", "--out", str(tmp_path / "b"), *flags]
    )
    assert int(args.func(args)) == 0
    export = next(c for c in CLIENT_COMMANDS if c.command == "loom export")
    assert sent.requests and {op for op, _ in sent.requests} <= set(export.reads)
    assert [
        (op, body.get(FIELD)) for op, body in sent.requests if body.get(FIELD) is not False
    ] == []


def test_an_import_reads_its_target_with_the_servers_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an import's bulk reads of its target send `include_per_item`: the
    export's field keeps per-item rows out of a bundle, and an import's reads decide what
    it writes, prunes and retracts in its target and reach no bundle. The bundle marks
    its links complete, so the import reads the target's links and, to prune, the
    caller's own."""
    edge = {"from_key": "a", "to_key": "b", "relation": "supports", "author": "x"}
    root = bundle(tmp_path / "b", [entry("a"), entry("b")], edges=[edge])
    sent = _Sent(FakeLoom())
    okf_client_over(monkeypatch, sent, {})
    parser = argparse.ArgumentParser()
    cli_okf.register_okf_cli(parser.add_subparsers())
    args = parser.parse_args(
        ["import", str(root), "--server-url", "http://loom", "--token", TOKEN, "--org", "acme"]
        + ["--namespace", "dst", "--agent", "okf-sync", "--prune"]
    )
    assert int(args.func(args)) == 0
    bulk = {op for op, cls in CENSUS.items() if cls is CensusClass.BULK}
    reads = [(op, body) for op, body in sent.requests if op in bulk]
    assert {op for op, _ in reads} == {"memory.list", "memory.bulk_get", "memory.export_evidence"}
    edge_reads = [body for op, body in reads if op == "memory.export_evidence"]
    assert {bool(body.get("own")) for body in edge_reads} == {False, True}
    assert not any(FIELD in body for _, body in reads)


def test_the_scheduled_copy_runs_the_export_command() -> None:
    """Fails when the scheduled copy reads the source other than through `loom export`,
    whose reads send the field."""
    cronjob = (ROOT / "deploy/okf-sync/cronjob.yaml").read_text()
    assert re.search(r'loom export --server-url "\$PRIVATE_URL"', cronjob)
    assert "/v1/" not in cronjob
