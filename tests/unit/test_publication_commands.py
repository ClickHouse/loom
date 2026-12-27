"""The commands that publish what they read to people no per-item check runs for: a bundle
committed to a repository, a pull request's description, a repository's instruction files
(`publication_commands.json`). Each read such a command makes serves no row that carries a
per-item item: a bulk read sends `include_per_item: false`, and a rendered block takes no
field and serves none (`server.core.per_item_scope`).

The table lists each command's source and the reads it posts with the field it sends. A
source's reads are the census ops of class bulk or rendered that it names; one the table
leaves out, or names as another class, fails. `loom export` is run against a stand-in
through its real client, so the field is checked as sent; `loom import` sends no field,
since its reads of its target reach no bundle. The scheduled copy reads the source only
through `loom export`."""

from __future__ import annotations

import argparse
import ast
import json
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from server.cli import okf as cli_okf
from server.core.per_item_scope import FIELD, CensusClass
from server.operations.content import CENSUS
from tests.unit.cli_notes import okf_client_over
from tests.unit.okf_fakes import TOKEN, FakeLoom, bundle, entry

ROOT = Path(__file__).resolve().parents[2]
TABLE: list[dict[str, Any]] = json.loads(
    (Path(__file__).parent / "publication_commands.json").read_text()
)
# Where publication commands live: every source here that names a bulk or rendered read
# is a row of the table.
SCANNED = (
    "server/cli/okf.py",
    "sdk/python/loom/cli_pr_decisions.py",
    "integrations/*/bin/*.mjs",
)
# What a read of each class sends: `false` on a bulk read, nothing on a rendered one.
SENT = {CensusClass.BULK: False, CensusClass.RENDERED: None}
_QUOTED = re.compile(r"""["'`]([a-z_]+(?:\.[a-z_]+)+)["'`]""")


def _names(path: Path) -> set[str]:
    """The string literals a source holds: Python constants by its syntax tree, a
    script's quoted words."""
    text = path.read_text(encoding="utf-8")
    if path.suffix != ".py":
        return set(_QUOTED.findall(text))
    return {
        node.value
        for node in ast.walk(ast.parse(text))
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
    }


def _reads(path: Path) -> dict[str, CensusClass]:
    """The bulk and rendered census ops a source names, with their class."""
    return {name: cls for name in _names(path) if (cls := CENSUS.get(name)) in SENT}


def _sources() -> Iterator[Path]:
    for pattern in SCANNED:
        yield from sorted(ROOT.glob(pattern))


def test_every_source_that_names_a_bulk_or_rendered_read_is_in_the_table() -> None:
    """Fails when a scanned source posts a bulk or rendered read and the table does not
    name it, or names a source that no longer exists."""
    listed = {row["source"] for row in TABLE}
    named = {str(p.relative_to(ROOT)) for p in _sources() if _reads(p)}
    assert named - listed == set(), "add each to tests/unit/publication_commands.json"
    assert all((ROOT / source).is_file() for source in listed)


@pytest.mark.parametrize("row", TABLE, ids=lambda row: row["source"])
def test_each_read_sends_what_its_class_asks(row: dict[str, Any]) -> None:
    """Fails when a command's reads differ from what its source names, or a read is
    listed with a field its class does not take: a publication command posts no read
    that serves per-item content."""
    reads = _reads(ROOT / row["source"])
    assert set(row["reads"]) == set(reads)
    assert {op: SENT[cls] for op, cls in reads.items()} == row["reads"]


def test_only_the_export_posts_a_bulk_read() -> None:
    """Fails when another publication command posts a bulk read: only the export's field
    is checked as sent (below), so a new one needs a check of its own."""
    bulk = {row["source"] for row in TABLE if False in row["reads"].values()}
    assert bulk == {"server/cli/okf.py"}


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
    export = next(row for row in TABLE if row["command"] == "loom export")
    assert sent.requests and {op for op, _ in sent.requests} <= set(export["reads"])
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
