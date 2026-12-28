"""A version 2 mapping's removals: the turn retires a copy on what its reader reports of a
removal only once the claim names the word that proves it, `removal_evidence` for a
tombstone or the mapped not-found answer and `complete_enumeration` for a copy a complete
listing leaves unnamed; a turn that qualifies the spec itself needs its own report to
prove the word too, and the last commit of such a turn that a live check ended carries
`absence_retires: false` when that report does not prove `complete_enumeration`. The
conformance harness proves both words on such a mapping's recording, fails
`removal_evidence` for one that reads a transient fault as gone, and reads no listed
tombstone as a misread of a listing."""

from __future__ import annotations

import asyncio
import dataclasses
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from conformance_fakes import outcome, qualified, subject
from loom_source_worker.conformance.fake_upstream import Faults, Recorded
from loom_source_worker.conformance.harness import Subject
from loom_source_worker.sync import COMPLETE_ENUMERATION, CONTRACT_V2, REMOVAL_EVIDENCE
from loom_source_worker.sync_binding import SyncBinding
from loom_source_worker.sync_types import ReaderError, SourceReader
from mapped_fakes import (
    Caller,
    PageTools,
    errored,
    page_record,
    structured,
    tool_call,
    tool_mapping,
    tool_reader,
)
from test_sync_engine import _Backend, _Clock, _Server, _turn

# The claim's `proven`: a server one release behind names none.
_PROOFS = [
    pytest.param(None, False, id="named-none"),
    pytest.param(["listing"], False, id="unproven"),
    pytest.param(["listing", REMOVAL_EVIDENCE], True, id="proven"),
]


async def _synced(raw: dict[str, Any], pages: PageTools, proven: list[str] | None) -> _Server:
    """The server after one turn of `raw` over `pages`, holding `d1` at a revision the
    listing no longer names and `d2` at the one it names."""
    server = _Server()
    server.proven = proven
    server.hold("d1", "r0", "Text d1.")
    server.hold("d2", "r1", "Text d2.")
    await _turn(server, _Backend(tool_reader(Caller(pages), raw)))
    return server


@pytest.mark.parametrize(("proven", "retires"), _PROOFS)
async def test_a_listed_tombstone_retires_a_copy_only_once_proven(
    proven: list[str] | None, retires: bool
) -> None:
    """Fails when an item the listing marks removed retires its copy before the claim
    names `removal_evidence`, or keeps it once the claim does."""
    raw = tool_mapping()
    raw["list"]["tombstone"] = {"path": "$.state", "equals": ["deleted"]}
    pages = PageTools([])
    listed = [{"id": "d1", "rev": "r1", "state": "deleted"}, {"id": "d2", "rev": "r1"}]
    pages.answers["list"] = lambda arguments: structured({"data": listed, "next_token": None})
    server = await _synced(raw, pages, proven)
    assert server.observed() == ([("d1", "gone")] if retires else [])
    assert ("d1" in server.copies) is not retires and "d2" in server.copies


@pytest.mark.parametrize(("proven", "retires"), _PROOFS)
async def test_a_fetched_tombstone_retires_a_copy_only_once_proven(
    proven: list[str] | None, retires: bool
) -> None:
    """Fails when a record its fetch marks removed retires its copy before the claim
    names `removal_evidence`, or keeps it, counted failed, once the claim does."""
    raw = tool_mapping()
    raw["fetch"]["tombstone"] = {"path": "$.state", "equals": ["archived"]}
    pages = PageTools(["d1", "d2"])
    pages.answers["get"] = lambda arguments: structured({**page_record("d1"), "state": "archived"})
    server = await _synced(raw, pages, proven)
    assert server.observed() == ([("d1", "gone")] if retires else [])
    assert server.commits[-1].get("failed_reasons", {}) == ({} if retires else {"not_found": 1})


@pytest.mark.parametrize(("proven", "retires"), _PROOFS)
async def test_the_mapped_not_found_answer_retires_a_copy_only_once_proven(
    proven: list[str] | None, retires: bool
) -> None:
    """Fails when the not-found answer a version 2 mapping declares retires a copy before
    the claim names `removal_evidence`, or when the turn asks the upstream again about
    it before then."""
    raw = tool_mapping()
    raw["removed"] = {
        "mode": "fetch_not_found",
        "not_found": {"is_error": True, "text_prefix": "Gone"},
    }
    pages = PageTools(["d1", "d2"])
    pages.answers["get"] = lambda arguments: errored("Gone: d1")
    tools = Caller(pages)
    server = _Server()
    server.proven = proven
    server.hold("d1", "r0", "Text d1.")
    await _turn(server, _Backend(tool_reader(tools, raw)))
    assert server.observed() == ([("d1", "gone")] if retires else [])
    asked = [arguments for name, arguments in tools.calls if name == "get"]
    assert len(asked) == (2 if retires else 1) + 1  # and the fetch of d2


@pytest.mark.parametrize(
    ("proven", "retires"),
    [
        pytest.param(None, False, id="named-none"),
        pytest.param(["listing", REMOVAL_EVIDENCE], False, id="unproven"),
        pytest.param(["listing", COMPLETE_ENUMERATION], True, id="proven"),
    ],
)
async def test_a_complete_listing_retires_what_it_leaves_unnamed_only_once_proven(
    proven: list[str] | None, retires: bool
) -> None:
    """Fails when a copy a version 2 mapping's complete listing no longer names is
    retired before the claim names `complete_enumeration`, or kept once it does."""
    server = _Server()
    server.proven = proven
    server.hold("old", "r1", "Text old.")
    await _turn(server, _Backend(tool_reader(Caller(PageTools(["one"])), tool_mapping())))
    assert server.observed() == ([("old", "absent")] if retires else [])


# What a mapping's recording lists after the first page, and the fetches it answers, in
# the epoch after `c` was removed.
_Removal = tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]
_SCOPE = "space"
_KEPT = {"a": structured(page_record("a"))}


def _listed_tombstone(raw: dict[str, Any]) -> _Removal:
    raw["list"]["tombstone"] = {"path": "$.state", "equals": ["deleted"]}
    return [{"id": "c", "rev": "r2", "state": "deleted"}], _KEPT


def _fetched_tombstone(raw: dict[str, Any]) -> _Removal:
    raw["fetch"]["tombstone"] = {"path": "$.state", "equals": ["archived"]}
    archived = structured({**page_record("c"), "state": "archived"})
    return [{"id": "c", "rev": "r2"}], {**_KEPT, "c": archived}


def _not_found(prefix: str) -> Callable[[dict[str, Any]], _Removal]:
    """A mapping whose not-found answer is an error that starts with `prefix`."""

    def declare(raw: dict[str, Any]) -> _Removal:
        raw["removed"] = {
            "mode": "fetch_not_found",
            "not_found": {"is_error": True, "text_prefix": prefix},
        }
        return [], {**_KEPT, "c": errored(f"{prefix}: no page has the id c")}

    return declare


# One exchange of a recording: the tool called, its arguments and its result.
_Call = tuple[str, dict[str, Any], dict[str, Any]]
# The tools of the pages server as `mapped_fakes.tool` defines them, so the mapping's
# pinned digests match.
_TOOLS = [
    {
        "name": name,
        "inputSchema": {"type": "object"},
        "outputSchema": {"type": "object"},
        "annotations": {"readOnlyHint": True},
    }
    for name in ("list", "get")
]


def _write(
    pair: Path,
    raw: dict[str, Any],
    words: list[str],
    epochs: dict[str, list[_Call]],
    expect: dict[str, Any],
) -> None:
    """A spec of the mapping `raw`, claiming `words`, with its recording under `pair`:
    each epoch's exchanges, in the manifest's order, and what the criteria expect."""
    for epoch, calls in epochs.items():
        folder = pair / "fixtures" / epoch
        folder.mkdir(parents=True)
        (folder / "tools.json").write_text(json.dumps(_TOOLS))
        for n, (name, arguments, result) in enumerate(calls, 1):
            exchange = {
                "name": name,
                "arguments": arguments,
                "result": {"isError": False, **result},
            }
            (folder / f"{name}-{n}.json").write_text(json.dumps(exchange))
    manifest = {
        "version": 1,
        "transport": "mcp",
        "scope": _SCOPE,
        "epochs": list(epochs),
        # A replayed reader reads its clock here, past every time the recording lists.
        "clock": "2026-03-05T12:00:00+00:00",
        "expect": expect,
    }
    (pair / "fixtures" / "manifest.json").write_text(json.dumps(manifest))
    spec = {"mapping": raw, "scope": _SCOPE, "words": words}
    (pair / "spec.json").write_text(json.dumps(spec))


def _list_call(
    asked: dict[str, Any], items: list[dict[str, Any]], after: str | None = None
) -> _Call:
    """A call of `list` of the scope with `asked`, answered `items` and the cursor `after`."""
    return "list", {"space": _SCOPE, **asked}, structured({"data": items, "next_token": after})


def _recorded(pair: Path, declare: Callable[[dict[str, Any]], _Removal]) -> None:
    """A spec of the mapping `declare` makes, claiming both proof words, with its recording
    under `pair`: `e0` lists `a` and `b`, then `c`; in `e1`, `c` was removed."""
    raw = tool_mapping()
    rest, read = declare(raw)
    first = [{"id": "a", "rev": "r1"}, {"id": "b", "rev": "r1"}]
    removals = {"e0": ([{"id": "c", "rev": "r1"}], {}), "e1": (rest, read)}
    epochs = {
        epoch: [
            _list_call({}, first, "2"),
            _list_call({"cursor": "2"}, last),
            *(("get", {"id": document_id}, result) for document_id, result in records.items()),
        ]
        for epoch, (last, records) in removals.items()
    }
    expect = {"ids": ["a", "b", "c"], "deleted": "c", "unchanged": ["a"]}
    _write(pair, raw, [REMOVAL_EVIDENCE, COMPLETE_ENUMERATION], epochs, expect)


@pytest.mark.parametrize(
    "declare",
    [
        pytest.param(_listed_tombstone, id="listed-tombstone"),
        pytest.param(_fetched_tombstone, id="fetched-tombstone"),
        pytest.param(_not_found("Gone"), id="not-found"),
    ],
)
async def test_the_harness_proves_a_version_2_mappings_removals(
    tmp_path: Path, declare: Callable[[dict[str, Any]], _Removal]
) -> None:
    """Fails when the conformance harness cannot prove `removal_evidence` or
    `complete_enumeration` for a version 2 mapping that declares its removals: the turn
    would retire nothing such a mapping reports, ever."""
    _recorded(tmp_path, declare)
    result = await qualified(subject(tmp_path))
    assert outcome(result, REMOVAL_EVIDENCE) == ("proven", "")
    assert outcome(result, COMPLETE_ENUMERATION) == ("proven", "")


async def test_a_not_found_answer_an_outage_matches_proves_no_removal(tmp_path: Path) -> None:
    """Fails when a version 2 mapping whose not-found answer an upstream's 503 matches as
    well is proven: a lookup that fails for a moment must not read as a removal."""
    _recorded(tmp_path, _not_found("Error"))
    result = await qualified(subject(tmp_path))
    assert outcome(result, REMOVAL_EVIDENCE) == ("failed", "transient_gone:server_error")


def _at(second: int) -> str:
    return f"2026-03-02T10:00:{second:02d}Z"


def _item(
    document_id: str, second: int, rev: str = "r1", *, deleted: bool = False
) -> dict[str, Any]:
    """A listed item modified at `second` past ten; `deleted` marks it removed."""
    item = {"id": document_id, "rev": rev, "modified": _at(second)}
    return {**item, "state": "deleted"} if deleted else item


def _recorded_tombstones(pair: Path, words: list[str]) -> None:
    """A spec claiming `words` of a version 2 mapping whose changed-since listing marks a
    removed item with a tombstone and says when a cursor expired, with its recording:
    `e0` lists `a` and `b`, then `c`, `d` and `x`, removed before; `e1`, changed since,
    the edit of `b`; `ew`, written while a listing was between its pages, the edit of
    `c`, the removal of `d` and the insert of `e`; `ex` answers the cursor of `e0`
    expired, then lists as `e0` does under its own cursor."""
    raw = tool_mapping()
    since = {"$value": "since"}
    raw["list"] |= {
        **tool_call("list", space={"$value": "scope"}, cursor={"$value": "cursor"}, since=since),
        "modified_path": "$.modified",
        "changed_since": True,
        "lag_s": 0,
        "tombstone": {"path": "$.state", "equals": ["deleted"]},
        "expired_cursor": {"is_error": True, "text_prefix": "Cursor expired"},
    }

    first, rest = [_item("a", 1), _item("b", 2)], [_item("c", 3), _item("d", 4)]
    earlier = [_item("x", 0, deleted=True)]
    written = [_item("c", 6, "r2"), _item("d", 7, deleted=True)]
    epochs = {
        "e0": [_list_call({}, first, "2"), _list_call({"cursor": "2"}, rest + earlier)],
        "e1": [_list_call({"since": _at(4)}, [_item("b", 5, "r2")])],
        "ew": [
            _list_call({"cursor": "2"}, written + earlier),
            _list_call({"since": _at(6)}, [*written, _item("e", 8)]),
        ],
        "ex": [
            ("list", {"space": _SCOPE, "cursor": "2"}, errored("Cursor expired: list again")),
            _list_call({}, first, "x2"),
            _list_call({"cursor": "x2"}, rest + earlier),
        ],
    }
    expect = {
        "ids": ["a", "b", "c", "d"],
        "edited": "b",
        "unchanged": ["a"],
        "concurrent": {"inserted": ["e"], "edited": ["c"], "deleted": ["d"]},
        "expired_epoch": "ex",
    }
    _write(pair, raw, words, epochs, expect)


@pytest.mark.parametrize(
    "words",
    [
        pytest.param(["listing", "list_changes"], id="removal-unclaimed"),
        pytest.param(["listing", "list_changes", REMOVAL_EVIDENCE], id="removal-claimed"),
    ],
)
async def test_a_listed_tombstone_is_no_misread_of_a_listing(
    tmp_path: Path, words: list[str]
) -> None:
    """Fails when the harness reads the id of a tombstone a version 2 listing reports gone
    as a misread: one listed again after an expired cursor would fail `listing`, and one
    listed across a resumed listing's boundary `list_changes`, whatever the spec claims
    of its removals."""
    _recorded_tombstones(tmp_path, words)
    result = await qualified(subject(tmp_path))
    assert outcome(result, "listing") == ("proven", "")
    assert outcome(result, "list_changes") == ("proven", "")


class _Qualifying(_Backend):
    """A backend that binds the mapping `raw` over `tools`. The harness qualifies the
    spec recorded under `pair`, and its live checks read `raw` over `tools`, the upstream
    the turn reads."""

    def __init__(self, raw: dict[str, Any], tools: Caller, pair: Path) -> None:
        super().__init__(tool_reader(tools, raw))
        self.raw, self.tools, self.pair = raw, tools, pair

    def qualification_plan(self, binding: SyncBinding) -> Subject:
        recorded = subject(self.pair)

        async def make_reader(upstream: Recorded | None, faults: Faults) -> SourceReader:
            if upstream is None:
                return tool_reader(self.tools, self.raw)
            return await recorded.make_reader(upstream, faults)

        return dataclasses.replace(recorded, make_reader=make_reader)


def _unlisting(pair: Path) -> None:
    """A recording on which `complete_enumeration` fails: the manifest expects an id, `z`,
    that no listing names."""
    _recorded(pair, _listed_tombstone)
    manifest_file = pair / "fixtures" / "manifest.json"
    manifest = json.loads(manifest_file.read_text())
    manifest["expect"]["ids"].append("z")
    manifest_file.write_text(json.dumps(manifest))


# What the upstream lists of the two copies the server holds: `d1` marked removed, or not
# named at all.
_TOMBSTONED = [{"id": "d1", "rev": "r1", "state": "deleted"}, {"id": "d2", "rev": "r1"}]
_UNNAMED = [{"id": "d2", "rev": "r1"}]


def _rate_limited(arguments: dict[str, Any]) -> dict[str, Any]:
    """The upstream's answer to `list`: its rate limit."""
    raise ReaderError("rate_limited")


async def _qualifying_turn(
    pair: Path, word: str, listing: Callable[[dict[str, Any]], dict[str, Any]]
) -> _Server:
    """The server after a turn that qualifies the spec recorded under `pair` before it
    lists, with the claim naming `word` proven and the upstream answering `list` with
    `listing`. The turn binds a mapping whose listing marks a removed item, and the
    server holds `d1` at a revision no listing names and `d2` at the one it names."""
    raw = tool_mapping()
    raw["list"]["tombstone"] = {"path": "$.state", "equals": ["deleted"]}
    pages = PageTools([])
    pages.answers["list"] = listing
    server = _Server()
    server.proven = ["listing", word]
    server.features = [CONTRACT_V2]
    server.qualify = {"reason": "request"}
    server.hold("d1", "r0", "Text d1.")
    server.hold("d2", "r1", "Text d2.")
    # The harness reads the turn's deadline on the event loop's clock: the turn's clock
    # starts at the loop's time.
    clock = _Clock()
    clock.t = asyncio.get_running_loop().time()
    await _turn(server, _Qualifying(raw, Caller(pages), pair), clock=clock)
    return server


def _judged(commit: dict[str, Any]) -> dict[str, tuple[str, str]]:
    """Each word of the report `commit` carries, with its outcome and reason."""
    return {r["word"]: (r["outcome"], r["reason"]) for r in commit["qualification"]["results"]}


@pytest.mark.parametrize(
    ("word", "record", "listed", "judged", "retired"),
    [
        pytest.param(
            REMOVAL_EVIDENCE,
            lambda pair: _recorded(pair, _not_found("Error")),
            _TOMBSTONED,
            ("failed", "transient_gone:server_error"),
            [],
            id="removal-evidence-failed",
        ),
        pytest.param(
            COMPLETE_ENUMERATION,
            _unlisting,
            _UNNAMED,
            ("failed", "not_complete"),
            [],
            id="complete-enumeration-failed",
        ),
        pytest.param(
            REMOVAL_EVIDENCE,
            lambda pair: _recorded(pair, _listed_tombstone),
            _TOMBSTONED,
            ("proven", ""),
            [("d1", "gone")],
            id="removal-evidence-proven",
        ),
        pytest.param(
            COMPLETE_ENUMERATION,
            lambda pair: _recorded(pair, _listed_tombstone),
            _UNNAMED,
            ("proven", ""),
            [("d1", "absent")],
            id="complete-enumeration-proven",
        ),
    ],
)
async def test_a_turn_that_qualifies_its_spec_retires_only_on_a_word_its_own_report_proves(
    tmp_path: Path,
    word: str,
    record: Callable[[Path], None],
    listed: list[dict[str, Any]],
    judged: tuple[str, str],
    retired: list[tuple[str, str]],
) -> None:
    """Fails when a turn whose reader lists `d1` marked removed, or leaves it unnamed,
    retires that copy while the qualification the turn ran itself failed the word that
    proves the removal, or keeps it while that report proves the word: a claim proven
    before, of a spec whose upstream now answers an outage as a removal, would retire
    copies on that answer until a later claim dropped the word."""
    record(tmp_path)
    server = await _qualifying_turn(
        tmp_path, word, lambda arguments: structured({"data": listed, "next_token": None})
    )
    assert _judged(server.commits[-1])[word] == judged
    assert server.observed() == retired


async def test_the_last_commit_of_a_turn_a_live_check_ended_gates_absence_on_its_report(
    tmp_path: Path,
) -> None:
    """Fails when the last commit of a turn that a live check ended, at the upstream's
    rate limit, carries a report that fails `complete_enumeration`, which the claim named
    proven, without `absence_retires: false`: a retirement the share guard held for the
    source would stay held until the next turn."""
    _unlisting(tmp_path)
    server = await _qualifying_turn(tmp_path, COMPLETE_ENUMERATION, _rate_limited)
    last = server.commits[-1]
    judged = _judged(last)
    assert judged[REMOVAL_EVIDENCE] == ("failed", "live:reader:rate_limited")
    assert judged[COMPLETE_ENUMERATION] == ("failed", "not_complete")
    assert (last["error"], last.get("absence_retires")) == ("rate_limited", False)
    assert server.observed() == []
