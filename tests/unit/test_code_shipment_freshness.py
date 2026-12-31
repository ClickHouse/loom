"""The freshness of an entry another Loom instance indexes: two state reads per code call,
fan-outs and groups included, each answer built from the read after its last index read,
and nothing about such an entry kept per process (server/code/app/shipments.py)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.code.app import shipments
from server.code.app.shipments import ShipmentWatch
from server.core import request_work
from server.core.errors import BackendUnavailableError, OverloadedError
from tests.unit.ch_fake import RecordingCH
from tests.unit.code_paths_kit import (
    COMMIT,
    NOW_NS,
    NS,
    ORG,
    PATH,
    entry,
    serve_state,
    state_reads,
)

HEAD, NEXT = COMMIT, "e" * 40
APPLIED = {"git_head": HEAD, "index_shipment": "s1"}
HALF = {**APPLIED, "index_shipment_unfinished": "s2"}
# a published counts row: half of the chunks embedded
COUNTS = json.dumps({"code_chunks": 10, "code_chunks_embedded": 5, "code_chunks_embeddable": 10})


def _shipped(monkeypatch: pytest.MonkeyPatch, *namespaces: str, local: tuple[str, ...] = ()):
    from server.code.domain.index import repos as index_repos
    from server.settings import settings

    entries = [entry(namespace=ns, repo=f"acme/{ns}") for ns in namespaces]
    entries += [entry(namespace=ns, repo=f"acme/{ns}", indexer="local") for ns in local]
    monkeypatch.setattr(index_repos, "configured_repos", lambda: entries)
    monkeypatch.setattr(settings, "code_org", ORG)


def _store(monkeypatch: pytest.MonkeyPatch, states: dict[str, dict[str, Any]]) -> RecordingCH:
    ch = serve_state(RecordingCH(strict=False), states)
    ch.install(monkeypatch)
    return ch


def _call() -> None:
    """A new code call, as the transport begins one: a fresh work bag."""
    request_work.begin()


def _repo() -> Any:
    from server.code.store.index import CodeRepo

    return CodeRepo()


# The watch of a state read


def test_moved_by_a_shipment_named_at_either_read() -> None:
    before = ShipmentWatch(head=HEAD, applied="s1")
    assert not before.moved(ShipmentWatch(head=HEAD, applied="s1"))
    assert before.moved(ShipmentWatch(unfinished=True, head=HEAD, applied="s1"))
    assert ShipmentWatch(unfinished=True, head=HEAD).moved(before)


def test_moved_by_a_shipment_applied_whole_in_between() -> None:
    before = ShipmentWatch(head=HEAD, applied="s1")
    # a complete snapshot of the head's own commit leaves the head where it was
    assert before.moved(ShipmentWatch(head=HEAD, applied="s2"))
    assert before.moved(ShipmentWatch(head=NEXT, applied="s2"))


def test_watch_of_unread_state() -> None:
    assert shipments.watch_of(None).unread
    watch = shipments.watch_of({"git_head": {"value": HEAD}, "index_shipment": {"value": "s1"}})
    assert (watch.head, watch.applied, watch.unfinished, watch.unread) == (HEAD, "s1", False, False)


# The round


@pytest.mark.asyncio
async def test_round_reads_external_namespaces_only(monkeypatch: pytest.MonkeyPatch) -> None:
    _shipped(monkeypatch, NS, local=("code-local",))
    ch = _store(monkeypatch, {NS: APPLIED})
    _call()
    assert await shipments.begin(_repo(), ORG, ["code-local"]) is None
    assert state_reads(ch) == []
    rnd = await shipments.begin(_repo(), ORG, [NS, "code-local"])
    assert rnd is not None and rnd.covers(NS) and not rnd.covers("code-local")
    assert [s.params["nss"] for s in state_reads(ch)] == [[NS]]


@pytest.mark.asyncio
async def test_a_round_ends_with_its_request(monkeypatch: pytest.MonkeyPatch) -> None:
    _shipped(monkeypatch, NS)
    ch = _store(monkeypatch, {NS: APPLIED})
    _call()
    first = await shipments.begin(_repo(), ORG, [NS])
    assert await shipments.begin(_repo(), ORG, [NS]) is first  # the same call: no read
    assert len(state_reads(ch)) == 1
    _call()  # a later request in the same task, as a worker pass makes
    assert shipments.current(ORG) is None
    assert await shipments.begin(_repo(), ORG, [NS]) is not first
    assert len(state_reads(ch)) == 2


@pytest.mark.asyncio
async def test_a_failed_read_before_leaves_no_block(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.code.app.common import index_as_of
    from server.observability import degradations

    _shipped(monkeypatch, NS)

    class Down:
        async def state_with_clock(self, org: str, namespaces: list[str]) -> Any:
            raise ConnectionError("down")

    _call()
    with degradations.scoped() as noted:
        rnd = await shipments.begin(Down(), ORG, [NS])
        assert rnd is not None and rnd.watch(NS).unread
        assert await index_as_of(Down(), ORG, NS, since=rnd.watch(NS)) == {}  # type: ignore[arg-type]
    assert any("as_of_unread" in n for n in noted)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("age_s", "window_s", "recent"),
    [(5, 20.0, True), (25, 20.0, False), (5, 0.0, False)],
)
async def test_recent_by_clickhouse_clock(
    monkeypatch: pytest.MonkeyPatch,
    settings_override: Any,
    age_s: int,
    window_s: float,
    recent: bool,
) -> None:
    settings_override(ch_read_your_writes_window_s=window_s)
    _shipped(monkeypatch, NS)
    applied_at = NOW_NS - age_s * 10**9
    _store(monkeypatch, {NS: {"git_head": HEAD, "index_shipment": ("s1", "", applied_at)}})
    _call()
    rnd = await shipments.begin(_repo(), ORG, [NS])
    assert rnd is not None and rnd.recent(NS) is recent


@pytest.mark.asyncio
async def test_window_turns_on_sequential_reads_until_after(
    monkeypatch: pytest.MonkeyPatch, settings_override: Any
) -> None:
    from server.code.app.common import as_of_watch
    from server.core.ch import sequential_reads_var

    settings_override(ch_read_your_writes_window_s=20.0)
    _shipped(monkeypatch, NS)
    _store(monkeypatch, {NS: {"git_head": HEAD, "index_shipment": ("s1", "", NOW_NS - 10**9)}})
    _call()
    sequential_reads_var.set(False)
    across = await as_of_watch(_repo(), ORG, NS)
    assert sequential_reads_var.get() is True
    await across.after()
    assert sequential_reads_var.get() is False


@pytest.mark.asyncio
async def test_a_window_inside_another_leaves_it_open(
    monkeypatch: pytest.MonkeyPatch, settings_override: Any
) -> None:
    """A cursor's fallback calls code.search again inside the first call: the inner
    answer's window ends where the outer one began."""
    from server.code.app.common import as_of_watch
    from server.core.ch import sequential_reads_var

    settings_override(ch_read_your_writes_window_s=20.0)
    _shipped(monkeypatch, NS)
    _store(monkeypatch, {NS: {"git_head": HEAD, "index_shipment": ("s1", "", NOW_NS - 10**9)}})
    _call()
    sequential_reads_var.set(False)
    outer = await as_of_watch(_repo(), ORG, NS)
    inner = await as_of_watch(_repo(), ORG, NS)
    await inner.after()
    assert sequential_reads_var.get() is True
    outer.end_window()  # the outer answer ends without a block
    assert sequential_reads_var.get() is False
    await outer.after()
    assert sequential_reads_var.get() is False


# The block


@pytest.mark.asyncio
async def test_unfinished_before_any_head_is_the_p2_block(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.code.app.common import index_as_of

    _shipped(monkeypatch, NS)
    _store(monkeypatch, {NS: {"index_shipment_unfinished": "s1"}})
    _call()
    block = await index_as_of(_repo(), ORG, NS)
    assert {k: block[k] for k in ("commit", "stale", "stale_reason", "status", "lag_commits")} == {
        "commit": "",
        "stale": True,
        "stale_reason": "shipment_unfinished",
        "status": "stale",
        "lag_commits": -1,
    }


@pytest.mark.asyncio
async def test_unfinished_keeps_the_published_head(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.code.app.common import index_as_of

    _shipped(monkeypatch, NS)
    _store(monkeypatch, {NS: HALF})
    _call()
    block = await index_as_of(_repo(), ORG, NS)
    assert (block["commit"], block["stale_reason"], block["lag_commits"]) == (
        HEAD,
        "shipment_unfinished",
        -1,
    )


@pytest.mark.asyncio
async def test_a_shipment_applied_during_the_reads_makes_the_block_stale(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.code.app.common import as_of_watch

    _shipped(monkeypatch, NS)
    states = {NS: dict(APPLIED)}
    ch = _store(monkeypatch, states)
    _call()
    across = await as_of_watch(_repo(), ORG, NS)
    states[NS] = {"git_head": NEXT, "index_shipment": "s2"}  # applied whole meanwhile
    block = await across.after()
    assert (block["commit"], block["stale"], block["stale_reason"]) == (
        NEXT,
        True,
        "shipment_unfinished",
    )
    assert across.applied == "s1" and across.applied_after == "s2"
    assert len(state_reads(ch)) == 2
    assert await across.after() == block and len(state_reads(ch)) == 2  # made once


@pytest.mark.asyncio
async def test_a_settled_block_is_built_from_the_read_after(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.code.app.common import as_of_watch

    _shipped(monkeypatch, NS)
    _store(monkeypatch, {NS: APPLIED})
    _call()
    across = await as_of_watch(_repo(), ORG, NS)
    block = await across.after()
    assert (block["commit"], block["stale"], block.get("stale_reason")) == (HEAD, False, None)


@pytest.mark.asyncio
async def test_external_blocks_are_never_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.code.app import common

    _shipped(monkeypatch, NS, local=("code-local",))
    ch = _store(monkeypatch, {NS: APPLIED, "code-local": {"git_head": HEAD}})
    for _ in range(2):
        _call()
        assert (await common.index_as_of(_repo(), ORG, NS))["commit"] == HEAD
        assert (await common.index_as_of(_repo(), ORG, "code-local"))["commit"] == HEAD
    reads = [s.params.get("ns") for s in state_reads(ch)]
    assert reads.count(NS) == 2  # outside a round: one sequential read per call
    assert reads.count("code-local") == 1  # the 30 s cache, as on main
    assert common._AS_OF_CACHE.get((ORG, NS)) is None
    common._AS_OF_CACHE.pop((ORG, "code-local"))


# The coverage note


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("published", "note"),
    [(COUNTS, "lexical only until embeddings finish (50% embedded)"), (None, "")],
)
async def test_coverage_note_from_the_read_after(
    monkeypatch: pytest.MonkeyPatch, published: str | None, note: str
) -> None:
    from server.code.app.common import as_of_watch, embedding_coverage_note

    _shipped(monkeypatch, NS)
    state = dict(APPLIED) | ({"table_counts": published} if published else {})
    ch = _store(monkeypatch, {NS: state})
    _call()
    across = await as_of_watch(_repo(), ORG, NS)
    assert await embedding_coverage_note(_repo(), ORG, NS) == ""  # nothing read after yet
    await across.after()
    assert await embedding_coverage_note(_repo(), ORG, NS) == note
    assert len(state_reads(ch)) == 2
    assert not ch.statements("code_chunks")  # no count is scanned here


# Two statements per call


@pytest.mark.asyncio
async def test_fan_out_makes_two_state_reads_cold_and_warm(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.code.api.models_search import CodeSearchInput
    from server.code.app.search.handler import handle_code_search

    namespaces = [f"code-x{i}" for i in range(8)]
    _shipped(monkeypatch, *namespaces)
    states = {ns: {**APPLIED, "table_counts": COUNTS} for ns in namespaces}
    for _ in ("cold", "warm"):
        ch = _store(monkeypatch, states)
        _call()
        out = await handle_code_search(
            CodeSearchInput(org=ORG, namespaces=namespaces, query="retry")
        )
        reads = state_reads(ch)
        assert [sorted(s.params["nss"]) for s in reads] == [sorted(namespaces)] * 2
        assert "now_ns" in reads[0].sql and "now_ns" in reads[1].sql
        assert out.as_of  # each member's block, from the read after


@pytest.mark.asyncio
async def test_group_makes_two_state_reads_cold_and_warm(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.code.api.models_search import CodeSearchInput
    from server.code.app import groups
    from server.code.app.search.handler import handle_code_search

    members = [f"code-g{i}" for i in range(16)]
    _shipped(monkeypatch, *members)

    async def scope_of(_inp: Any, *, op: str) -> tuple[str, list[str]]:
        return ORG, members

    monkeypatch.setattr(groups, "scope_of", scope_of)
    states = {ns: {**APPLIED, "table_counts": COUNTS} for ns in members}
    for _ in ("cold", "warm"):
        ch = _store(monkeypatch, states)
        _call()
        await handle_code_search(CodeSearchInput(org=ORG, repo_group="g", query="retry"))
        assert [sorted(s.params["nss"]) for s in state_reads(ch)] == [sorted(members)] * 2


@pytest.mark.asyncio
async def test_single_namespace_search_makes_two_state_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.code.api.models_search import CodeSearchInput
    from server.code.app.search.handler import handle_code_search

    _shipped(monkeypatch, NS)
    for _ in ("cold", "warm"):
        ch = _store(monkeypatch, {NS: {**APPLIED, "table_counts": COUNTS}})
        _call()
        out = await handle_code_search(CodeSearchInput(org=ORG, namespace=NS, query="retry"))
        assert len(state_reads(ch)) == 2
        assert out.as_of["commit"] == HEAD
        assert out.note == "lexical only until embeddings finish (50% embedded)"


@pytest.mark.asyncio
async def test_local_entries_read_no_state(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.code.api.models_search import CodeSearchInput
    from server.code.app.search.handler import handle_code_search

    namespaces = [f"code-l{i}" for i in range(3)]
    _shipped(monkeypatch, local=tuple(namespaces))
    ch = _store(monkeypatch, {ns: {"git_head": HEAD} for ns in namespaces})
    _call()
    await handle_code_search(CodeSearchInput(org=ORG, namespaces=namespaces, query="retry"))
    assert not ch.statements("now_ns")  # no statement added for an entry indexed here


@pytest.mark.asyncio
@pytest.mark.parametrize("ends", ["cut", "failed"])
async def test_a_block_started_beside_the_reads_stops_with_its_answer(
    monkeypatch: pytest.MonkeyPatch, ends: str
) -> None:
    """The block of an entry indexed here, started beside the answer's reads, is cancelled
    when the answer is cut or fails before awaiting it: a cut fan-out member reads on no
    further."""
    import asyncio

    from server.code.app import common

    _shipped(monkeypatch, local=(NS,))
    reading, started, stopped = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def slow(*_a: Any) -> dict[str, Any]:
        started.set()
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            stopped.set()
            raise
        return {}

    async def answer() -> dict[str, Any]:
        across = await common.as_of_watch(_repo(), ORG, NS, beside=True)
        reading.set()
        if ends == "failed":
            await started.wait()
            raise RuntimeError("the answer's read failed")
        await asyncio.sleep(60)  # the answer's reads, cut below
        return await across.after()

    monkeypatch.setattr(common, "_local_as_of", slow)
    _call()
    task = asyncio.ensure_future(answer())
    await reading.wait()
    await started.wait()
    if ends == "cut":
        task.cancel()
    with pytest.raises(asyncio.CancelledError if ends == "cut" else RuntimeError):
        await task
    await asyncio.wait_for(stopped.wait(), 5)


@pytest.mark.asyncio
async def test_a_bundle_reads_the_state_twice_built_or_kept(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`code.read` with `prefix`: a bundle built at one head makes its block from the
    build's read after; a kept one reads after itself."""
    from tests.unit.code_bundle_fakes import HEAD as BUNDLE_HEAD
    from tests.unit.code_bundle_fakes import FakeRepo, World, install, py_file

    world = World()
    text, units = py_file(["f", "g"])
    world.add("src/a.py", text, units=units)
    env = install(monkeypatch, world)
    reads = 0

    async def state_with_clock(_self: Any, _org: str, namespaces: list[str]) -> Any:
        nonlocal reads
        reads += 1
        state = {
            "git_head": {"value": BUNDLE_HEAD, "detail": "", "version": 1},
            "index_shipment": {"value": "s1", "detail": "", "version": 1},
        }
        return dict.fromkeys(namespaces, state), 0

    monkeypatch.setattr(FakeRepo, "state_with_clock", state_with_clock, raising=False)
    monkeypatch.setattr(shipments, "external", lambda _org, _ns: True)
    _call()
    built = await env.acall(prefix="src/")
    assert built.bundle is not None and reads == 2  # before, and the build's read after
    _call()
    kept = await env.acall(prefix="src/")
    assert env.traces[-1]["args"]["cached"] is True  # a hit, not a second build
    assert kept.bundle == built.bundle and reads == 4  # before and after


@pytest.mark.asyncio
async def test_a_bundle_built_again_at_a_new_shipment_is_not_stale(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A shipment applied while a bundle is built has it built again from the read after
    that build. The bundle serves that second build alone, so its block is judged from
    the read the second build started from."""
    from server.code.app import common, read_bundle
    from tests.unit.code_bundle_fakes import HEAD as BUNDLE_HEAD
    from tests.unit.code_bundle_fakes import FakeRepo, World, install, py_file

    index_as_of = common.index_as_of
    world = World()
    text, units = py_file(["f", "g"])
    world.add("src/a.py", text, units=units)
    env = install(monkeypatch, world)
    monkeypatch.setattr(common, "index_as_of", index_as_of)
    monkeypatch.setattr(read_bundle, "index_as_of", index_as_of)
    applied: list[str] = []

    async def state_with_clock(_self: Any, _org: str, namespaces: list[str]) -> Any:
        applied.append("s2" if applied else "s1")  # s2 is applied during the first build
        state = {
            "git_head": {"value": BUNDLE_HEAD, "detail": "", "version": 1},
            "index_shipment": {"value": applied[-1], "detail": "", "version": 1},
        }
        return dict.fromkeys(namespaces, state), 0

    monkeypatch.setattr(FakeRepo, "state_with_clock", state_with_clock, raising=False)
    monkeypatch.setattr(shipments, "external", lambda _org, _ns: True)
    _call()
    out = await env.acall(prefix="src/")
    assert out.bundle is not None and applied == ["s1", "s2", "s2"]  # one read per build
    assert out.as_of["commit"] == BUNDLE_HEAD and not out.as_of["stale"]


@pytest.mark.asyncio
async def test_symbol_reads_the_state_once(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.code.api.models_symbol import CodeSymbolInput
    from server.code.app.symbol import handle_code_symbol
    from server.code.store.index import CodeRepo

    _shipped(monkeypatch, NS)
    row = {
        "symbol_id": "f1",
        "qualified_name": "pkg.Retry",
        "name": "Retry",
        "signature": "class Retry",
        "path": "src/retry.py",
        "start_line": 10,
        "end_line": 20,
        "tier": "treesitter",
        "kind": "class",
    }

    async def by_name(self: Any, *_a: Any, **_k: Any) -> list[dict[str, Any]]:
        return [dict(row)]

    monkeypatch.setattr(CodeRepo, "symbols_by_name", by_name)
    for _ in ("cold", "warm"):
        ch = _store(monkeypatch, {NS: APPLIED})
        _call()
        await handle_code_symbol(CodeSymbolInput(org=ORG, namespace=NS, name="Retry"))
        # its stamp readers and its head take the read before: it makes no block
        assert [s.params["nss"] for s in state_reads(ch)] == [[NS]]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("later", "verdict"),
    [
        ({**APPLIED, "extractor_stamp_guard": "old"}, None),  # converged at its own stamp
        ({**APPLIED}, "unknown"),  # no guard stamp recorded
        ({**APPLIED, "extractor_stamp_guard": "old", "index_shipment": "s2"}, "unknown"),
    ],
)
async def test_path_guards_judge_recorded_stamps_from_the_read_after(
    monkeypatch: pytest.MonkeyPatch, later: dict[str, Any], verdict: str | None
) -> None:
    from server.code.app import path_guards

    _shipped(monkeypatch, NS)
    states = {NS: {**APPLIED, "extractor_stamp_guard": "old"}}
    ch = _store(monkeypatch, states)
    repo = _repo()

    async def has_guards(*_a: Any) -> bool:
        return True

    monkeypatch.setattr(repo, "has_call_guards", has_guards)
    _call()
    await shipments.begin(repo, ORG, [NS])
    states[NS] = later
    out = await path_guards._unindexed_verdict(repo, ORG, NS, [], [], 0)
    assert (out.verdict if out is not None else None) == verdict
    assert len(state_reads(ch)) == 2
    assert path_guards._GUARD_STAGE_CACHE.get((ORG, NS)) is None


# Stamp readers


def test_shipped_stage_converged_needs_a_stamp_and_no_heal() -> None:
    from server.code.domain.index.state import heal_recorded, shipped_stage_converged

    stamped = {"extractor_stamp_symbol": {"value": "any"}}
    assert shipped_stage_converged(stamped, "symbol")
    assert not shipped_stage_converged({}, "symbol")
    healing = {**stamped, "extractor_stamp": {"value": "x", "detail": '{"target": "y"}'}}
    assert heal_recorded(healing) and not shipped_stage_converged(healing, "symbol")
    assert not heal_recorded({"extractor_stamp": {"value": "x", "detail": "not json"}})


# The combined stamp as a complete snapshot's apply records it, after the maps
SHIPPED_STAMP = {"value": "c", "detail": json.dumps({"at": 1, "shipment": True})}


def test_shipped_stamps_are_the_recorded_maps_once_a_snapshot_recorded_them() -> None:
    """A complete snapshot's recorded maps decide, over any stage row left beside them: a
    stage the maps hold counts whatever this build runs, and one they lack does not."""
    from server.code.domain.index.state import shipped_stage_converged, shipped_stamps

    maps = json.dumps({"stages": {"symbol": "s", "later": "l"}, "languages": {"rust": "r"}})
    state = {
        "extractor_stamp": SHIPPED_STAMP,
        "index_shipment_stamps": {"value": maps},
        "extractor_stamp_guard": {"value": "left"},
    }
    assert shipped_stamps(state) == ({"symbol": "s", "later": "l"}, {"rust": "r"})
    assert shipped_stage_converged(state, "later")
    assert not shipped_stage_converged(state, "guard")


@pytest.mark.asyncio
async def test_stamps_a_local_pass_recorded_after_the_maps_decide() -> None:
    """An entry whose snapshot recorded maps without the guard stage, at other stamps, turns
    local, its pass heals onto this build's stamps, and it turns external again. Until a
    complete snapshot records the maps again, the stamps are the rows that pass wrote: no
    stage or family differs, the guard stage counts as converged, and no row-shaping
    settings are recorded."""
    from server.code.app import index_status
    from server.code.app.index import ingest_pass
    from server.code.domain.extract.extractor_stamp import (
        extractor_stamp,
        language_stamps,
        stage_stamps,
    )
    from server.code.domain.index.state import (
        recorded_settings,
        shipped_stage_converged,
        shipped_stamps,
    )

    maps = {"stages": {"symbol": "s"}, "languages": {"rust": "r"}}
    state: dict[str, dict[str, Any]] = {
        "extractor_stamp": SHIPPED_STAMP,
        "index_shipment_stamps": {"value": json.dumps(maps)},
        "index_shipment_settings": {"value": json.dumps({"code_chunk_max_chars": "7"})},
    }
    assert shipped_stamps(state) == ({"symbol": "s"}, {"rust": "r"})
    assert recorded_settings(state) == {"code_chunk_max_chars": "7"}

    class Repo:
        async def set_state(self, org: str, ns: str, key: str, value: str, detail: str) -> None:
            state[key] = {"value": value, "detail": detail}

    cfg = SimpleNamespace(org=ORG, namespace=NS, label=NS)
    walk = {"at": 1, "stages": ["chunk"], "languages": ["python"], "identical": 0}
    current, stages, families = extractor_stamp(), stage_stamps(), language_stamps()
    await ingest_pass._end_walk(Repo(), cfg, "c", current, stages, {}, families, {}, walk, 1)
    assert shipped_stamps(state) == (stages, families)
    assert index_status._moved_extractor(state) == []
    assert shipped_stage_converged(state, "guard")
    assert recorded_settings(state) == {}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("external", "chunks_at", "outgrown"),
    [(True, "older", True), (False, "older", False), (True, "", False)],
)
async def test_calibration_retry_reads_recorded_stamps(
    external: bool, chunks_at: str, outgrown: bool
) -> None:
    from server.code.workers.calibration import _fixture_row_outgrown

    class Repo:
        async def get_states(self, org: str, ns: str, keys: list[str]) -> dict[str, str]:
            return {"calibration_source": "fixture", "extractor_stamp_chunk": chunks_at}

    assert await _fixture_row_outgrown(Repo(), ORG, NS, external=external) is outgrown


# One head


@pytest.mark.asyncio
async def test_at_stable_head_refuses_while_unfinished(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.code.app.stable_head import at_stable_head

    _shipped(monkeypatch, NS)
    _store(monkeypatch, {NS: HALF})
    _call()

    async def build(_head: str) -> str:
        raise AssertionError("nothing is built over a half-applied shipment")

    with pytest.raises(OverloadedError) as err:
        await at_stable_head(_repo(), ORG, NS, build, what="drawing")
    assert err.value.extra["reason"] == "shipment_unfinished"


@pytest.mark.asyncio
@pytest.mark.parametrize("moved_to", [NEXT, HEAD])  # HEAD: a snapshot of the head's own commit
async def test_at_stable_head_builds_again_after_a_move(
    monkeypatch: pytest.MonkeyPatch, moved_to: str
) -> None:
    from server.code.app.stable_head import at_stable_head

    _shipped(monkeypatch, NS)
    states = {NS: dict(APPLIED)}
    ch = _store(monkeypatch, states)
    _call()
    heads: list[str] = []

    async def build(head: str) -> str:
        heads.append(head)
        if len(heads) == 1:
            states[NS] = {"git_head": moved_to, "index_shipment": "s2"}
        return head

    value, head, _kept = await at_stable_head(_repo(), ORG, NS, build, what="drawing")
    assert heads == [HEAD, moved_to] and (value, head) == (moved_to, moved_to)
    assert len(state_reads(ch)) == 3  # before, then one after each attempt


class _Flaky(dict):
    """State rows whose reads fail once `down` is set."""

    down = False

    def get(self, *args: Any) -> Any:
        if self.down:
            raise ConnectionError("down")
        return super().get(*args)


@pytest.mark.asyncio
async def test_at_stable_head_with_its_state_unread_is_a_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.code.app.stable_head import at_stable_head

    _shipped(monkeypatch, NS)
    states = _Flaky({NS: dict(APPLIED)})
    states.down = True
    _store(monkeypatch, states)
    _call()

    async def build(_head: str) -> str:
        raise AssertionError("nothing is built at a head that could not be read")

    with pytest.raises(BackendUnavailableError) as err:
        await at_stable_head(_repo(), ORG, NS, build, what="drawing")
    assert err.value.extra["retry_after_s"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("later", "retry_after_s"),
    [({"git_head": HEAD, "index_shipment": "s2"}, 1), (HALF, 60)],  # applied whole, half
)
async def test_at_commit_confirm_refuses_a_move_with_a_retry(
    monkeypatch: pytest.MonkeyPatch, later: dict[str, Any], retry_after_s: int
) -> None:
    from server.code.app import at_commit

    _shipped(monkeypatch, NS)
    states = {NS: dict(APPLIED)}
    _store(monkeypatch, states)
    _call()
    at = await at_commit.resolve(_repo(), ORG, NS, HEAD, op="code.symbol")
    assert at is not None and at.shipped == (ORG, NS)
    await at_commit.confirm(at, op="code.symbol")  # nothing applied: served
    states[NS] = later
    with pytest.raises(OverloadedError) as err:
        await at_commit.confirm(at, op="code.symbol")
    assert err.value.extra["reason"] == "shipment_unfinished"
    assert err.value.extra["retry_after_s"] == retry_after_s


@pytest.mark.asyncio
async def test_at_commit_confirm_retries_a_failed_read(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.code.app import at_commit

    _shipped(monkeypatch, NS)
    states = _Flaky({NS: dict(APPLIED)})
    _store(monkeypatch, states)
    _call()
    at = await at_commit.resolve(_repo(), ORG, NS, HEAD, op="code.symbol")
    states.down = True
    with pytest.raises(BackendUnavailableError) as err:
        await at_commit.confirm(at, op="code.symbol")
    assert err.value.extra["retry_after_s"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("at", [HEAD, NEXT])
async def test_at_commit_while_unfinished_is_a_retry(
    monkeypatch: pytest.MonkeyPatch, at: str
) -> None:
    from server.code.app import at_commit

    _shipped(monkeypatch, NS)
    _store(monkeypatch, {NS: HALF})
    _call()
    with pytest.raises(OverloadedError) as err:
        await at_commit.resolve(_repo(), ORG, NS, at, op="code.tests_for")
    assert err.value.extra["reason"] == "shipment_unfinished"


@pytest.mark.asyncio
async def test_at_commit_confirm_takes_the_blocks_read_after(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.code.app import at_commit
    from server.code.app.common import as_of_watch

    _shipped(monkeypatch, NS)
    ch = _store(monkeypatch, {NS: APPLIED})
    _call()
    across = await as_of_watch(_repo(), ORG, NS)
    at = await at_commit.resolve(_repo(), ORG, NS, HEAD, op="code.tests_for")
    await at_commit.confirm(at, op="code.tests_for", across=across)
    assert (await across.after())["commit"] == HEAD
    assert len(state_reads(ch)) == 2


@pytest.mark.asyncio
async def test_index_status_while_unfinished(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.code.api.models_status import CodeIndexStatusInput
    from server.code.app.index.commit_coverage import SHIPMENT_UNFINISHED
    from server.code.app.index_status import handle_code_index_status

    _shipped(monkeypatch, NS)
    _store(monkeypatch, {NS: HALF})
    _call()
    st = await handle_code_index_status(CodeIndexStatusInput(org=ORG, namespace=NS, commit=HEAD))
    assert st.fast_tier_lag == -1
    assert not st.commit_coverage.ready
    assert st.commit_coverage.waiting_on == [SHIPMENT_UNFINISHED]


@pytest.mark.asyncio
async def test_index_status_with_its_state_unread_is_a_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.code.api.models_status import CodeIndexStatusInput
    from server.code.app.index_status import handle_code_index_status

    _shipped(monkeypatch, NS)
    states = _Flaky({NS: dict(APPLIED)})
    states.down = True
    _store(monkeypatch, states)
    _call()
    with pytest.raises(BackendUnavailableError) as err:
        await handle_code_index_status(CodeIndexStatusInput(org=ORG, namespace=NS))
    assert err.value.extra["retry_after_s"] == 1


@pytest.mark.asyncio
async def test_index_status_asks_no_compiler_tier_of_a_shipped_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.code.api.models_status import CodeIndexStatusInput
    from server.code.app.index import producer_inference
    from server.code.app.index_status import handle_code_index_status

    asked: list[Any] = []

    async def tree_producers(*args: Any) -> list[str]:
        asked.append(args)  # status swallows a raise here as an advisory note
        return []

    monkeypatch.setattr(producer_inference, "tree_producers", tree_producers)
    _shipped(monkeypatch, NS)
    _store(monkeypatch, {NS: APPLIED})
    _call()
    st = await handle_code_index_status(CodeIndexStatusInput(org=ORG, namespace=NS))
    assert st.git_head == HEAD and asked == []


@pytest.mark.asyncio
async def test_shipped_statuses_share_the_status_bound(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    from server.code.app import index_status
    from server.core.tenant_pool import TenantPool

    _shipped(monkeypatch, "code-a", "code-b", "code-c")
    running, most = 0, 0

    async def status(cfg: Any, *, state: Any = None) -> str:
        nonlocal running, most
        running += 1
        most = max(most, running)
        await asyncio.sleep(0)
        running -= 1
        return cfg.namespace

    monkeypatch.setattr(index_status, "_status_slots", TenantPool(lambda: 1))
    monkeypatch.setattr(index_status, "_repo_status", status)
    entries = [entry(namespace=ns, repo=f"acme/{ns}") for ns in ("code-a", "code-b", "code-c")]
    out = await asyncio.gather(*(index_status._repo_status_cached(e) for e in entries))
    assert out == ["code-a", "code-b", "code-c"] and most == 1


# Fan-outs


@pytest.mark.asyncio
async def test_a_fan_out_member_half_applied_marks_the_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.code.api.models_search import CodeSearchInput
    from server.code.app.search.handler import handle_code_search

    _shipped(monkeypatch, NS, "code-y")
    _store(monkeypatch, {NS: APPLIED, "code-y": HALF})
    _call()
    out = await handle_code_search(
        CodeSearchInput(org=ORG, namespaces=[NS, "code-y"], query="retry")
    )
    assert out.as_of["stale"] and out.as_of["stale_reason"] == "shipment_unfinished"
    # no field added to a member's disclosure
    assert all("stale_reason" not in row for row in out.fanout["per_namespace"].values())


@pytest.mark.asyncio
async def test_tests_for_at_the_head_takes_two_state_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.code.api.models_testing import CodeTestsForInput
    from server.code.app.coverage import handle_code_tests_for

    _shipped(monkeypatch, NS)
    ch = _store(monkeypatch, {NS: APPLIED})
    _call()
    out = await handle_code_tests_for(
        CodeTestsForInput(
            org=ORG,
            namespace=NS,
            facets=[{"kind": "env_var", "name": "RETRIES"}],
            at_commit=HEAD,
        )
    )
    assert out.as_of["commit"] == HEAD
    assert len(state_reads(ch)) == 2


@pytest.mark.asyncio
async def test_warm_keys_each_question_as_code_ask_does(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """`loom code warm` asks each question as a call of its own, with the head and the
    shipment applied last that code.ask keys an abstain by."""
    from server.cli import code_maintenance
    from server.code.app import answers, common
    from server.settings import settings

    _shipped(monkeypatch, NS)
    states = {NS: dict(APPLIED)}
    _store(monkeypatch, states)
    asked: list[tuple[str, str | None]] = []

    async def ask(*_a: Any, index_head: str, across: Any, **_k: Any) -> Any:
        asked.append((index_head, across.applied))
        states[NS] = {"git_head": NEXT, "index_shipment": "s2"}  # before the next question
        return SimpleNamespace(source="synthesized", abstain=True)

    async def thresholds(*_a: Any) -> tuple[float, float, float]:
        return 0.0, 0.0, 0.0

    async def connect(*_a: Any) -> None:
        return None

    monkeypatch.setattr(answers, "ask", ask)
    monkeypatch.setattr(common, "resolve_code_thresholds", thresholds)
    monkeypatch.setattr(code_maintenance, "connect_code_plane", connect)
    monkeypatch.setattr(code_maintenance, "_identity", lambda _args: (ORG, NS))
    monkeypatch.setattr(code_maintenance, "_note", lambda **_k: None)
    monkeypatch.setattr("server.embedding.embedder.get_embedder", lambda: None)
    monkeypatch.setattr("server.llm.client.get_llm_client", lambda: None)
    monkeypatch.setattr(settings, "llm_provider", "openai")
    monkeypatch.setattr(settings, "code_ask_llm_model", "")
    questions = tmp_path / "questions.txt"
    questions.write_text("how does retry work\nwhere is the retry limit set\n")
    assert await code_maintenance._warm(argparse.Namespace(file=str(questions))) == 0
    assert asked == [(HEAD, "s1"), (NEXT, "s2")]


@pytest.mark.asyncio
async def test_grep_at_commit_at_the_head_takes_two_state_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A grep whose match leads with a definition places `at_commit` from the state the
    call read before its reads, and confirms it from the block's read after them."""
    from server.code.api.models_grep import CodeGrepInput
    from server.code.app import grep, lead

    _shipped(monkeypatch, NS)
    ch = _store(monkeypatch, {NS: APPLIED})

    async def bodies(*_a: Any, **_k: Any) -> dict[str, Any]:
        # the enclosing definition of a match, which the pattern names
        add = {"symbol": "add", "qualified_name": "add", "symbol_id": "s:add", "path": PATH}
        return {"definitions": [{**add, "kind": "function", "start_line": 1, "end_line": 2}]}

    pinned: list[str] = []
    pin = lead.pin

    async def placed(org: str, ns: str, at: str, **kwargs: Any) -> Any:
        pinned.append(at)
        return await pin(org, ns, at, **kwargs)

    monkeypatch.setattr(grep, "definitions_for", bodies)
    monkeypatch.setattr(lead, "pin", placed)
    _call()
    inp = CodeGrepInput(org=ORG, namespace=NS, pattern="add", at_commit=HEAD)
    out = await grep.handle_code_grep(inp)
    assert out.as_of["commit"] == HEAD and pinned == [HEAD]
    assert len(state_reads(ch)) == 2


@pytest.mark.asyncio
async def test_changed_paths_reads_no_shipment_state(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.code.api.models_hooks import CodeChangedPathsInput
    from server.code.app.changed_paths import handle_code_changed_paths

    _shipped(monkeypatch, NS)
    ch = _store(monkeypatch, {NS: APPLIED})
    _call()
    out = await handle_code_changed_paths(
        CodeChangedPathsInput(org=ORG, namespace=NS, base_commit=NEXT, as_of=HEAD)
    )
    assert out.reason == "no_mirror"
    assert state_reads(ch) == []


# The service diagram


@pytest.mark.asyncio
async def test_service_diagram_is_drawn_again_after_a_shipment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.code.api.models_diagram import CodeDiagramInput
    from server.code.app import groups
    from server.code.app.diagram import handler, service
    from server.core.ttl_cache import TtlCache

    _shipped(monkeypatch, NS, "code-y")
    states = {NS: dict(APPLIED), "code-y": dict(APPLIED)}
    ch = _store(monkeypatch, states)

    async def authorize(*_a: Any, **_k: Any) -> list[str]:
        return [NS, "code-y"]

    monkeypatch.setattr(groups, "authorize", authorize)
    monkeypatch.setattr(groups, "lead_of", lambda *_a, **_k: NS)
    monkeypatch.setattr(handler, "SERVICE_CACHE", TtlCache(300, name="code.diagram_service"))
    built = service.build_service
    builds = 0

    async def build(*args: Any, **kwargs: Any) -> Any:
        nonlocal builds
        builds += 1
        if builds == 1:  # a snapshot of the head's own commit, applied during the build
            states[NS] = {"git_head": HEAD, "index_shipment": "s2"}
        return await built(*args, **kwargs)

    monkeypatch.setattr(service, "build_service", build)
    _call()
    inp = CodeDiagramInput(org=ORG, namespace=NS, kind="service", repo_group="g")
    out = await handler.handle_code_diagram(inp)
    assert builds == 2 and not out.cached
    assert len(state_reads(ch)) == 3  # before, then one after each build
    _call()
    assert (await handler.handle_code_diagram(inp)).cached  # kept under the new shipment
