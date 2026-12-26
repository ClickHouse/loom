"""The backend and the run of a worker beside an account host, against a scripted host.

The host is two functions. They reach one upstream server, which is the reader
contract's scripted one, and Loom's op tool, behind which stands the engine tests'
scripted server: it checks every request against the wire fixture.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import math
from collections.abc import Awaitable
from pathlib import Path
from typing import Any

import pytest
from conformance_fakes import outcome, qualified
from loom_source_worker import sync
from loom_source_worker.conformance.fixtures import fixtures_digest
from loom_source_worker.host import (
    LOOM_OP_TOOL,
    LOOM_REF,
    MAX_MAPPINGS,
    PUT_HEADROOM_BYTES,
    HostLimits,
    HostState,
    RunSummary,
    load_mappings,
    run_once,
)
from loom_source_worker.host_backend import HostBackend
from loom_source_worker.mapping import Mapping, definition_digest, digest, load
from loom_source_worker.mapping_budget import MappingRefused
from loom_source_worker.sync_binding import SyncBinding
from loom_source_worker.sync_types import (
    ONE_DOCUMENT,
    ReaderError,
    StepSpent,
    ToolDefinition,
    ToolResult,
)
from loom_source_worker.upstream_http import Spacing
from mapped_fakes import Clock
from test_reader_contract import _mapping, _raw, _Upstream
from test_sync_engine import _NO_COUNTS, _ok, _refused, _Server

# What the host's gateway adds to a call; the worker is never given it.
_CREDENTIAL = "gateway-credential-0001"
_CREDENTIAL_KEYS = {"authorization", "token", "api_key", "password", "secret", "credential"}
_WAITING = {"namespace": "team", "name": "wiki", "status": "blocked", "reason": "x"}
_PAGES = [f"page-{n}" for n in range(1, 6)]


def _selected() -> dict[str, Any]:
    """The mapping without its listing: the source is its selected items."""
    raw = _raw()
    del raw["list"]
    return raw


_DIGEST = digest(_mapping())


class _Assigned(_Server):
    """The scripted server, whose one source is assigned as `source` says and is due
    for `due_turns` turns."""

    def __init__(self, **source: Any) -> None:
        super().__init__(selection=source.get("selection", "listed"))
        self.source = {"profile_digest": _DIGEST, **source}
        self.due_turns = 1

    def _claim(self, arguments: dict[str, Any]) -> ToolResult:
        answer = super()._claim(arguments)
        if answer.structured["status"] == "claimed":
            answer.structured["source"].update(self.source)
        return answer

    def _commit(self, arguments: dict[str, Any]) -> ToolResult:
        answer = super()._commit(arguments)
        if arguments["done"] and not answer.is_error:
            self.due_turns -= 1
            self.due = self.due_turns > 0
        return answer


class _ByMapping(_Assigned):
    """`_Assigned` with a source of each mapping in `left`, by digest, and the turns it
    has left: a claim answers the first of them it names with a turn left, and `none`
    once none has one, naming the source in `waiting` of each digest it named as
    waiting for a person, as the server does."""

    def __init__(self, left: dict[str, int], waiting: dict[str, dict[str, str]]) -> None:
        super().__init__()
        self.left, self.waiting = left, waiting
        self.due_turns = sum(left.values())

    def _claim(self, arguments: dict[str, Any]) -> ToolResult:
        named = arguments["profile_digests"]
        due = [key for key, left in self.left.items() if key in named and left > 0]
        if not due:
            waiting = [self.waiting[key] for key in named if key in self.waiting]
            return _ok({"status": "none", "retry_after_s": 45, "attention": waiting})
        self.source["profile_digest"] = due[0]
        return super()._claim(arguments)

    def _commit(self, arguments: dict[str, Any]) -> ToolResult:
        answer = super()._commit(arguments)
        if arguments["done"] and not answer.is_error:
            self.left[self.source["profile_digest"]] -= 1
        return answer


class _Host:
    """An account host: its two functions reach the upstream server `docs` and Loom's op
    tool. Its gateway adds the credential of a call, so no argument carries one."""

    def __init__(self, server: _Server) -> None:
        self.server, self.upstream = server, _Upstream()
        # Every call of the two functions, as it was sent.
        self.received: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []
        # What the tool listing, and the fetch of a document, raise.
        self.listing_raises: BaseException | None = None
        self.fetch_raises: dict[str, BaseException] = {}

    def upstream_calls(self) -> list[tuple[str, ...]]:
        """The listings and calls that were sent for the upstream server, in order."""
        sent: list[tuple[str, ...]] = []
        for function, args, _ in self.received:
            if function == "list_tools":
                sent.append((function,))
            elif args[0] != LOOM_REF:
                sent.append((function, args[1], args[2].get("id", "")))
        return sent

    async def list_tools(self, *args: Any, **kwargs: Any) -> list[ToolDefinition]:
        self.received.append(("list_tools", args, kwargs))
        (ref,) = args
        assert ref == "docs"
        if self.listing_raises is not None:
            raise self.listing_raises
        # The host's function is given no deadline: the reader holds the call to its own.
        return await self.upstream.list_tools(deadline=math.inf)

    async def call_tool(self, *args: Any, **kwargs: Any) -> ToolResult:
        self.received.append(("call_tool", args, kwargs))
        ref, tool, arguments = args
        if ref == LOOM_REF:
            assert tool == LOOM_OP_TOOL
            return await self.server.call_tool(arguments)
        assert ref == "docs"
        raised = self.fetch_raises.get(arguments.get("id", ""))
        if raised is not None:
            raise raised
        return await self.upstream.call_tool(tool, arguments, deadline=0.0)


def _mappings(tmp_path: Path, raw: dict[str, Any] | None = None) -> Path:
    directory = tmp_path / "mappings"
    directory.mkdir(exist_ok=True)
    (directory / "docs.json").write_text(json.dumps(raw or _raw()))
    return directory


async def _run(
    host: _Host,
    tmp_path: Path,
    *,
    allowed: frozenset[str] = frozenset({"docs"}),
    limits: HostLimits | None = None,
    raw: dict[str, Any] | None = None,
    state: HostState | None = None,
) -> RunSummary:
    return await run_once(
        call_tool=host.call_tool,
        list_tools=host.list_tools,
        mappings_dir=_mappings(tmp_path, raw),
        allowed_refs=allowed,
        org="acme",
        home_namespace="team",
        limits=limits or HostLimits(),
        state=state or HostState(),
    )


def _backend(
    host: _Host,
    *,
    allowed: frozenset[str] = frozenset({"docs"}),
    raw: dict[str, Any] | None = None,
) -> HostBackend:
    mapping = _mapping(raw)
    return HostBackend(
        host.call_tool,
        host.list_tools,
        mappings={digest(mapping): mapping},
        allowed_refs=allowed,
        home_namespace="team",
    )


def _binding(raw: dict[str, Any] | None = None, **changed: Any) -> SyncBinding:
    fields: dict[str, Any] = {
        "org": "acme",
        "namespace": "team",
        "name": "wiki",
        "source_id": "source-1",
        "reader": "mcp_mapped",
        "profile_digest": digest(_mapping(raw)),
        "ref": "docs",
        "generation": 3,
        "selection": "listed",
        "changed_since": False,
        "items": ("space",),
    }
    return SyncBinding(**{**fields, **changed})


async def _code(action: Any) -> str:
    with pytest.raises(ReaderError) as refused:
        await action
    return refused.value.code


def _keys(value: Any) -> set[str]:
    """Every object key in a JSON value, lower-cased."""
    if isinstance(value, dict):
        return {str(key).lower() for key in value}.union(*map(_keys, value.values()))
    if isinstance(value, list | tuple):
        return set().union(*map(_keys, value))
    return set()


@pytest.fixture(autouse=True)
def _no_unavailable_line_yet(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sync, "_unavailable_logged_at", None)


async def test_host_backend_never_sees_a_token(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    # Neither constructor has a place for a credential.
    assert list(inspect.signature(HostBackend).parameters) == [
        "call_tool",
        "list_tools",
        "mappings",
        "allowed_refs",
        "home_namespace",
        "call_timeout_s",
        "spacings",
        "clock",
        "sleep",
    ]
    assert list(inspect.signature(run_once).parameters) == [
        "call_tool",
        "list_tools",
        "mappings_dir",
        "allowed_refs",
        "org",
        "home_namespace",
        "limits",
        "state",
    ]
    server = _Assigned()
    server.due_turns = 2
    host = _Host(server)
    # A function of the host fails with its own text, which names what the gateway sent.
    host.fetch_raises["page-2"] = RuntimeError(f"401 for Authorization: Bearer {_CREDENTIAL}")

    failed = await _run(host, tmp_path, limits=HostLimits(turns=1))
    host.fetch_raises.clear()
    read = await _run(host, tmp_path)

    # The failure costs its page alone, which the next turn reads.
    assert [(turn.error, turn.failed_reasons) for turn in failed.turns] == [
        ("", {"upstream_unavailable": 1})
    ]
    assert [turn.counts["uploaded"] for turn in failed.turns + read.turns] == [4, 1]
    # Each function was given the connection, the tool and its arguments, and no more.
    assert {(name, len(args), len(kwargs)) for name, args, kwargs in host.received} == {
        ("list_tools", 1, 0),
        ("call_tool", 3, 0),
    }
    sent = [args for _, args, _ in host.received]
    assert not _keys(sent) & _CREDENTIAL_KEYS
    records = [record for record in caplog.records if record.name.startswith("loom_source")]
    logged = "\n".join(f"{record.getMessage()} {record.args!r}" for record in records)
    assert records and "RuntimeError" in logged
    # `caplog.text` is the formatted log: it holds a record's traceback, which the
    # record's message and arguments do not.
    for text in (json.dumps(sent), logged, caplog.text, repr(failed), repr(read)):
        assert _CREDENTIAL not in text and "Authorization" not in text
    # Nor does a log line hold a turn's claim or a document's text.
    assert "secret-claim" not in logged and "whole text" not in logged


@pytest.mark.parametrize("ref", ["wiki-2", LOOM_REF])
async def test_a_ref_outside_the_host_allowlist_is_refused_before_any_call(
    tmp_path: Path, ref: str
) -> None:
    server = _Assigned(ref=ref)
    host = _Host(server)

    # The route to Loom is no source, whatever the allow-list says.
    summary = await _run(host, tmp_path, allowed=frozenset({"docs", LOOM_REF}))

    assert [(turn.outcome, turn.error) for turn in summary.turns] == [("done", "tool_not_allowed")]
    # Nothing was read: not the upstream, and not what the source holds.
    assert [name for name, _ in server.requests] == ["claim", "commit", "claim"]
    assert host.upstream_calls() == []
    assert summary.attention == [_WAITING]


@pytest.mark.parametrize("ref", ["Docs", "-docs", "docs_1", "docs.1", "d" * 33, "", "docs\n"])
async def test_a_ref_that_fails_the_grammar_is_refused(ref: str) -> None:
    host = _Host(_Assigned())
    backend = _backend(host, allowed=frozenset({ref, "0-a", "d" * 32}))

    assert await _code(backend.bind(_binding(ref=ref))) == "tool_not_allowed"
    assert not await backend.still_bound(_binding(ref=ref))
    assert host.received == []
    # The bound is 32 characters, and a digit may lead.
    for allowed in ("0-a", "d" * 32):
        await backend.bind(_binding(ref=allowed))
        assert await backend.still_bound(_binding(ref=allowed))


async def test_a_host_worker_refuses_a_claim_for_another_namespace() -> None:
    host = _Host(_Assigned())
    backend = _backend(host)

    assert await _code(backend.bind(_binding(namespace="team-2"))) == "tool_not_allowed"
    assert host.received == []
    await backend.bind(_binding())


async def test_a_digest_the_host_does_not_hold_blocks_with_mapping_changed_and_retires_nothing(
    tmp_path: Path,
) -> None:
    server = _Assigned(profile_digest="e" * 64)
    host = _Host(server)
    server.hold("page-1", "r-1", "text")
    server.hold("page-9", "r-1", "text")

    summary = await _run(host, tmp_path)

    assert [(turn.outcome, turn.error, turn.retired) for turn in summary.turns] == [
        ("done", "mapping_changed", 0)
    ]
    assert [name for name, _ in server.requests] == ["claim", "commit", "claim"]
    assert sorted(server.copies) == ["page-1", "page-9"] and server.observed() == []
    assert host.upstream_calls() == []


@pytest.mark.parametrize(
    ("listing", "selection", "changed_since"),
    [
        (True, "selected", False),
        (False, "listed", False),
        (True, "listed", True),
        (False, "selected", True),
        (True, "all", False),
    ],
)
async def test_a_selection_the_held_mapping_does_not_serve_is_mapping_changed(
    listing: bool, selection: str, changed_since: bool
) -> None:
    host = _Host(_Assigned())
    raw = _raw() if listing else _selected()
    binding = _binding(raw, selection=selection, changed_since=changed_since)

    assert await _code(_backend(host, raw=raw).bind(binding)) == "mapping_changed"
    assert host.received == []


async def test_a_bound_reader_reads_the_claimed_scope_or_items_through_the_host() -> None:
    host = _Host(_Assigned())
    soon = asyncio.get_running_loop().time() + 30

    listed = await _backend(host).bind(_binding())
    pages = [page async for page in listed.list_since(None, full=True, deadline=soon)]
    assert [item.id for page in pages for item in page.items] == _PAGES
    assert host.received[:2] == [
        ("list_tools", ("docs",), {}),
        ("call_tool", ("docs", "list", {"space": "space"}), {}),
    ]

    chosen = _binding(_selected(), selection="selected", items=("page-2", "page-4"))
    selected = await _backend(host, raw=_selected()).bind(chosen)
    pages = [page async for page in selected.list_since(None, full=True, deadline=soon)]
    assert [item.id for page in pages for item in page.items] == ["page-2", "page-4"]
    assert (await selected.fetch("page-4", deadline=soon)).text == "The whole text of page 4."
    assert host.received[-1] == ("call_tool", ("docs", "get", {"id": "page-4"}), {})
    # A listed source names exactly one container.
    assert await _code(_backend(host).bind(_binding(items=("space", "other")))) == "protocol"


async def test_run_once_is_quiet_without_a_source_and_without_the_ops(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    server = _Assigned()
    host = _Host(server)

    # No mapping file: there is nothing to claim with, and nothing is sent.
    nothing = await run_once(
        call_tool=host.call_tool,
        list_tools=host.list_tools,
        mappings_dir=tmp_path / "absent",
        allowed_refs=frozenset({"docs"}),
        org="acme",
        home_namespace="team",
        limits=HostLimits(),
        state=HostState(),
    )
    assert nothing == RunSummary() and host.received == []

    # No source is due: one claim, which names the sources that wait for a person.
    server.due = False
    assert await _run(host, tmp_path) == RunSummary(attention=[_WAITING])
    assert [name for name, _ in server.requests] == ["claim"]

    # A server without the ops: every run says so, and the engine logs one line.
    server.serves = False
    for _ in range(3):
        assert await _run(host, tmp_path) == RunSummary(served=False)
    assert len(host.received) == 4 and host.upstream_calls() == []
    assert len([r for r in caplog.records if r.name.startswith("loom_source")]) == 1


async def test_a_file_that_is_no_mapping_and_a_mapping_past_the_bound_stop_the_run(
    tmp_path: Path,
) -> None:
    host = _Host(_Assigned())
    directory = _mappings(tmp_path)

    stray = directory / "notes.json"
    stray.write_text(json.dumps({"version": 1}))
    with pytest.raises(ValueError, match="^mapping notes.json is refused: "):
        await _run(host, tmp_path)
    stray.unlink()

    # A claim names 64 digests at most: `docs.json` and 63 more are the bound.
    for n in range(1, MAX_MAPPINGS + 1):
        assert len(load_mappings(directory)) == n
        raw = _raw()
        raw["limits"]["max_text_bytes"] += n
        (directory / f"docs-{n}.json").write_text(json.dumps(raw))
    with pytest.raises(ValueError):
        await _run(host, tmp_path)
    # Neither run reached a function of the host.
    assert host.received == []


async def test_run_once_runs_turns_until_nothing_is_due_or_its_bound(tmp_path: Path) -> None:
    server = _Assigned()
    server.due_turns = 3
    host = _Host(server)

    bounded = await _run(host, tmp_path, limits=HostLimits(turns=2))
    assert [turn.outcome for turn in bounded.turns] == ["done", "done"]
    # The bound ended the run: no claim asked what waits.
    assert server.claims == 2 and bounded.attention == []

    rest = await _run(host, tmp_path)
    assert [turn.counts["unchanged"] for turn in rest.turns] == [5]
    assert rest.attention == [_WAITING] and server.claims == 3

    # A turn the server ended stops the run: the next one claims again.
    server.due = True
    server.scripted["stored"] = [ToolResult({"code": "CLAIM_LOST"}, ["refused"], True)]
    lost = await _run(host, tmp_path)
    assert [turn.outcome for turn in lost.turns] == ["lost"] and server.claims == 4


async def test_a_server_turned_off_blocks_and_keeps_the_copies(tmp_path: Path) -> None:
    server = _Assigned()
    server.due_turns = 2
    host = _Host(server)
    first = await _run(host, tmp_path, limits=HostLimits(turns=1))
    assert [turn.counts["uploaded"] for turn in first.turns] == [5]
    read = host.upstream_calls()

    # The host turned the server off: its ref left the allow-list.
    second = await _run(host, tmp_path, allowed=frozenset())

    assert [(turn.error, turn.retired) for turn in second.turns] == [("tool_not_allowed", 0)]
    assert server.commits[-1]["error"] == "tool_not_allowed" and server.commits[-1]["done"]
    assert sorted(server.copies) == _PAGES and server.observed() == []
    assert host.upstream_calls() == read


async def test_a_result_the_channel_refuses_for_size_is_too_large(tmp_path: Path) -> None:
    server = _Assigned()
    host = _Host(server)
    host.fetch_raises["page-2"] = ReaderError("too_large")

    (turn,) = (await _run(host, tmp_path)).turns

    assert (turn.outcome, turn.error, turn.listing) == ("done", "", "complete")
    assert turn.counts == {**_NO_COUNTS, "listed": 5, "uploaded": 4, "too_large": 1}
    assert sorted(server.copies) == [page for page in _PAGES if page != "page-2"]


class _Stalled(_Host):
    """A host whose channel never answers a call of the upstream server."""

    async def call_tool(self, *args: Any, **kwargs: Any) -> ToolResult:
        if args[0] != LOOM_REF:
            await asyncio.Event().wait()
        return await super().call_tool(*args, **kwargs)


async def test_a_tool_call_ends_by_the_hosts_call_timeout(tmp_path: Path) -> None:
    """Fails when a tool call the host's channel never answers holds the turn past the
    host's own bound of one call."""
    loop = asyncio.get_running_loop()
    started = loop.time()
    limits = HostLimits(turns=1, call_timeout_s=0.2)
    (turn,) = (await _run(_Stalled(_Assigned()), tmp_path, limits=limits)).turns
    assert (turn.outcome, turn.error, turn.listing) == ("done", "timeout", "partial")
    assert loop.time() - started < 2


async def test_a_mappings_pace_holds_across_the_readers_of_one_connection() -> None:
    """Fails when each reader bound to a connection starts the mapping's pace again: a
    turn's live checks bind readers one after another, and each one's first call would
    reach the upstream with no wait after the last one's."""
    raw = {**_raw(), "version": 2, "pacing": {"requests_per_second": 0.01}}
    host = _Host(_Assigned())
    backend = _backend(host, raw=raw)
    deadline = asyncio.get_running_loop().time() + 30
    await (await backend.bind(_binding(raw))).fetch("page-1", deadline=deadline)

    # The next call may start 100 s after the first, past the step's deadline: the next
    # reader sends nothing.
    second = await backend.bind(_binding(raw))
    with pytest.raises(StepSpent):
        await second.fetch("page-1", deadline=deadline)
    assert host.upstream_calls() == [("list_tools",), ("call_tool", "get", "page-1")]


async def test_a_run_leaves_a_profile_its_pace_ended_out_of_its_claims(tmp_path: Path) -> None:
    """Fails when a run claims the sources of a profile whose mapping's pace ended a turn
    with a wait longer than a turn before that pace lets a request start: each such turn
    would end at its first call with nothing sent, a claim and a commit through the
    host's channel for nothing, until the run's bound. The turn, which listed at once
    and could fetch nothing, ends `timeout`: no turn reads a document at that pace."""
    # One call every 1,000 s, longer than a turn: the listing is sent, the fetch is not.
    raw = {**_raw(), "version": 2, "pacing": {"requests_per_second": 0.001}}
    paced = digest(_mapping(raw))
    server = _Assigned(profile_digest=paced)
    server.due_turns = 3
    host = _Host(server)

    (turn,) = (await _run(host, tmp_path, raw=raw)).turns

    assert (turn.outcome, turn.listing, turn.error) == ("done", "partial", "timeout")
    assert turn.paced_until is not None and turn.paced_until[0] == paced
    # The source is still due, and the run sent no second claim.
    assert server.due and server.claims == 1
    assert [call[0] for call in host.upstream_calls()] == ["list_tools", "call_tool"]


async def test_a_run_claims_the_other_mappings_while_one_waits_for_its_pace(
    tmp_path: Path,
) -> None:
    """Fails when a run ends, or claims the sources of a mapping whose pace ended a turn
    with a wait longer than a turn, while another mapping's source is due; or when the
    claim that finds nothing due names a source of the mapping left out among those
    that wait for a person, which the run's claims did not ask about."""
    # One call every 1,000 s, longer than a turn: the listing is sent, the fetch is not.
    raw = {**_raw(), "version": 2, "pacing": {"requests_per_second": 0.001}}
    paced = digest(_mapping(raw))
    handbook = {**_WAITING, "name": "handbook"}
    server = _ByMapping({paced: 2, _DIGEST: 1}, waiting={paced: handbook, _DIGEST: _WAITING})
    host = _Host(server)
    directory = _mappings(tmp_path)
    (directory / "paced.json").write_text(json.dumps(raw))

    summary = await run_once(
        call_tool=host.call_tool,
        list_tools=host.list_tools,
        mappings_dir=directory,
        allowed_refs=frozenset({"docs"}),
        org="acme",
        home_namespace="team",
        limits=HostLimits(),
        state=HostState(),
    )

    assert [claim["profile_digests"] for claim in server.sent("claim")] == [
        sorted([paced, _DIGEST]),
        [_DIGEST],
        [_DIGEST],
    ]
    assert [(turn.outcome, turn.listing, turn.error) for turn in summary.turns] == [
        ("done", "partial", "timeout"),
        ("done", "complete", ""),
    ]
    assert summary.turns[1].counts["uploaded"] == len(_PAGES)
    # The paced mapping's source is still due, and its waiting source is not named.
    assert server.left == {paced: 1, _DIGEST: 0}
    assert summary.attention == [_WAITING]


async def test_a_run_claims_again_a_profile_whose_pace_wait_fits_in_a_turn(tmp_path: Path) -> None:
    """Fails when a run leaves a profile out of its claims, and so ends, after its
    mapping's pace ended a turn that stored documents with a wait that leaves the next
    turn a call's timeout: the next turn waits for that pace within its own time and
    reads on, so a moderately paced mapping's import would take one run a turn."""
    # One call every 0.4 s in a turn that reads for 1 s. The first turn lists at 0,
    # fetches at 0.4 and 0.8 and is cut at the next listing call, which may start 0.4 s
    # on, leaving a turn claimed then more than the call's 0.25 s. The second, claimed
    # at once, lists at 1.2 and fetches at 1.6.
    raw = {**_raw(), "version": 2, "pacing": {"requests_per_second": 2.5}}
    server = _Assigned(profile_digest=digest(_mapping(raw)))
    server.due_turns = 2
    server.turn_ends_in_s = sync.COMMIT_RESERVE_S + 1
    host = _Host(server)
    clock = Clock()

    summary = await _run(
        host,
        tmp_path,
        raw=raw,
        limits=HostLimits(call_timeout_s=0.25),
        state=HostState(clock=clock, sleep=clock.sleep),
    )

    assert [(turn.outcome, turn.listing, turn.paced_until) for turn in summary.turns] == [
        ("done", "partial", None),
        ("done", "partial", None),
    ]
    assert [turn.counts["uploaded"] for turn in summary.turns] == [2, 1]
    # The second turn waited for the pace and sent its listing call.
    listings = [call for call in host.upstream_calls() if call[:2] == ("call_tool", "list")]
    assert len(listings) == 2 and server.claims == 2


async def test_a_profile_left_out_for_its_pace_stays_out_in_the_jobs_next_run(
    tmp_path: Path,
) -> None:
    """Fails when each run starts with no profile left out: a job that runs more often
    than a mapping's pace would claim its sources at every run, and each such turn would
    send a claim and a commit through the host's channel for nothing."""
    # One call every 1,000 s, longer than a turn: the listing is sent, the fetch is not.
    raw = {**_raw(), "version": 2, "pacing": {"requests_per_second": 0.001}}
    server = _Assigned(profile_digest=digest(_mapping(raw)))
    server.due_turns = 3
    host = _Host(server)
    state = HostState()

    first = await _run(host, tmp_path, raw=raw, state=state)
    second = await _run(host, tmp_path, raw=raw, state=state)

    assert len(first.turns) == 1 and second == RunSummary()
    assert server.claims == 1 and server.due
    assert [call[0] for call in host.upstream_calls()] == ["list_tools", "call_tool"]


async def test_a_turn_its_pace_ended_rests_its_profile_when_its_last_commit_is_lost(
    tmp_path: Path,
) -> None:
    """Fails when a run rests a profile only after a turn whose last commit landed: a
    turn its pace ended, whose commit was lost, would leave no rest, and the job's next
    run would claim the profile before its pace allows a request."""
    # One call every 1,000 s, longer than a turn: the listing is sent, the fetch is not.
    raw = {**_raw(), "version": 2, "pacing": {"requests_per_second": 0.001}}
    server = _Assigned(profile_digest=digest(_mapping(raw)))
    server.due_turns = 3
    server.scripted["commit"] = [_refused("CLAIM_LOST")]
    host = _Host(server)
    state = HostState()

    first = await _run(host, tmp_path, raw=raw, state=state)
    second = await _run(host, tmp_path, raw=raw, state=state)

    (turn,) = first.turns
    assert turn.outcome == "lost" and turn.paced_until is not None
    assert second == RunSummary() and server.claims == 1


class _Timed(_Host):
    """`_Host` that notes when each call for the upstream server is sent, on `clock`."""

    def __init__(self, server: _Server, clock: Clock) -> None:
        super().__init__(server)
        self.clock = clock
        self.sent_at: list[float] = []

    async def list_tools(self, *args: Any, **kwargs: Any) -> list[ToolDefinition]:
        self.sent_at.append(self.clock())
        return await super().list_tools(*args, **kwargs)

    async def call_tool(self, *args: Any, **kwargs: Any) -> ToolResult:
        if args[0] != LOOM_REF:
            self.sent_at.append(self.clock())
        return await super().call_tool(*args, **kwargs)


async def test_a_mappings_pace_holds_from_one_run_to_the_next(tmp_path: Path) -> None:
    """Fails when each run paces a mapping's calls afresh: the first call of a job's
    next run would reach the upstream with no wait after the last call of the run
    before, faster than the mapping's pace, at every run of a job that runs more often
    than that pace."""
    # One call every 0.5 s in a turn that reads for 1 s, with a call timeout of 0.25 s:
    # each turn's pace leaves the next turn its call, so no profile is left out.
    raw = {**_raw(), "version": 2, "pacing": {"requests_per_second": 2}}
    server = _Assigned(profile_digest=digest(_mapping(raw)))
    server.due_turns = 2
    server.turn_ends_in_s = sync.COMMIT_RESERVE_S + 1
    clock = Clock()
    host = _Timed(server, clock)
    limits = HostLimits(turns=1, call_timeout_s=0.25)
    state = HostState(clock=clock, sleep=clock.sleep)

    await _run(host, tmp_path, raw=raw, limits=limits, state=state)
    sent = len(host.sent_at)
    await _run(host, tmp_path, raw=raw, limits=limits, state=state)

    assert server.claims == 2 and len(host.sent_at) > sent
    # The second run's tool listing, which its first call starts with, waits for the
    # pace of the first run's last call.
    assert host.sent_at[sent] - host.sent_at[sent - 1] == pytest.approx(0.5)


def test_a_backend_drops_the_pace_of_a_connection_or_mapping_it_no_longer_runs() -> None:
    """Fails when the spacings a job keeps from run to run hold one for each connection
    and mapping a run ever bound: a long-running job whose connections or mappings
    change would keep every one of them for its lifetime."""
    raw = {**_raw(), "version": 2, "pacing": {"requests_per_second": 0.01}}
    held = digest(_mapping(raw))
    spacings = {
        (ref, profile): Spacing() for ref in ("docs", "gone") for profile in (held, "e" * 64)
    }
    host = _Host(_Assigned())
    HostBackend(
        host.call_tool,
        host.list_tools,
        mappings={held: _mapping(raw)},
        allowed_refs=frozenset({"docs"}),
        home_namespace="team",
        spacings=spacings,
    )
    assert list(spacings) == [("docs", held)]


async def test_a_put_over_the_channels_request_cap_is_counted_and_not_sent(
    tmp_path: Path,
) -> None:
    server = _Assigned()
    host = _Host(server)
    host.upstream.documents["page-3"] = "A long line of the third page. " * 100

    limits = HostLimits(request_bytes=PUT_HEADROOM_BYTES + 1_000)
    (turn,) = (await _run(host, tmp_path, limits=limits)).turns

    assert (turn.error, turn.listing) == ("", "complete")
    assert turn.counts == {**_NO_COUNTS, "listed": 5, "uploaded": 4, "too_large": 1}
    assert [put["document_id"] for put in server.sent("put")] == [
        page for page in _PAGES if page != "page-3"
    ]


_CHANNEL_CODES = (
    "reconnect_required",
    "access_revoked",
    "server_off",
    "tool_not_allowed",
    "rate_limited",
    "upstream_unavailable",
    "timeout",
)
# The codes the engine counts on one document, read from the engine: one it gains is a
# case here. A tool listing reads no document, so each of them ends the turn there.
_DOCUMENT_CODES = sorted(ONE_DOCUMENT)
_REFUSALS = [
    *((code, "call", "listed") for code in (*_CHANNEL_CODES, "none of them")),
    *(
        (code, "listing", selection)
        for selection in ("listed", "selected")
        for code in (*_CHANNEL_CODES, *_DOCUMENT_CODES, "none of them")
    ),
]


@pytest.mark.parametrize(("code", "at", "selection"), _REFUSALS)
async def test_each_channel_refusal_has_its_code(
    tmp_path: Path, code: str, at: str, selection: str
) -> None:
    # A selected source lists the tools inside its first fetch, and holds its copies.
    chosen = _PAGES[:3] if selection == "selected" else []
    raw = _selected() if chosen else _raw()
    server = _Assigned(selection=selection, profile_digest=digest(_mapping(raw)))
    if chosen:
        server.source["items"] = [{"id": page} for page in chosen]
    for page in chosen:
        server.hold(page, "r-1", "text")
    host = _Host(server)
    # Anything a function raises besides the reader's error is `upstream_unavailable`,
    # and so is a listing refused with a code that concerns one document.
    known = code in _CHANNEL_CODES
    raised = KeyError("the gateway's own error") if code == "none of them" else ReaderError(code)
    committed = code if known else "upstream_unavailable"
    if at == "listing":
        host.listing_raises = raised
    else:
        host.fetch_raises["page-2"] = raised

    (turn,) = (await _run(host, tmp_path, raw=raw)).turns

    last = server.commits[-1]
    assert last["done"] and server.observed() == []
    # A fetch the upstream may answer at the next pass costs its document, and only
    # CONSECUTIVE_TRANSIENT_MAX of them in a row end the turn. A selected source lists
    # the tools inside each fetch until a listing succeeds.
    if committed in sync.TRANSIENT and at == "call":
        assert (turn.outcome, turn.error, turn.listing) == ("done", "", "complete")
        assert turn.failed_reasons == {committed: 1} == last["failed_reasons"]
        assert sorted(server.copies) == [page for page in _PAGES if page != "page-2"]
        return
    assert (turn.outcome, turn.error, turn.listing) == ("done", committed, "partial")
    assert last["error"] == committed
    if committed in sync.TRANSIENT and selection == "selected":
        assert host.upstream_calls() == [("list_tools",)] * sync.CONSECUTIVE_TRANSIENT_MAX
        assert turn.counts == {**_NO_COUNTS, "listed": 3, "failed": 3}
        assert turn.failed_reasons == {committed: 3}
        assert sorted(server.copies) == chosen
        return
    if at == "listing":
        # The tools are listed once and no tool is called after a listing that was
        # refused or failed: no document is counted, uploaded or retired.
        assert host.upstream_calls() == [("list_tools",)]
        assert turn.counts == {**_NO_COUNTS, "listed": len(chosen)}
        assert sorted(server.copies) == chosen
    else:
        assert host.upstream_calls()[-1] == ("call_tool", "get", "page-2")
        assert sorted(server.copies) == ["page-1"]


@pytest.mark.parametrize("at", ["listing", "call", "loom"])
async def test_what_a_host_function_raises_when_called_is_upstream_unavailable(
    tmp_path: Path, at: str
) -> None:
    server = _Assigned()
    host = _Host(server)

    # Plain functions, which may raise before they return their awaitable.
    def list_tools(ref: str) -> Awaitable[list[ToolDefinition]]:
        if at == "listing":
            raise KeyError("the gateway's own error")
        return host.list_tools(ref)

    def call_tool(ref: str, tool: str, arguments: dict[str, Any]) -> Awaitable[ToolResult]:
        if at == ("loom" if ref == LOOM_REF else "call"):
            raise KeyError("the gateway's own error")
        return host.call_tool(ref, tool, arguments)

    summary = await run_once(
        call_tool=call_tool,
        list_tools=list_tools,
        mappings_dir=_mappings(tmp_path),
        allowed_refs=frozenset({"docs"}),
        org="acme",
        home_namespace="team",
        limits=HostLimits(),
        state=HostState(),
    )

    if at == "loom":
        # The claim did not reach Loom: no turn began.
        assert summary == RunSummary() and host.received == []
    else:
        assert [(turn.outcome, turn.error) for turn in summary.turns] == [
            ("done", "upstream_unavailable")
        ]
        assert server.commits[-1]["done"] and server.observed() == [] and server.copies == {}


def _over_http(raw: dict[str, Any]) -> dict[str, Any]:
    """`raw` as version 2, with a fetch that is an HTTP request, which the host's
    channel does not send."""
    fetch = {
        key: value
        for key, value in raw["fetch"].items()
        if key not in ("tool", "definition_sha256", "arguments")
    }
    fetch["http"] = {"path": ["pages", {"$value": "document_id"}]}
    return {**raw, "version": 2, "fetch": fetch}


def test_a_mapping_with_an_http_request_is_left_out(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when a mapping with an HTTP request is held, which the host's channel
    cannot send, when the warning does not name its file, or when the tool mapping
    beside it is left out too."""
    directory = _mappings(tmp_path)
    (directory / "pages.json").write_text(json.dumps(_over_http(_raw())))
    with caplog.at_level(logging.WARNING, logger="loom_source_worker.host"):
        assert list(load_mappings(directory)) == [_DIGEST]
    (line,) = [r.getMessage() for r in caplog.records if r.name == "loom_source_worker.host"]
    assert line == "mapping pages.json is left out: this worker calls tools only"


async def test_a_bound_mapping_with_an_http_request_is_refused_before_any_call() -> None:
    """Fails when a backend given a mapping that `load_mappings` leaves out sends any of
    it through the host instead of refusing it before any call."""
    host = _Host(_Assigned())
    raw = _over_http(_raw())
    backend = _holding(host, load(json.dumps(raw).encode()))
    with pytest.raises(ValueError, match="^the mcp_mapped reader calls tools only$"):
        await backend.bind(_binding(raw))
    assert host.received == []


def test_a_mapping_over_the_budget_stops_the_run(tmp_path: Path) -> None:
    directory = _mappings(tmp_path)
    over = {**_raw(), "version": 2}
    over["list"] = {**over["list"], "id_path": "$..id"}
    (directory / "over.json").write_text(json.dumps(over))
    with pytest.raises(MappingRefused) as refused:
        load_mappings(directory)
    assert (refused.value.rule, refused.value.where) == ("expressions", "over.json:list.id_path")


_EXAMPLE = Path(__file__).parent / "fixtures" / "mapped" / "example"
_COUNT_INPUT = {
    "type": "object",
    "properties": {"collection_id": {"type": "string"}},
    "required": ["collection_id"],
    "additionalProperties": False,
}
# A live operation of the example mapping: how many pages a collection holds.
_PAGE_COUNT = {
    "name": "page_count",
    "description": "How many pages a collection holds.",
    "call": {
        "tool": "count-pages",
        "definition_sha256": definition_digest(
            ToolDefinition("count-pages", _COUNT_INPUT, None, True)
        ),
        "arguments": {"collection_id": {"$param": "collection"}},
    },
    "parameters": {
        "type": "object",
        "properties": {"collection": {"type": "string", "maxLength": 64}},
        "required": ["collection"],
        "additionalProperties": False,
    },
    "result_path": "$.pages",
    "result_schema": {"type": "integer", "minimum": 0},
    "golden": {"collection": "scope-0001"},
}


def _recording(tmp_path: Path, expect: dict[str, Any], *, count_read_only: bool = True) -> Path:
    """The example recording as the one epoch of a fixture set, with a recorded call of
    `count-pages`, which the epoch advertises read-only when `count_read_only`."""
    fixtures = tmp_path / "fixtures"
    epoch = fixtures / "e0"
    epoch.mkdir(parents=True)
    for recorded in _EXAMPLE.glob("*.json"):
        if recorded.name != "mapping.json":
            (epoch / recorded.name).write_bytes(recorded.read_bytes())
    count = {
        "name": "count-pages",
        "inputSchema": _COUNT_INPUT,
        "annotations": {"readOnlyHint": count_read_only},
    }
    tools = json.loads((_EXAMPLE / "tools.json").read_text())
    (epoch / "tools.json").write_text(json.dumps([*tools, count]))
    counted = {
        "name": "count-pages",
        "arguments": {"collection_id": "scope-0001"},
        "result": {
            "content": [{"type": "text", "text": '{"pages":4}'}],
            "isError": False,
            "structuredContent": {"pages": 4},
        },
    }
    (epoch / "count.json").write_text(json.dumps(counted))
    manifest = {"version": 1, "transport": "mcp", "scope": "scope-0001", "epochs": ["e0"]}
    (fixtures / "manifest.json").write_text(json.dumps({**manifest, "expect": expect}))
    return fixtures


def _claiming(fixtures: Path, words: list[str], **keys: Any) -> dict[str, Any]:
    """The example mapping as version 2 with `keys`, claiming `words` on `fixtures`."""
    raw: dict[str, Any] = json.loads((_EXAMPLE / "mapping.json").read_text())
    block = {
        "words": words,
        "fixtures": str(fixtures),
        "fixtures_sha256": fixtures_digest(fixtures),
    }
    return {**raw, "version": 2, "conformance": block, **keys}


def _holding(host: _Host, mapping: Mapping) -> HostBackend:
    return HostBackend(
        host.call_tool,
        host.list_tools,
        mappings={digest(mapping): mapping},
        allowed_refs=frozenset({"docs"}),
        home_namespace="team",
    )


async def test_a_mapping_that_claims_words_is_qualified_on_its_recording(tmp_path: Path) -> None:
    """Fails when a mapping's `conformance` block yields no plan, or the plan's reader
    does not read the recording the block pins through the mapping."""
    ids = [f"doc-000{n}" for n in range(1, 5)]
    raw = _claiming(_recording(tmp_path, {"ids": ids}), ["listing"])
    mapping = load(json.dumps(raw).encode())
    host = _Host(_Assigned())
    plan = _holding(host, mapping).qualification_plan(_binding(raw, items=("scope-0001",)))
    assert plan is not None
    assert (plan.spec_digest, plan.credential_mode) == (digest(mapping), "connected")
    assert outcome(await qualified(plan), "listing") == ("proven", "")
    # A mapping without the block claims nothing.
    assert _backend(host).qualification_plan(_binding()) is None


async def test_a_paced_mapping_is_qualified_on_its_recording_with_no_wait(
    tmp_path: Path,
) -> None:
    """Fails when the reader of a recorded epoch keeps the mapping's pace: the recording
    answers each call at once, and at one call every 1,000 s each call after the first
    would be refused as the step's time spent, so words the recording proves would
    fail."""
    ids = [f"doc-000{n}" for n in range(1, 5)]
    paced = {"requests_per_second": 0.001}
    raw = _claiming(_recording(tmp_path, {"ids": ids}), ["listing"], pacing=paced)
    mapping = load(json.dumps(raw).encode())
    plan = _holding(_Host(_Assigned()), mapping).qualification_plan(
        _binding(raw, items=("scope-0001",))
    )
    assert plan is not None
    async with asyncio.timeout(5):
        assert outcome(await qualified(plan), "listing") == ("proven", "")


class _Counting(_Upstream):
    """The scripted server, advertising `count-pages` read-only beside its own tools."""

    async def list_tools(self, *, deadline: float) -> list[ToolDefinition]:
        counted = ToolDefinition("count-pages", _COUNT_INPUT, None, True)
        return [*await super().list_tools(deadline=deadline), counted]


async def test_a_live_operation_keeps_the_pace_of_its_connections_readers() -> None:
    """Fails when a live operation calls the bound connection with no wait for the
    mapping's pace: a turn's live check would reach the upstream back to back with the
    turn's reader."""
    raw = {
        **_raw(),
        "version": 2,
        "pacing": {"requests_per_second": 0.01},
        "live_ops": [_PAGE_COUNT],
        "conformance": {"words": ["live_ops"]},
    }
    host = _Host(_Assigned())
    host.upstream = _Counting()
    backend = _backend(host, raw=raw)
    plan = backend.qualification_plan(_binding(raw))
    assert plan is not None
    (operation,) = plan.live_ops
    deadline = asyncio.get_running_loop().time() + 30
    await (await backend.bind(_binding(raw))).fetch("page-1", deadline=deadline)

    # The operation's call may start 100 s after the reader's, past its deadline.
    with pytest.raises(StepSpent):
        await operation.run(operation.golden, upstream=None, deadline=deadline)
    assert host.upstream_calls() == [("list_tools",), ("call_tool", "get", "page-1")]


@pytest.mark.parametrize(
    ("read_only", "expected"),
    [(True, ("proven", "")), (False, ("failed", "reader:mapping_changed"))],
)
async def test_a_live_operation_is_qualified_on_its_recording(
    tmp_path: Path, read_only: bool, expected: tuple[str, str]
) -> None:
    """Fails when a mapping's live operation does not run on the recording with its
    golden parameters in its call and its result read at its path, which the result
    schema checks, or when it calls a tool the recording does not advertise read-only
    under the pinned definition."""
    fixtures = _recording(tmp_path, {"live_ops": ["page_count"]}, count_read_only=read_only)
    raw = _claiming(fixtures, ["live_ops"], live_ops=[_PAGE_COUNT])
    mapping = load(json.dumps(raw).encode())
    host = _Host(_Assigned())
    plan = _holding(host, mapping).qualification_plan(_binding(raw, items=("scope-0001",)))
    assert plan is not None and [op.name for op in plan.live_ops] == ["page_count"]
    assert outcome(await qualified(plan), "live_ops") == expected
    assert host.received == []
