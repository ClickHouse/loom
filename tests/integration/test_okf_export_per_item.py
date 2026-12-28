"""`loom export` of a namespace that holds rows carrying per-item items, and
`loom import --prune` of its bundle, in this process over HTTP (`per_item_writes`): `eng`
holds bot w's two notes labelled with the copy `P`, whose list names x and l, and two rows
every reader of `eng` reads, one long enough to be stored as raw chunks too, joined by a
typed link; x signs in from the CLI, reads `P` and writes into `eng`.

Under any flag the bundle holds none of the labelled notes, x's row kept because it drew on
`P` and x's labelled revision of a key, though x's own login wrote the last two, and is
still marked complete: no concept, no raw chunk of the two long rows x wrote and no typed
link to or from any of them, while the readable rows travel with their chunks and their
link. Its summary line counts the four rows as restricted, and its output names no item. A
reader the list leaves out exports the same bundle and is told of no restricted row. An
export whose reads send no `include_per_item`, as an earlier release's do, reads as a bulk
read that sends no field: it carries the two rows x's own login wrote, as x's `memory.list`
without the field lists them, and none of bot w's. `loom import --prune` of the bundle
into another namespace writes none of those rows and withdraws the copy of a key an
earlier export carried before its current version was labelled. Once x discloses bot w's
labelled `pricing` from the dashboard, the next export carries it with its links and none
of the other rows. That each read of the export sends `include_per_item: false` is checked
as sent by `tests/unit/test_publication_commands.py`.

The CLI runs in a thread on its own event loop, and each request it sends is answered by
the server on the test's loop (`_cli_in_process.send_here`).
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import io
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from server.cli import okf as cli_okf
from server.core.per_item_scope import FIELD
from server.memory.domain import okf_evidence, okf_lint
from tests.integration._cli_in_process import Answer, send_here, served_by
from tests.integration.disclosure_world import (  # noqa: F401 — fixture reuse
    AGENT,
    ENG,
    SESSION,
    SHADOW,
    Disclosing,
    Writes,
    disclosing,
    kept_entries,
    per_item,
    served,
    writes,
)
from tests.integration.per_item_world import R1, ROWS
from tests.integration.per_item_writes import labelled_reads  # noqa: F401 — fixture reuse

pytestmark = pytest.mark.asyncio

COPY = "eng-copy"


def _restricted(rows: int) -> str:
    """What x's summary line ends with when the export left out `rows` rows that drew on
    `P`."""
    return f", {rows} rows that drew on items only some readers may open left out as restricted"


def _long(text: str) -> str:
    """`text` repeated past the room of a row's own excerpt, so `memory.set` also stores
    the value as raw chunks."""
    return " ".join(f"{text} Point {i} of the plan." for i in range(40))


# The rows every reader of `eng` reads, the first stored as raw chunks too.
PLAIN = {"office": _long("The office opens at eight."), "parking": "Parking is behind the office."}
# Bot w's notes, labelled with `P` (`per_item_world.ROWS`).
LABELLED = ("pricing", "roadmap")
# The text of x's labelled revision of `budget` and of x's kept row `launch`.
REVISED, KEPT = "The budget review moves to June.", "The launch waits for the pricing sign-off."


async def _loom(
    w: Any, monkeypatch: pytest.MonkeyPatch, token: str, *argv: str, answer: Answer | None = None
) -> tuple[int, str]:
    """`loom <argv>` against the server in this process with `token`, each request answered
    by `answer` (the server itself unless named): its exit code and standard output."""
    send_here(answer or served_by(w.http), monkeypatch)
    monkeypatch.setattr(cli_okf, "_server_build", lambda _url: "")
    parser = argparse.ArgumentParser()
    cli_okf.register_okf_cli(parser.add_subparsers())
    args = parser.parse_args(
        [*argv, "--server-url", "http://test", "--token", token, "--org", w.org]
    )
    printed: list[str] = []

    def run() -> int:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = int(args.func(args))
        printed.append(out.getvalue())
        return rc

    rc = await asyncio.to_thread(run)
    return rc, printed[0]


def _earlier(answer: Answer) -> Answer:
    """`answer` to each request with `include_per_item` taken out of its body, as an
    earlier release's export sends it."""

    async def without_field(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        body.pop(FIELD, None)
        sent = request.headers.multi_items()
        headers = [(k, v) for k, v in sent if k.lower() != "content-length"]
        return await answer(httpx.Request(request.method, request.url, headers=headers, json=body))

    return without_field


async def _export(
    world: Writes,
    monkeypatch: pytest.MonkeyPatch,
    who: str,
    out: Path,
    *flags: str,
    answer: Answer | None = None,
) -> tuple[dict[str, str], str]:
    """`who`'s export of `eng` into `out`: the bundle's files and the command's output."""
    rc, printed = await _loom(
        world.w, monkeypatch, world.w.tokens[who], "export", "--namespace", ENG,
        "--out", str(out), *flags, answer=answer,
    )  # fmt: skip
    assert rc == 0, printed
    return okf_lint.read_bundle(out), printed


def _keys(files: dict[str, str]) -> set[str]:
    return {c.memory_key for c in cli_okf._walk_bundle(files)}


async def _plain_rows(world: Writes) -> None:
    """The rows every reader of `eng` reads: bot w's writes outside its run, which read
    nothing but the target."""
    for key, text in PLAIN.items():
        body = {"namespace": ENG, "agent": AGENT, "memory_key": key, "value": text, "labels": []}
        assert (await world.w.ok("w", "memory.set", body))["input_namespaces"] == []


async def _link(world: Writes, from_key: str, to_key: str) -> None:
    body = {"namespace": ENG, "from_key": from_key, "to_key": to_key, "relation": "related_to"}
    assert (await world.w.ok("w", "memory.link", body))["linked"] is True


def _links(files: dict[str, str]) -> dict[str, set[str]]:
    """The keys each concept of the bundle links to through its `relates_to`."""
    concepts = cli_okf._walk_bundle(files)
    key_at = {c.path: c.memory_key for c in concepts}
    return {
        c.memory_key: {key_at.get(e["path"], e["path"]) for e in c.relates_to} for c in concepts
    }


async def _live_keys(world: Writes, who: str, namespace: str, **more: Any) -> set[str]:
    body = {"namespace": namespace, "agent": "*", "user_id": "*", "session_id": "*"}
    listed = await world.w.ok(who, "memory.list", {**body, "limit": 100, **more})
    return {str(e["memory_key"]) for e in listed["entries"]}


async def test_the_export_carries_no_row_that_drew_on_an_item_until_it_is_disclosed(
    disclosing: Disclosing,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    mint_test_token: Any,
    tmp_path: Path,
) -> None:
    world, w = disclosing.writes, disclosing.w
    await _plain_rows(world)
    # x's row of `budget`, written before x read any item: every reader of `eng` reads it.
    await world.ok("budget", "The budget review is in May.")
    first, _ = await _export(world, monkeypatch, "xw", tmp_path / "first")
    assert _keys(first) == {"budget", *PLAIN}
    w.tokens["importer"] = mint_test_token(
        org=w.org, namespaces=[COPY], roles=["writer"], subject="sa:okf-sync"
    )
    target = ("--namespace", COPY, "--agent", "okf-sync", "--prune")
    rc, printed = await _loom(
        w, monkeypatch, w.tokens["importer"], "import", str(tmp_path / "first"), *target
    )
    assert rc == 0, printed
    assert await _live_keys(world, "admin", COPY) == {"budget", *PLAIN}

    # x reads `P`: x's labelled revision of `budget` moves its current version from `eng`
    # into the shadow (`eng-copy` keeps the copy the import wrote), and x's next row is kept
    # for x.
    await world.read(w.item_p)
    revised = await world.ok("budget", _long(REVISED), per_item_outcome="labelled")
    launched = await world.ok("launch", _long(KEPT))
    assert revised["chunks_written"] > 0 and launched["chunks_written"] > 0
    (kept,) = await world.heads("launch")
    assert (kept["namespace"], kept_entries(kept["entries"])) == (SHADOW, ["user:x#kept"])
    assert {h["namespace"] for h in await world.heads("budget")} == {SHADOW, COPY}
    drawn = {"budget", "launch", *LABELLED}
    left = (REVISED, KEPT, *ROWS.values())
    await _link(world, "office", "parking")
    for key in sorted(drawn):
        await _link(world, "office", key)
        await _link(world, key, "parking")

    for flags in ((), ("--no-evidence",), ("--include-high",)):
        out = tmp_path / ("bundle" + "".join(flags))
        files, printed = await _export(world, monkeypatch, "xw", out, *flags)
        assert _keys(files) == set(PLAIN), flags
        assert okf_lint.generation_pointer(files)["complete"] is True, flags
        evidence = [t for rel, t in files.items() if okf_evidence.is_evidence_path(rel)]
        # The readable long row's chunks travel; none of x's two long rows do, and no raw
        # chunk or session digest names a row left out.
        assert bool(evidence) is ("--no-evidence" not in flags), flags
        assert not any(key in text for key in drawn for text in evidence), flags
        assert not any(t in text for t in left for text in files.values()), flags
        assert _links(files) == {"office": {"parking"}, "parking": set()}, flags
        assert printed.splitlines()[0].endswith(_restricted(len(drawn))), flags
        assert w.item_p.source_uri not in printed and w.item_p.mirror not in printed
    # The reads the export makes serve none of them, though x's own login wrote two; a bulk
    # read that sends no field serves those two.
    assert not drawn & await _live_keys(world, "xw", ENG, include_per_item=False)
    assert drawn & await _live_keys(world, "xw", ENG) == {"budget", "launch"}

    # r reads `eng` and `P`'s list leaves r out: the same bundle, and no count.
    files, printed = await _export(world, monkeypatch, "r", tmp_path / "as-r")
    assert "restricted" not in printed
    assert _keys(files) == set(PLAIN)
    assert okf_lint.generation_pointer(files)["complete"] is True
    assert not any(t in text for t in left for text in files.values())
    assert _links(files) == {"office": {"parking"}, "parking": set()}

    # x's export through an earlier release's reads, which send no field, carries the two
    # rows x's own login wrote and none of bot w's.
    earlier = _earlier(served_by(w.http))
    files, printed = await _export(world, monkeypatch, "xw", tmp_path / "earlier", answer=earlier)
    assert "restricted" in printed
    assert _keys(files) == {"budget", "launch", *PLAIN}
    assert okf_lint.generation_pointer(files)["complete"] is True
    text = "".join(files.values())
    assert REVISED in text and KEPT in text
    assert not any(t in text for t in ROWS.values())
    links = _links(files)
    assert not set(LABELLED) & {*links, *(k for keys in links.values() for k in keys)}

    # The import of x's bundle writes none of them and withdraws the copy of `budget`.
    rc, printed = await _loom(
        w, monkeypatch, w.tokens["importer"], "import", str(tmp_path / "bundle"), *target
    )
    assert rc == 0, printed
    assert await _live_keys(world, "admin", COPY) == set(PLAIN)

    # x, an admin of `eng` on `P`'s list, discloses bot w's labelled `pricing` from the
    # dashboard, which publishes it in place without its items: the next export carries it,
    # with its links, and still none of the others.
    disclosing.dashboard("x", ENG, R1, session=SESSION)
    # Asked for every row x's check admits: a read by key that names no client build
    # serves x's own rows that carry items, and bot w wrote this one.
    body = {"namespace": ENG, "agent": AGENT, "memory_key": "pricing", FIELD: True}
    await disclosing.disclose(str((await w.ok("xw", "memory.get", body))["memory_id"]))
    files, printed = await _export(world, monkeypatch, "xw", tmp_path / "disclosed")
    assert printed.splitlines()[0].endswith(_restricted(len(drawn) - 1))
    assert _keys(files) == {"pricing", *PLAIN}
    assert okf_lint.generation_pointer(files)["complete"] is True
    text = "".join(files.values())
    assert ROWS["pricing"] in text
    assert not any(t in text for t in (REVISED, KEPT, ROWS["roadmap"]))
    assert _links(files) == {
        "office": {"parking", "pricing"},
        "parking": set(),
        "pricing": {"parking"},
    }
