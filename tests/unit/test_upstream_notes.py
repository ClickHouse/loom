"""Upstream notes on the rows a read serves (`server.memory.app.upstream`) and on a search
page (`search.output.flag_upstream`): the reads behind them, what an unread or lagging
history answers, and the rank-down."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import naming
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.app import upstream
from server.memory.domain import code_change
from server.memory.domain.upstream import Edge, Version
from server.memory.store import MemoryRow, operator_edges, upstream_reads

pytestmark = pytest.mark.upstream_edges

T0 = datetime(2026, 3, 1, 12, 0, tzinfo=UTC)
NS = "team"
DEP = upstream.RowRef(NS, "a", "-", "-", "decisions/db")


def ver(key: str, mid: str, minutes: float, sha: str, *, agent: str = "a", **kw: Any) -> Version:
    stamp = T0 + timedelta(minutes=minutes)
    return Version(
        memory_key=key,
        memory_id=mid,
        agent=agent,
        user_id="-",
        session_id="-",
        version=int(stamp.timestamp() * 1e9),
        stamped_at=stamp,
        content_sha256=sha,
        actor=kw.pop("actor", f"human:{agent}"),
        namespace=kw.pop("namespace", NS),
        **kw,
    )


class Store:
    """The edges and versions one namespace holds, read as the store reads them."""

    def __init__(self) -> None:
        self.edges = [Edge("decisions/db", "assumption/pg", "depends_on", T0)]
        self.versions = [
            ver("decisions/db", "dep", -10, "d1"),
            ver("assumption/pg", "up", -20, "u1"),
            ver("assumption/pg", "up", 5, "u2"),
        ]
        self.heads: dict[Any, tuple[str, int]] = {}
        self.hidden: set[Any] = set()  # (name, identity) of each head the scope hides
        self.texts: dict[Any, str] = {}
        self.ladder_reads = 0
        self.delay = 0.0
        self.ladder_delay = 0.0

    async def counted_edges(self, org: str, namespace: str, keys: list[str], **_: Any):
        await asyncio.sleep(self.delay)
        return [e for e in self.edges if e.from_key in keys]

    async def ladder_versions(self, org: str, namespace: str, keys: list[str], **_: Any):
        self.ladder_reads += 1
        await asyncio.sleep(self.ladder_delay)
        found = {k: [v for v in self.versions if v.memory_key == k] for k in keys}
        return upstream_reads.Ladder(found, set(), {})

    async def pg_head_versions(self, *_: Any, **__: Any):
        return upstream_reads.PgHeads(self.heads, self.hidden, {})

    async def version_rows(self, org: str, namespace: str, refs: list[Any], **_: Any):
        class Row:
            def __init__(self, text: str) -> None:
                self.value_text = text

        return {ref: Row(self.texts.get(ref, f'"text of {ref[1]}"')) for ref in refs}


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> Store:
    s = Store()
    monkeypatch.setattr(operator_edges, "counted_edges", s.counted_edges)
    monkeypatch.setattr(upstream_reads, "ladder_versions", s.ladder_versions)
    monkeypatch.setattr(upstream_reads, "pg_head_versions", s.pg_head_versions)
    monkeypatch.setattr(upstream, "version_rows", s.version_rows)
    return s


@pytest.fixture
def degraded(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str, str]]:
    notes: list[tuple[str, str, str]] = []
    monkeypatch.setattr(
        upstream.degradations,
        "partial",
        lambda op, effect, reason="": notes.append((op, effect, str(reason))),
    )
    return notes


async def test_a_revised_upstream_is_listed(store: Store, degraded: list) -> None:
    found = await upstream.notes_for_rows("o", [DEP], scope=WHOLE_NAMESPACE, with_others=True)
    notes = found[DEP]
    assert notes.state == "changed"
    entries, more = upstream.change_entries(notes, NS)
    assert more == 0 and len(entries) == 1
    entry = entries[0].model_dump(mode="json")
    assert entry["key"] == "assumption/pg" and entry["change"] == "revised"
    assert entry["changed_by"] == "human:a" and entry["version_then"] is not None
    # The call that settles the note re-affirms this edge; the row was revised in place.
    assert entry["keep_call"] == {
        "op": "memory.link",
        "arguments": {
            "namespace": NS,
            "from_key": "decisions/db",
            "to_key": "assumption/pg",
            "relation": "depends_on",
            "reaffirm": True,
            "successor_key": None,
        },
    }
    flag = upstream.upstream_flag(notes)
    assert flag is not None and (flag.key, flag.change, flag.more) == (
        "assumption/pg",
        "revised",
        0,
    )
    assert degraded == []


async def test_a_row_with_no_watched_edge_costs_one_read(store: Store) -> None:
    store.edges = [Edge("decisions/db", "assumption/pg", "related_to", T0)]
    assert await upstream.notes_for_rows("o", [DEP], scope=WHOLE_NAMESPACE) == {}
    assert store.ladder_reads == 0


async def test_a_row_read_alone_serves_its_changes_with_the_state_its_guidance_reads(
    store: Store,
) -> None:
    """Fails when memory.get's upstream read answers its changes without the row's state,
    which the same answer's `use_guidance` is decided with."""
    row = MemoryRow(
        memory_id="dep",
        org="o",
        namespace=NS,
        agent="a",
        user_id="-",
        session_id="-",
        memory_key="decisions/db",
        memory_type="decision",
        value="pick a store => ClickHouse",
        confidence=1.0,
        version=1,
        pinned=False,
        created_at=T0,
        expires_at=None,
    )
    read = await upstream.upstream_changes("o", row, scope=WHOLE_NAMESPACE, op="memory.get")
    assert (len(read.changes), read.more, read.state) == (1, 0, "changed")
    store.edges = []
    assert await upstream.upstream_changes("o", row, scope=WHOLE_NAMESPACE, op="memory.get") == (
        [],
        0,
        "not_applicable",
    )


def _read_by_target(store: Store, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The namespaces the edge and version reads name, as they are named. Edges are found
    under the target alone: an edge is stored under the namespace its call names."""
    named: list[str] = []
    edges, ladder = store.counted_edges, store.ladder_versions

    async def counted_edges(org: str, namespace: str, keys: list[str], **_: Any) -> Any:
        named.append(namespace)
        return await edges(org, namespace, keys) if namespace == NS else []

    async def ladder_versions(org: str, namespace: str, keys: list[str], **kw: Any) -> Any:
        named.append(namespace)
        return await ladder(org, namespace, keys, **kw)

    monkeypatch.setattr(operator_edges, "counted_edges", counted_edges)
    monkeypatch.setattr(upstream_reads, "ladder_versions", ladder_versions)
    return named


async def test_a_labelled_rows_notes_are_read_under_its_target(
    store: Store, monkeypatch: pytest.MonkeyPatch, degraded: list[tuple[str, str, str]]
) -> None:
    """A row stored in its target's derived shadow, as a labelled write stores it, at a key
    with a watched edge. Fails when its notes are read under the shadow: no edge is stored
    there, so the row reads as having none, and its versions would be read under a label
    scope whose target is the shadow, which holds none of the shadow's label sets and reads
    every row of it. The row's notes are read under the target, answered under the row as
    the caller named it, and memory.get's keep call names the target, where the edge is."""
    named = _read_by_target(store, monkeypatch)
    labelled = DEP._replace(namespace=naming.shadow_of(NS))
    found = await upstream.notes_for_rows("o", [labelled], scope=WHOLE_NAMESPACE)
    assert found[labelled].state == "changed"
    row = MemoryRow(
        memory_id="dep",
        org="o",
        **labelled._asdict(),
        memory_type="decision",
        value="pick a store => ClickHouse",
        confidence=1.0,
        version=1,
        pinned=False,
        created_at=T0,
        expires_at=None,
    )
    read = await upstream.upstream_changes("o", row, scope=WHOLE_NAMESPACE, op="memory.get")
    (change,) = read.changes
    assert change.keep_call is not None and change.keep_call.arguments.namespace == NS
    assert set(named) == {NS} and degraded == []


async def test_a_whitespace_edit_reads_the_texts_and_settles(store: Store) -> None:
    old, new = store.versions[1], store.versions[2]
    store.texts = {
        ((old.agent, "-", "-", old.memory_key), old.version): '"Rows lock."',
        ((new.agent, "-", "-", new.memory_key), new.version): '"Rows\\n lock."',
    }
    found = await upstream.notes_for_rows("o", [DEP], scope=WHOLE_NAMESPACE)
    assert found[DEP].state == "unchanged" and found[DEP].notes == ()


async def test_an_outrun_read_answers_unknown_and_says_so(store: Store, degraded: list) -> None:
    store.delay = 0.05
    found = await upstream.notes_for_rows("o", [DEP], scope=WHOLE_NAMESPACE, slice_s=0.01)
    assert found[DEP].state == "unknown"
    assert [(op, effect) for op, effect, _ in degraded] == [
        ("memory.search", "upstream_unavailable")
    ]


async def test_the_slice_scales_with_the_latency_multiplier(
    store: Store, degraded: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A deployment that scales its op budgets for a ClickHouse across a WAN scales the
    # slice too: the read that outran 10 ms ends inside 10 ms times 20.
    monkeypatch.setattr(upstream.settings, "latency_budget_multiplier", 20.0)
    store.delay = 0.05
    found = await upstream.notes_for_rows("o", [DEP], scope=WHOLE_NAMESPACE, slice_s=0.01)
    assert found[DEP].state == "changed" and degraded == []


async def test_what_a_write_settles_is_read_past_the_slice(
    store: Store, degraded: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the notes `memory.set_aside` answers it settled are read inside the read
    path's slice, where one slow statement turns every row unknown and the answer lists
    none."""
    monkeypatch.setattr(upstream.settings, "latency_budget_multiplier", 1.0)
    store.delay = upstream.SLICE_S * 2
    slow = await upstream.notes_for_rows("o", [DEP], scope=WHOLE_NAMESPACE)
    assert slow[DEP].state == "unknown"
    degraded.clear()
    found = await upstream.key_notes(
        "o", NS, DEP.memory_key, scope=WHOLE_NAMESPACE, op="memory.set_aside"
    )
    [note] = found[DEP].notes
    assert note.edge.to_key == "assumption/pg" and [c.kind for c in note.changes] == ["revised"]
    assert degraded == []


def _kept_heads(
    monkeypatch: pytest.MonkeyPatch,
    *,
    delay: float = 0.0,
    fail: Exception | None = None,
    wait: Callable[[str], Any] | None = None,
) -> list[str]:
    """Under the Postgres authority, the read of the shadow's kept heads before the ladder
    (`upstream_reads.pg_kept_heads`) takes `delay` seconds, and then awaits `wait` of its
    namespace where given, then raises `fail` or finds no kept head; the namespaces it is
    sent for. The slice is `SLICE_S` alone."""
    from server.core import label_scope

    sent: list[str] = []

    async def kept_heads(org: str, namespace: str, *_: Any, **__: Any) -> dict:
        sent.append(namespace)
        await asyncio.sleep(delay)
        if wait is not None:
            await wait(namespace)
        if fail is not None:
            raise fail
        return {}

    async def scope(*_: Any, **__: Any) -> Any:
        return SimpleNamespace()

    monkeypatch.setattr(upstream.settings, "latency_budget_multiplier", 1.0)
    monkeypatch.setattr("server.core.pg.enabled", lambda: True)
    monkeypatch.setattr(label_scope, "scope", scope)
    monkeypatch.setattr(upstream_reads, "pg_kept_heads", kept_heads)
    return sent


def _other_namespace(
    store: Store, monkeypatch: pytest.MonkeyPatch, *, delay: float = 0.0, fail: bool = False
) -> upstream.RowRef:
    """A row in a second namespace, `other`, that holds what `NS` holds; its ladder takes
    `delay` seconds, then fails with `fail`. The row."""
    ladder = store.ladder_versions

    async def ladder_versions(org: str, namespace: str, keys: list[str], **kw: Any) -> Any:
        if namespace != "other":
            return await ladder(org, namespace, keys, **kw)
        await asyncio.sleep(delay)
        if fail:
            raise RuntimeError("the statement failed")
        read = await ladder(org, NS, keys, **kw)
        moved = {k: [replace(v, namespace="other") for v in vs] for k, vs in read.versions.items()}
        return read._replace(versions=moved)

    monkeypatch.setattr(upstream_reads, "ladder_versions", ladder_versions)
    return upstream.RowRef("other", "a", "-", "-", "decisions/db")


async def test_the_kept_heads_read_runs_outside_the_slice(
    store: Store, degraded: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the read of the shadow's kept heads runs inside the notes' slice: its
    statement plans every journal partition, and a read that takes past the slice answers
    the row unknown where it changed."""
    sent = _kept_heads(monkeypatch, delay=upstream.SLICE_S * 3)
    found = await upstream.notes_for_rows("o", [DEP], scope=WHOLE_NAMESPACE)
    assert found[DEP].state == "changed" and degraded == []
    assert sent == [NS] and store.ladder_reads == 1


async def test_the_slice_bounds_the_reads_after_the_kept_heads(
    store: Store, degraded: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the slice's clock does not start again once the kept heads are read: a
    ladder that then takes past what the slice had left answers the row unknown."""
    sent = _kept_heads(monkeypatch, delay=upstream.SLICE_S * 3)
    store.ladder_delay = upstream.SLICE_S * 2
    found = await upstream.notes_for_rows("o", [DEP], scope=WHOLE_NAMESPACE)
    assert found[DEP].state == "unknown" and sent == [NS]
    assert degraded == [("memory.search", "upstream_unavailable", "TimeoutError")]


async def test_a_failed_kept_heads_read_answers_unknown(
    store: Store, degraded: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A read of the kept heads that fails, or outruns the Postgres statement timeout, which
    reaches the notes as the same error, answers the row unknown and names the failure, as
    a failed read inside the slice does; the ladder is not read."""
    from server.core import pg

    timed_out = pg.PostgresUnavailableError("canceling statement due to statement timeout")
    sent = _kept_heads(monkeypatch, fail=timed_out)
    found = await upstream.notes_for_rows("o", [DEP], scope=WHOLE_NAMESPACE)
    assert found[DEP].state == "unknown" and sent == [NS] and store.ladder_reads == 0
    assert degraded == [("memory.search", "upstream_unavailable", "PostgresUnavailableError")]


async def test_a_kept_heads_read_past_its_budget_answers_unknown(
    store: Store, degraded: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a kept heads' read runs past the budget of the notes' kept heads'
    statements: it ends at the budget, not when Postgres answers, and the row answers
    unknown."""
    monkeypatch.setattr(upstream, "KEPT_HEADS_S", 0.1)
    sent = _kept_heads(monkeypatch, delay=1.0)
    loop = asyncio.get_running_loop()
    start = loop.time()
    found = await upstream.notes_for_rows("o", [DEP], scope=WHOLE_NAMESPACE)
    assert loop.time() - start < 0.5
    assert found[DEP].state == "unknown" and sent == [NS] and store.ladder_reads == 0
    assert degraded == [("memory.search", "upstream_unavailable", "TimeoutError")]


async def test_the_multiplier_does_not_scale_the_kept_heads_budget(
    store: Store, degraded: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when `latency_budget_multiplier` scales the kept heads' budget: it scales the
    ClickHouse slice, while the budget bounds Postgres's own planning and locking, so a
    kept heads' read past the budget answers unknown however large the multiplier."""
    monkeypatch.setattr(upstream, "KEPT_HEADS_S", 0.1)
    sent = _kept_heads(monkeypatch, delay=0.3)
    monkeypatch.setattr(upstream.settings, "latency_budget_multiplier", 20.0)
    found = await upstream.notes_for_rows("o", [DEP], scope=WHOLE_NAMESPACE)
    assert found[DEP].state == "unknown" and sent == [NS] and store.ladder_reads == 0
    assert degraded == [("memory.search", "upstream_unavailable", "TimeoutError")]


async def test_the_budget_spans_the_read_made_again(
    store: Store, degraded: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the read made again once the writes are published gets a budget of its
    own: each kept heads' read takes most of the budget, so the second one runs out of it
    and the row answers unknown where the history then holds its upstream's revision."""
    monkeypatch.setattr(upstream, "KEPT_HEADS_S", 0.2)
    revised = ver("assumption/pg", "up", 6, "u3")
    store.heads = {(NS, ("a", "-", "-", "assumption/pg")): ("up", revised.version)}
    waits = _publication(monkeypatch, lambda: store.versions.append(revised))
    sent = _kept_heads(monkeypatch, delay=0.13)
    found = await upstream.notes_for_rows("o", [DEP], scope=WHOLE_NAMESPACE)
    assert found[DEP].state == "unknown" and len(waits) == 1 and sent == [NS, NS]
    assert store.ladder_reads == 1
    assert degraded == [("memory.search", "upstream_unavailable", "TimeoutError")]


async def test_a_namespace_pausing_stops_the_whole_reads_clock(
    store: Store, degraded: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The slice is the whole read's: while one namespace's kept heads are read, another
    namespace's ladder, past the slice on its own, runs with the clock stopped, and both
    rows answer."""
    slow = {NS: upstream.SLICE_S * 3}

    async def wait(namespace: str) -> None:
        await asyncio.sleep(slow.get(namespace, 0.0))

    sent = _kept_heads(monkeypatch, wait=wait)
    other = _other_namespace(store, monkeypatch, delay=upstream.SLICE_S * 2)
    found = await upstream.notes_for_rows("o", [DEP, other], scope=WHOLE_NAMESPACE)
    assert found[DEP].state == "changed" and found[other].state == "changed"
    assert sorted(sent) == sorted([NS, "other"]) and degraded == []


async def test_a_namespace_failing_while_another_is_paused_ends_the_read(
    store: Store, degraded: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a namespace's kept heads' read that ends after another namespace's
    failure ended the read starts the closed slice's clock again, which raises in that
    namespace's read: both rows answer unknown with the failure named, and the paused
    namespace's read goes on to its ladder."""
    failed = asyncio.Event()
    laddered = asyncio.Event()

    async def wait(namespace: str) -> None:
        if namespace == NS:
            await failed.wait()
            await asyncio.sleep(0.01)

    _kept_heads(monkeypatch, wait=wait)
    other = _other_namespace(store, monkeypatch, fail=True)
    ladder = upstream_reads.ladder_versions

    async def ladder_versions(org: str, namespace: str, keys: list[str], **kw: Any) -> Any:
        if namespace == "other":
            try:
                return await ladder(org, namespace, keys, **kw)
            finally:
                failed.set()
        laddered.set()
        return await ladder(org, namespace, keys, **kw)

    monkeypatch.setattr(upstream_reads, "ladder_versions", ladder_versions)
    found = await upstream.notes_for_rows("o", [DEP, other], scope=WHOLE_NAMESPACE)
    assert found[DEP].state == "unknown" and found[other].state == "unknown"
    assert degraded == [("memory.search", "upstream_unavailable", "RuntimeError")]
    await asyncio.wait_for(laddered.wait(), 1.0)
    await asyncio.sleep(0.05)  # the paused namespace's read ends before the fakes go


async def test_a_slice_that_ran_out_is_not_paused() -> None:
    """Fails when a kept heads' read starts on a slice whose time is up but whose timeout
    has not fired yet: the read would stop the clock and wait for Postgres before the read
    ends in `TimeoutError` anyway."""
    loop = asyncio.get_running_loop()
    async with asyncio.timeout(10) as limit:
        with upstream._in_slice(limit, upstream._KeptBudget(1.0)):
            limit.reschedule(loop.time() - 1)
            with pytest.raises(TimeoutError):
                async with upstream._outside_slice():
                    pass
            limit.reschedule(loop.time() + 10)


@pytest.mark.parametrize("joining", [False, True], ids=["first", "joining"])
async def test_a_spent_budget_sends_no_kept_heads_statement(joining: bool) -> None:
    """Fails when a kept heads' statement starts on a spent budget, the first one or one
    joining another under way: it would take a connection and send its query before a
    timeout of zero or less cuts it."""
    budget = upstream._KeptBudget(1.0 if joining else 0.0)
    entered: list[bool] = []
    async with asyncio.timeout(10) as limit:
        with upstream._in_slice(limit, budget):
            async with contextlib.AsyncExitStack() as under_way:
                if joining:
                    await under_way.enter_async_context(upstream._outside_slice())
                    budget.left = 0.0
                with pytest.raises(TimeoutError):
                    async with upstream._outside_slice():
                        entered.append(True)
    assert entered == []


def _publication(monkeypatch: pytest.MonkeyPatch, published: Any) -> list[tuple]:
    """The waits for a namespace's writes to reach ClickHouse; each runs `published`."""
    from server.memory.app.search import pg_validation

    waits: list[tuple] = []

    async def admit(org: str, namespaces: list[str], owed: int, **_kw: object) -> bool:
        waits.append((org, namespaces, owed))
        published()
        return True

    monkeypatch.setattr(pg_validation, "admit", admit)
    return waits


async def test_a_lagging_history_is_read_again_once_published(
    store: Store, degraded: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The Postgres head is a revision the ClickHouse history does not hold yet: the notes
    # wait for the namespace's writes, then name it.
    from server.memory.store import pg_memory

    revised = ver("assumption/pg", "up", 6, "u3")
    store.heads = {(NS, ("a", "-", "-", "assumption/pg")): ("up", revised.version)}
    waits = _publication(monkeypatch, lambda: store.versions.append(revised))
    found = await upstream.notes_for_rows("o", [DEP], scope=WHOLE_NAMESPACE)
    assert found[DEP].state == "changed"
    assert [c.row.content_sha256 for n in found[DEP].notes for c in n.changes] == ["u3"]
    assert waits == [("o", [NS, naming.shadow_of(NS)], pg_memory.MEMORY_ROW)]
    assert store.ladder_reads == 2 and degraded == []


async def test_a_labelled_rows_lagging_history_waits_for_the_shadows_writes(
    store: Store, degraded: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under the Postgres authority, a labelled row, stored in the derived shadow, whose
    upstream's head is a revision the ClickHouse history does not hold yet. A labelled
    head's delivery is owed under the shadow, and the wait sees only the deliveries of the
    namespaces it names. Fails when the wait names the target alone: the revision is not
    published, so the notes stay unknown. The wait names both names, and the notes name
    the revision."""
    from server.memory.app.search import pg_validation
    from server.memory.store import pg_memory

    shadow = naming.shadow_of(NS)
    revised = ver("assumption/pg", "up", 6, "u3")
    store.heads = {(NS, ("a", "-", "-", "assumption/pg")): ("up", revised.version)}
    waits: list[list[str]] = []

    async def admit(org: str, namespaces: list[str], owed: int, **_kw: object) -> bool:
        waits.append(list(namespaces))
        assert owed == pg_memory.MEMORY_ROW
        if shadow in namespaces:
            store.versions.append(revised)
        return True

    monkeypatch.setattr(pg_validation, "admit", admit)
    labelled = DEP._replace(namespace=shadow)
    found = await upstream.notes_for_rows("o", [labelled], scope=WHOLE_NAMESPACE)
    assert found[labelled].state == "changed"
    assert [c.row.content_sha256 for n in found[labelled].notes for c in n.changes] == ["u3"]
    assert waits == [[NS, shadow]] and degraded == []


async def test_a_history_lagging_past_the_wait_answers_unknown(
    store: Store, degraded: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.memory.app.pg_admission import ProjectionBehindError

    store.heads = {(NS, ("a", "-", "-", "assumption/pg")): ("up", 1)}

    def behind() -> None:
        raise ProjectionBehindError("earlier writes have not reached search yet")

    waits = _publication(monkeypatch, behind)
    found = await upstream.notes_for_rows("o", [DEP], scope=WHOLE_NAMESPACE)
    assert found[DEP].state == "unknown" and len(waits) == 1
    assert [(effect, reason) for _, effect, reason in degraded] == [
        ("upstream_unavailable", "projection_lag")
    ]


async def test_a_failed_read_and_a_lagging_namespace_write_one_note(
    store: Store, degraded: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the handler of a failed read and the code after it each write a note, or
    when the note drops the failure or a namespace's own reason: a read that ends in the
    handler names both in one `upstream_unavailable` note and raises nothing."""
    store.heads = {(NS, ("a", "-", "-", "assumption/pg")): ("up", 1)}
    other = upstream.RowRef("other", "a", "-", "-", "decisions/db")
    read = upstream._namespace_notes
    lagged = asyncio.Event()

    async def namespace_notes(org: str, namespace: str, *rest: Any) -> Any:
        if namespace == "other":
            await lagged.wait()
            raise RuntimeError("the statement failed")
        found = await read(org, namespace, *rest)
        lagged.set()
        return found

    monkeypatch.setattr(upstream, "_namespace_notes", namespace_notes)
    found = await upstream.notes_for_rows("o", [DEP, other], scope=WHOLE_NAMESPACE, slice_s=5.0)
    assert found[DEP].state == "unknown" and found[other].state == "unknown"
    assert degraded == [("memory.search", "upstream_unavailable", "RuntimeError, projection_lag")]


async def test_a_hidden_head_the_history_has_not_received_leaves_its_name_no_version(
    store: Store, degraded: list
) -> None:
    """Under the Postgres authority the label scope hides the row's head, a version above
    every version the history holds of the row under its name. Fails when the older version
    stands for the key, which reads the row as live and serves its notes, or when the
    identity reads as lagging, a lag that never clears. The identity's list under that
    name answers as missing."""
    own = DEP[1:]
    store.versions = [replace(v, namespace=NS) for v in store.versions]
    store.hidden = {(NS, own)}
    read = await upstream.read_keys(
        "o", NS, ["decisions/db", "assumption/pg"], scope=WHOLE_NAMESPACE
    )
    assert read.versions["decisions/db"] == [] and read.heads == {}
    assert own not in read.cut
    assert upstream.live_identities(read, "decisions/db", datetime.now(UTC)) == set()
    found = await upstream.notes_for_rows("o", [DEP], scope=WHOLE_NAMESPACE)
    assert found[DEP].state == "unknown" and store.ladder_reads == 2
    assert [(effect, reason) for _, effect, reason in degraded] == [
        ("upstream_unavailable", "history_cut")
    ]


def _edge_row(to_key: str, **over: Any) -> dict[str, Any]:
    """A `memory.link` row from the decision, as the handler builds it."""
    return {
        "org": "o",
        "namespace": NS,
        "from_key": "decisions/db",
        "to_key": to_key,
        "relation": "depends_on",
        "label": "",
        "explanation": "the lock order rests on it",
        "evidence": [],
        "confidence": 1.0,
        "weight": 1.0,
        "author": "ana",
        "run_id": "-",
        "created_at": T0.replace(tzinfo=None),
        "tombstoned_at": None,
        "declared_at": T0.replace(tzinfo=None),
    } | over


async def test_a_key_the_history_has_not_caught_up_with_is_written_and_live(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Under the Postgres authority a first write answers at its commit, before its
    # ClickHouse flush. Fails when the link that follows at once calls the key unknown,
    # or a re-point removes the edge to a row that is live.
    from server.memory.app import upstream_settle
    from server.memory.domain.upstream import Successor

    stored: list[dict[str, Any]] = []

    async def watched_edge_rows(*_: Any, **__: Any) -> list[dict[str, Any]]:
        return stored

    monkeypatch.setattr(operator_edges, "watched_edge_rows", watched_edge_rows)
    store.heads = {(NS, ("a", "-", "-", "assumption/new")): ("new", 1)}
    plan = await upstream_settle.plan_link(
        _edge_row("assumption/new"), reaffirm=False, successor_key=None
    )
    assert not plan.upstream_unknown and plan.upstream_not_live == []

    # The row the decision rested on was replaced at another key, and another writer's
    # row at the old key is committed but not flushed yet.
    replaced = replace(store.versions[2], version=store.versions[2].version + 1)
    store.versions.append(replace(replaced, status="superseded", superseded_by="s2"))
    store.heads = {(NS, ("b", "-", "-", "assumption/pg")): ("up-b", 1)}
    stored.append(_edge_row("assumption/pg"))

    async def successor_chains(*_: Any, **__: Any) -> dict[str, Any]:
        return {"s2": (Successor("assumption/pg-v2", "s2", "a", "-", "-", "h2"), "human:a")}

    monkeypatch.setattr(upstream, "successor_chains", successor_chains)
    plan = await upstream_settle.plan_link(
        _edge_row("assumption/pg"), reaffirm=True, successor_key="assumption/pg-v2"
    )
    assert plan.kept_old_edge is not None and plan.kept_old_edge.reason == "live_rows_remain"
    assert [(w["to_key"], w["tombstoned_at"]) for w in plan.writes] == [
        ("assumption/pg-v2", None),
        ("assumption/pg", None),
    ]


# When the decision first rested on the upstream, before the link the tests make at T0.
DECLARED = (T0 - timedelta(days=3)).replace(tzinfo=None, microsecond=250)


async def _plan(
    monkeypatch: pytest.MonkeyPatch,
    stored: list[dict[str, Any]],
    row: dict[str, Any],
    *,
    reaffirm: bool = False,
    successor_key: str | None = None,
) -> Any:
    """`plan_link` for `row` over the stored edges `stored`."""
    from server.memory.app import upstream_settle

    async def watched_edge_rows(*_: Any, **__: Any) -> list[dict[str, Any]]:
        return [dict(r) for r in stored]

    monkeypatch.setattr(operator_edges, "watched_edge_rows", watched_edge_rows)
    return await upstream_settle.plan_link(row, reaffirm=reaffirm, successor_key=successor_key)


async def test_a_reaffirm_keeps_the_declaration(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Fails when a re-affirm or a re-point writes the edge as declared at its write time:
    # it only says the dependency still holds.
    from server.memory.domain.upstream import Successor

    stored = [_edge_row("assumption/pg", created_at=DECLARED, declared_at=DECLARED)]
    plan = await _plan(monkeypatch, stored, _edge_row("assumption/pg"), reaffirm=True)
    assert [(w["to_key"], w["declared_at"]) for w in plan.writes] == [("assumption/pg", DECLARED)]

    up = store.versions[2]
    store.versions.append(
        replace(up, version=up.version + 1, status="superseded", superseded_by="s2")
    )

    async def successor_chains(*_: Any, **__: Any) -> dict[str, Any]:
        return {"s2": (Successor("assumption/pg-v2", "s2", "a", "-", "-", "h2"), "human:a")}

    monkeypatch.setattr(upstream, "successor_chains", successor_chains)
    plan = await _plan(
        monkeypatch,
        stored,
        _edge_row("assumption/pg"),
        reaffirm=True,
        successor_key="assumption/pg-v2",
    )
    assert [(w["to_key"], w["tombstoned_at"] is None, w["declared_at"]) for w in plan.writes] == [
        ("assumption/pg-v2", True, DECLARED),
        ("assumption/pg", False, DECLARED),
    ]


async def test_a_plain_relink_of_a_live_edge_keeps_the_declaration(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Fails when re-linking a live edge declares it again: the caller's fields are written,
    # and the write time alone is what settles.
    stored = [_edge_row("assumption/pg", author="ana", declared_at=DECLARED)]
    row = _edge_row("assumption/pg", author="bo", explanation="still the lock order")
    plan = await _plan(monkeypatch, stored, row)
    (written,) = plan.writes
    assert (written["author"], written["explanation"]) == ("bo", "still the lock order")
    assert written["declared_at"] == DECLARED and written["created_at"] == T0.replace(tzinfo=None)


async def test_a_relink_of_a_removed_edge_declares_it_again(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    removed = _edge_row("assumption/pg", declared_at=DECLARED, tombstoned_at=DECLARED)
    plan = await _plan(monkeypatch, [removed], _edge_row("assumption/pg"))
    assert [w["declared_at"] for w in plan.writes] == [T0.replace(tzinfo=None)]


async def test_an_edge_without_a_declaration_stays_without_one(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    # An edge an older build wrote has no declaration; writing it again gives it none, so
    # the time the upstream rule reads for it does not move.
    stored = [_edge_row("assumption/pg", declared_at=None)]
    for reaffirm in (False, True):
        plan = await _plan(monkeypatch, stored, _edge_row("assumption/pg"), reaffirm=reaffirm)
        assert [w["declared_at"] for w in plan.writes] == [None]


async def test_a_repoint_moves_every_authors_live_row_of_the_old_edge(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Each author holds a row of the edge; with no live row left at the old key the edge
    # leaves it whoever declared it, or the other author's row would keep it live there.
    # The newest row is copied to the successor, the caller's own row goes with it, and a
    # removed row stays removed.
    from server.memory.domain.upstream import Successor

    up = store.versions[2]
    store.versions.append(
        replace(up, version=up.version + 1, status="superseded", superseded_by="s2")
    )

    async def successor_chains(*_: Any, **__: Any) -> dict[str, Any]:
        return {"s2": (Successor("assumption/pg-v2", "s2", "a", "-", "-", "h2"), "human:a")}

    monkeypatch.setattr(upstream, "successor_chains", successor_chains)
    stored = [
        _edge_row("assumption/pg", author="ana", created_at=DECLARED, declared_at=DECLARED),
        _edge_row("assumption/pg", author="bo", created_at=DECLARED, declared_at=DECLARED),
        _edge_row("assumption/pg", author="cy", created_at=DECLARED, tombstoned_at=DECLARED),
    ]
    plan = await _plan(
        monkeypatch,
        stored,
        _edge_row("assumption/pg"),
        reaffirm=True,
        successor_key="assumption/pg-v2",
    )
    assert [(w["to_key"], w["author"], w["tombstoned_at"] is None) for w in plan.writes] == [
        ("assumption/pg-v2", "bo", True),
        ("assumption/pg-v2", "ana", True),
        ("assumption/pg", "ana", False),
        ("assumption/pg", "bo", False),
    ]


def _kept(stored: list[dict[str, Any]], writes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The rows `loom.operator_edges` keeps once `writes` land on `stored`: one per author
    of an edge, the newest by `created_at` in whole seconds, as the `DateTime` column holds
    it (`ReplacingMergeTree(created_at)`), a tie to the later write."""
    kept: dict[tuple[str, str, str, str], dict[str, Any]] = {}
    for r in [*stored, *writes]:
        k = (r["from_key"], r["to_key"], r["relation"], r["author"])
        at = r["created_at"].replace(microsecond=0)
        if k not in kept or at >= kept[k]["created_at"].replace(microsecond=0):
            kept[k] = r
    return list(kept.values())


def _replaced_at_v2(store: Store, monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """The upstream row replaced by one at `assumption/pg-v2`; the successor reads, counted."""
    from server.memory.domain.upstream import Successor

    up = store.versions[2]
    store.versions.append(
        replace(up, version=up.version + 1, status="superseded", superseded_by="s2")
    )
    calls: list[int] = []

    async def successor_chains(*_: Any, **__: Any) -> dict[str, Any]:
        calls.append(1)
        return {"s2": (Successor("assumption/pg-v2", "s2", "a", "-", "-", "h2"), "human:a")}

    monkeypatch.setattr(upstream, "successor_chains", successor_chains)
    return calls


def _replacing(store: Store, monkeypatch: pytest.MonkeyPatch) -> Callable[[str, str], None]:
    """A function that replaces the newest row at one key by a new row at another, with
    the successor read that follows each replacement."""
    from server.memory.domain.upstream import Successor

    chains: dict[str, Any] = {}

    async def successor_chains(*_: Any, **__: Any) -> dict[str, Any]:
        return chains

    monkeypatch.setattr(upstream, "successor_chains", successor_chains)

    def replace_row(at: str, to: str) -> None:
        head = max((v for v in store.versions if v.memory_key == at), key=lambda v: v.version)
        new = f"r{len(chains)}"
        chains[new] = (Successor(to, new, "a", "-", "-", f"h{new}"), "human:a")
        store.versions.append(
            replace(head, version=head.version + 1, status="superseded", superseded_by=new)
        )
        store.versions.append(ver(to, new, 10 + len(chains), f"x{new}"))

    return replace_row


async def test_a_repoint_moves_another_authors_row_and_answers_as_for_its_own(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Fails when a re-point leaves another author's row of the old edge live nowhere: that
    # author asked for nothing. The row goes to the successor under its author with its
    # fields and declaration, older than the call's copy, so the edge the notes read there
    # is the caller's; the answer and the reads are those of the call with no other row.
    from server.memory.api.models_graph import MemoryLinkOutput

    successors = _replaced_at_v2(store, monkeypatch)
    ana = _edge_row(
        "assumption/pg",
        author="ana",
        created_at=DECLARED + timedelta(days=1),
        declared_at=DECLARED,
    )
    bo = _edge_row(
        "assumption/pg",
        author="bo",
        explanation="the replica order rests on it",
        confidence=0.5,
        run_id="run-bo",
        created_at=DECLARED,
        declared_at=DECLARED - timedelta(days=1),
    )
    echo = MemoryLinkOutput(
        linked=True, from_key="decisions/db", to_key="assumption/pg", relation="depends_on"
    )
    answers, reads, kept = [], [], []
    for stored in ([ana], [ana, bo]):
        store.ladder_reads, successors[:] = 0, []
        plan = await _plan(
            monkeypatch,
            stored,
            _edge_row("assumption/pg"),
            reaffirm=True,
            successor_key="assumption/pg-v2",
        )
        answers.append(plan.answer(echo).model_dump())
        reads.append((store.ladder_reads, len(successors)))
        kept = _kept(stored, plan.writes)
    assert answers[0] == answers[1] and reads[0] == reads[1]
    live = {(r["to_key"], r["author"]): r for r in kept if r["tombstoned_at"] is None}
    assert sorted(live) == [("assumption/pg-v2", "ana"), ("assumption/pg-v2", "bo")]
    moved, copy = live[("assumption/pg-v2", "bo")], live[("assumption/pg-v2", "ana")]
    assert moved == bo | {"to_key": "assumption/pg-v2", "created_at": moved["created_at"]}
    assert moved["created_at"] < copy["created_at"]
    (edge,) = operator_edges.collapse(list(live.values()))
    assert edge is copy


async def test_a_repoint_onto_a_successor_rested_on_already_keeps_its_newest_row(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The dependent rests on the successor already, so the call writes no copy there and
    # settles nothing there: another author's row moved from the old key lands older than
    # the edge's newest row at the successor, whose write time the notes read, and the
    # note on the successor's revision since stays open and unlisted.
    _replaced_at_v2(store, monkeypatch)
    store.versions += [
        ver("assumption/pg-v2", "s2", -2 * 24 * 60, "p1"),
        ver("assumption/pg-v2", "s2", 1, "p2"),
    ]
    there = _edge_row(
        "assumption/pg-v2",
        author="ana",
        created_at=DECLARED + timedelta(days=2),
        declared_at=DECLARED + timedelta(days=2),
    )
    ana = _edge_row("assumption/pg", author="ana", created_at=DECLARED, declared_at=DECLARED)
    bo = ana | {"author": "bo", "explanation": "the replica order rests on it"}
    stored = [there, ana, bo]
    plan = await _plan(
        monkeypatch,
        stored,
        _edge_row("assumption/pg"),
        reaffirm=True,
        successor_key="assumption/pg-v2",
    )
    live = [r for r in _kept(stored, plan.writes) if r["tombstoned_at"] is None]
    assert sorted((r["to_key"], r["author"]) for r in live) == [
        ("assumption/pg-v2", "ana"),
        ("assumption/pg-v2", "bo"),
    ]
    (edge,) = operator_edges.collapse(live)
    assert edge is there
    (moved,) = (r for r in live if r["author"] == "bo")
    assert moved["created_at"] == there["created_at"] - timedelta(seconds=1)
    assert moved["explanation"] == "the replica order rests on it"
    assert plan.outranked == {}
    assert {n.upstream_key for n in plan.notes_settled} == {"assumption/pg"}
    assert store.ladder_reads == 1


@pytest.mark.parametrize(
    ("removed", "moved"),
    [(timedelta(days=-1), True), (timedelta(days=1), False), (timedelta(days=3), False)],
    ids=["before_its_row", "after_its_row", "after_the_moved_date"],
)
async def test_an_author_who_removed_the_edge_at_the_successor_since_is_not_moved_there(
    store: Store, monkeypatch: pytest.MonkeyPatch, removed: timedelta, moved: bool
) -> None:
    # An author's removal of the edge at the successor written after its row at the old key
    # is its position there, older or newer than the date a moved row would take: fails
    # when a moved row overrides or races it. A removal written before that row is an older
    # word its row at the old key replaced: fails when it keeps the row from moving.
    _replaced_at_v2(store, monkeypatch)
    newest = DECLARED + timedelta(days=2)
    there = _edge_row("assumption/pg-v2", author="ana", created_at=newest, declared_at=newest)
    gone_at = DECLARED + removed
    gone = there | {"author": "bo", "created_at": gone_at, "tombstoned_at": gone_at}
    ana = _edge_row("assumption/pg", author="ana", created_at=DECLARED, declared_at=DECLARED)
    bo = ana | {"author": "bo", "explanation": "the replica order rests on it"}
    stored = [there, gone, ana, bo]
    plan = await _plan(
        monkeypatch,
        stored,
        _edge_row("assumption/pg"),
        reaffirm=True,
        successor_key="assumption/pg-v2",
    )
    assert [(w["to_key"], w["author"], w["tombstoned_at"] is None) for w in plan.writes] == [
        *([("assumption/pg-v2", "bo", True)] if moved else []),
        ("assumption/pg", "ana", False),
        ("assumption/pg", "bo", False),
    ]
    live = [r for r in _kept(stored, plan.writes) if r["tombstoned_at"] is None]
    assert sorted((r["to_key"], r["author"], r["explanation"]) for r in live) == [
        ("assumption/pg-v2", "ana", "the lock order rests on it"),
        *([("assumption/pg-v2", "bo", "the replica order rests on it")] if moved else []),
    ]


async def test_a_row_moved_onto_its_authors_older_removal_at_the_successor_stays_live(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The dependent rests on the successor through a row older than an author's removal of
    # the edge there, and that removal is older than the author's row at the old key. A
    # moved row dated below the edge's newest row there loses to the removal: fails when
    # the author's row ends live nowhere. It lands one second after the removal instead.
    _replaced_at_v2(store, monkeypatch)
    rested = DECLARED - timedelta(days=2)
    there = _edge_row("assumption/pg-v2", author="ana", created_at=rested, declared_at=rested)
    gone_at = DECLARED - timedelta(days=1)
    gone = there | {"author": "bo", "created_at": gone_at, "tombstoned_at": gone_at}
    bo = _edge_row(
        "assumption/pg",
        author="bo",
        explanation="the replica order rests on it",
        confidence=0.5,
        created_at=DECLARED,
        declared_at=DECLARED,
    )
    stored = [there, gone, bo]
    plan = await _plan(
        monkeypatch,
        stored,
        _edge_row("assumption/pg"),
        reaffirm=True,
        successor_key="assumption/pg-v2",
    )
    live = [r for r in _kept(stored, plan.writes) if r["tombstoned_at"] is None]
    assert sorted((r["to_key"], r["author"], r["explanation"]) for r in live) == [
        ("assumption/pg-v2", "ana", "the lock order rests on it"),
        ("assumption/pg-v2", "bo", "the replica order rests on it"),
    ]
    (moved,) = (r for r in live if r["author"] == "bo")
    assert moved == bo | {
        "to_key": "assumption/pg-v2",
        "created_at": gone_at + timedelta(seconds=1),
    }


@pytest.mark.parametrize(
    ("named", "removed", "refuted", "revised_since", "listed"),
    [
        (True, timedelta(days=1), False, False, True),
        (False, timedelta(days=1), False, False, True),
        (True, timedelta(days=1), False, True, False),
        (True, timedelta(days=2, seconds=1), False, False, False),
        (True, timedelta(days=2, seconds=1), True, False, True),
    ],
    ids=[
        "named_successor",
        "other_replacement",
        "revised_since",
        "same_second",
        "same_second_refuted",
    ],
)
async def test_a_moved_row_that_becomes_the_edge_at_a_replacement_answers_the_notes_it_clears(
    store: Store,
    monkeypatch: pytest.MonkeyPatch,
    named: bool,
    removed: timedelta,
    refuted: bool,
    revised_since: bool,
    listed: bool,
) -> None:
    # A row moved one second after its author's older removal at a replacement is the
    # edge's newest row there, so its date clears the dependent's note on that key's
    # revision before it: fails when the answer leaves that note out of notes_settled. A
    # replacement the call does not name is read once more for it. A note still open on
    # the moved row, the key revised again since, is not listed. A moved row that takes
    # the edge in the same second, by the author tie-break, moves no write time and clears
    # no revision, but the edge's author and declaration change with it: ana's edge, first
    # declared and not by the dependent's writer, leaves a refutation of the row there open
    # whenever it began, and bo's, re-linked after its declaration, reads it from its write
    # time on, so the refutation before that clears and is listed. Times are whole seconds,
    # as the table stores them.
    from server.memory.api.models_graph import MemoryLinkOutput
    from server.memory.domain.upstream import Successor

    day = 24 * 60
    store.versions[0] = ver("decisions/db", "dep", -6 * day, "d1")
    for mid, sha, to in [("up", "u2", "s2"), ("up2", "w1", "s3")][: 1 if named else 2]:
        head = ver("assumption/pg", mid, 6, sha, agent="b" if mid == "up2" else "a")
        store.versions.append(replace(head, status="superseded", superseded_by=to))
    first = ver("assumption/pg-v2", "s2", -5.5 * day, "p1", memory_type="hypothesis")
    if refuted:
        change = replace(
            ver("assumption/pg-v2", "s2", -5.25 * day, "p1", memory_type="hypothesis"),
            state="refuted",
            actor="human:eli",
        )
    else:
        change = ver("assumption/pg-v2", "s2", -4.5 * day, "p2", memory_type="hypothesis")
    store.versions += [first, change]
    if revised_since:
        store.versions.append(
            ver("assumption/pg-v2", "s2", -3.5 * day, "p3", memory_type="hypothesis")
        )

    async def successor_chains(*_: Any, **__: Any) -> dict[str, Any]:
        return {
            "s2": (Successor("assumption/pg-v2", "s2", "a", "-", "-", "h2"), "human:a"),
            "s3": (Successor("assumption/pg-v3", "s3", "b", "-", "-", "h3"), "human:b"),
        }

    monkeypatch.setattr(upstream, "successor_chains", successor_chains)
    at = DECLARED.replace(microsecond=0)
    rested = at - timedelta(days=2)
    gone_at = at - removed
    there = _edge_row("assumption/pg-v2", author="ana", created_at=rested, declared_at=rested)
    gone = there | {"author": "bo", "created_at": gone_at, "tombstoned_at": gone_at}
    bo = _edge_row(
        "assumption/pg",
        author="bo",
        explanation="the replica order rests on it",
        confidence=0.5,
        created_at=at,
        declared_at=rested - timedelta(days=1),
    )
    stored = [there, gone, bo]
    if not named:
        stored.append(there | {"to_key": "assumption/pg-v3"})
    successor_key = "assumption/pg-v2" if named else "assumption/pg-v3"
    plan = await _plan(
        monkeypatch,
        stored,
        _edge_row("assumption/pg"),
        reaffirm=True,
        successor_key=successor_key,
    )
    live = [r for r in _kept(stored, plan.writes) if r["tombstoned_at"] is None]
    (edge,) = operator_edges.collapse([r for r in live if r["to_key"] == "assumption/pg-v2"])
    assert (edge["author"], edge["created_at"]) == ("bo", gone_at + timedelta(seconds=1))
    assert set(plan.outranked) == {"assumption/pg-v2"}
    cleared = [n for n in plan.notes_settled if n.upstream_key == "assumption/pg-v2"]
    assert [
        (n.relation, n.change, n.changed_at, [r.memory_id for r in n.rows]) for n in cleared
    ] == ([("depends_on", change.state or "revised", change.stamped_at, ["dep"])] if listed else [])
    assert {n.upstream_key for n in plan.notes_settled} == {
        "assumption/pg",
        *(["assumption/pg-v2"] if listed else []),
    }
    echo = MemoryLinkOutput(
        linked=True, from_key="decisions/db", to_key="assumption/pg", relation="depends_on"
    )
    answer = plan.answer(echo)
    assert (answer.repointed_to, answer.confidence) == (successor_key, 0.5)
    assert answer.notes_settled == plan.notes_settled
    assert store.ladder_reads == (1 if named else 2)


@pytest.mark.parametrize(
    ("path", "removed"),
    [
        (["assumption/pg", "assumption/pg-v2", "assumption/pg-v3"], True),
        (["assumption/pg", "assumption/pg-v2", "assumption/pg-v3", "assumption/pg-v4"], True),
        (["assumption/pg", "assumption/pg-v2", "assumption/pg"], False),
        (["assumption/pg", "assumption/pg-v2", "assumption/pg-v3", "assumption/pg"], False),
    ],
    ids=["one_hop_on", "two_hops_on", "one_hop_back", "two_hops_back"],
)
async def test_a_repoint_leaves_an_author_at_no_key_by_a_removal_newer_than_its_row_there(
    store: Store, monkeypatch: pytest.MonkeyPatch, path: list[str], removed: bool
) -> None:
    # Pins the residual the memory architecture names as an exception to deleting only what
    # a writer asked to delete. bo's last link of the edge is its row at the first key.
    # Each key between the first and the last is rested on through a row older than that
    # link, so the row each re-point moves there is dated before it. The last re-point
    # holds bo by a removal at its one target dated after the row it leaves: bo's own,
    # older than its last link, or the first re-point's tombstone of bo's row. bo's link
    # then stands at no key. Fails when that changes; the docs change with it.
    replace_row = _replacing(store, monkeypatch)
    ana = _edge_row(
        "assumption/pg",
        author="ana",
        created_at=DECLARED + timedelta(days=1),
        declared_at=DECLARED,
    )
    bo = ana | {"author": "bo", "explanation": "the replica order rests on it"}
    stored = [ana, bo | {"created_at": DECLARED}]
    for i, key in enumerate(path[1:-1]):
        at = DECLARED - timedelta(days=3 - i)
        stored.append(_edge_row(key, author="ana", created_at=at, declared_at=at))
    if removed:
        at = DECLARED - timedelta(days=1)
        stored.append(
            _edge_row(path[-1], author="bo", created_at=at, tombstoned_at=at, declared_at=at)
        )
    for at, to in zip(path, path[1:], strict=False):
        assert any(
            (r["to_key"], r["author"], r["tombstoned_at"]) == (at, "bo", None) for r in stored
        )
        replace_row(at, to)
        plan = await _plan(monkeypatch, stored, _edge_row(at), reaffirm=True, successor_key=to)
        assert plan.kept_old_edge is None
        stored = _kept(stored, plan.writes)
    live = [r for r in stored if r["tombstoned_at"] is None]
    assert [(r["to_key"], r["author"]) for r in live] == [(path[-1], "ana")]


async def test_a_repoint_moves_a_row_dated_after_its_authors_last_link_over_a_removal_since(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Pins the other half of that residual. bo's last link of the edge is its row at the
    # first key, and the successor is rested on through a row newer than that link, so the
    # row the re-point moves there is dated after it. bo removed the edge at the next key
    # after its last link, its position there, but before the moved row's date, so the
    # re-point to that key moves bo's row over the removal. Fails when that changes; the
    # docs change with it.
    replace_row = _replacing(store, monkeypatch)
    ana = _edge_row(
        "assumption/pg",
        author="ana",
        created_at=DECLARED + timedelta(days=1),
        declared_at=DECLARED,
    )
    bo = ana | {"author": "bo", "explanation": "the replica order rests on it"}
    bo |= {"created_at": DECLARED}
    rested = DECLARED + timedelta(days=2)
    there = _edge_row("assumption/pg-v2", author="ana", created_at=rested, declared_at=rested)
    gone_at = DECLARED + timedelta(hours=12)
    gone = _edge_row(
        "assumption/pg-v3",
        author="bo",
        created_at=gone_at,
        tombstoned_at=gone_at,
        declared_at=gone_at,
    )
    stored = [ana, bo, there, gone]
    replace_row("assumption/pg", "assumption/pg-v2")
    away = await _plan(
        monkeypatch,
        stored,
        _edge_row("assumption/pg"),
        reaffirm=True,
        successor_key="assumption/pg-v2",
    )
    (moved,) = (w for w in away.writes if w["tombstoned_at"] is None)
    assert (moved["author"], moved["created_at"]) == ("bo", rested - timedelta(seconds=1))
    assert bo["created_at"] < gone_at < moved["created_at"]
    stored = _kept(stored, away.writes)
    replace_row("assumption/pg-v2", "assumption/pg-v3")
    on = await _plan(
        monkeypatch,
        stored,
        _edge_row("assumption/pg-v2"),
        reaffirm=True,
        successor_key="assumption/pg-v3",
    )
    assert on.kept_old_edge is None
    live = [r for r in _kept(stored, on.writes) if r["tombstoned_at"] is None]
    assert sorted((r["to_key"], r["author"], r["explanation"]) for r in live) == [
        ("assumption/pg-v3", "ana", "the lock order rests on it"),
        ("assumption/pg-v3", "bo", "the replica order rests on it"),
    ]


async def test_a_repoint_back_to_the_old_key_moves_each_authors_row_back(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The upstream moves to another key and later back. The first re-point removes both
    # authors' rows at the old key, a tombstone each, dated one second after the row it
    # removes: the second re-point reads it as older than the row it moves back, not as the
    # author's own word there. Fails when the second author's row ends live nowhere.
    from server.memory.domain.upstream import Successor

    up = store.versions[2]
    store.versions.append(
        replace(up, version=up.version + 1, status="superseded", superseded_by="s2")
    )
    store.versions.append(ver("assumption/pg-v2", "s2", 6, "p1"))
    chains = {
        "s2": (Successor("assumption/pg-v2", "s2", "a", "-", "-", "h2"), "human:a"),
        "k2": (Successor("assumption/pg", "k2", "a", "-", "-", "h3"), "human:a"),
    }

    async def successor_chains(*_: Any, **__: Any) -> dict[str, Any]:
        return chains

    monkeypatch.setattr(upstream, "successor_chains", successor_chains)
    ana = _edge_row(
        "assumption/pg",
        author="ana",
        created_at=DECLARED + timedelta(days=1),
        declared_at=DECLARED,
    )
    bo = _edge_row(
        "assumption/pg",
        author="bo",
        explanation="the replica order rests on it",
        confidence=0.5,
        created_at=DECLARED,
        declared_at=DECLARED,
    )
    away = await _plan(
        monkeypatch,
        [ana, bo],
        _edge_row("assumption/pg"),
        reaffirm=True,
        successor_key="assumption/pg-v2",
    )
    stored = _kept([ana, bo], away.writes)
    # The row at the successor is replaced by a new one at the old key.
    s2 = store.versions[-1]
    store.versions.append(
        replace(s2, version=s2.version + 1, status="superseded", superseded_by="k2")
    )
    store.versions.append(ver("assumption/pg", "k2", 8, "k1"))
    back = await _plan(
        monkeypatch,
        stored,
        _edge_row("assumption/pg-v2"),
        reaffirm=True,
        successor_key="assumption/pg",
    )
    assert back.kept_old_edge is None
    live = [r for r in _kept(stored, back.writes) if r["tombstoned_at"] is None]
    assert sorted((r["to_key"], r["author"], r["explanation"], r["confidence"]) for r in live) == [
        ("assumption/pg", "ana", "the lock order rests on it", 1.0),
        ("assumption/pg", "bo", "the replica order rests on it", 0.5),
    ]
    (edge,) = operator_edges.collapse(live)
    assert edge["author"] == "ana"
    # Each removal at the old key is dated one second after the row it removes.
    assert {
        (r["to_key"], r["author"]): r["created_at"] for r in away.writes if r["tombstoned_at"]
    } == {
        ("assumption/pg", "ana"): ana["created_at"] + timedelta(seconds=1),
        ("assumption/pg", "bo"): bo["created_at"] + timedelta(seconds=1),
    }


async def test_a_repoint_writes_no_row_at_the_dependents_own_key(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A key never links to itself. The upstream's rows were replaced at the dependent's own
    # key too, which a self link stored before the refusal rests on: fails when the move
    # writes a row there.
    from server.memory.domain.upstream import Successor

    for mid, sha, to in (("up", "u2", "s2"), ("up2", "w1", "s3")):
        head = ver("assumption/pg", mid, 6, sha, agent="b" if mid == "up2" else "a")
        store.versions.append(replace(head, status="superseded", superseded_by=to))

    async def successor_chains(*_: Any, **__: Any) -> dict[str, Any]:
        return {
            "s2": (Successor("assumption/pg-v2", "s2", "a", "-", "-", "h2"), "human:a"),
            "s3": (Successor("decisions/db", "s3", "b", "-", "-", "h3"), "human:b"),
        }

    monkeypatch.setattr(upstream, "successor_chains", successor_chains)
    itself = _edge_row("decisions/db", author="cy", created_at=DECLARED, declared_at=DECLARED)
    ana = _edge_row("assumption/pg", author="ana", created_at=DECLARED, declared_at=DECLARED)
    bo = ana | {"author": "bo"}
    plan = await _plan(
        monkeypatch,
        [itself, ana, bo],
        _edge_row("assumption/pg"),
        reaffirm=True,
        successor_key="assumption/pg-v2",
    )
    assert plan.kept_old_edge is None
    assert sorted((w["to_key"], w["author"], w["tombstoned_at"] is None) for w in plan.writes) == [
        ("assumption/pg", "ana", False),
        ("assumption/pg", "bo", False),
        ("assumption/pg-v2", "ana", True),
        ("assumption/pg-v2", "bo", True),
    ]


async def test_two_replacements_take_every_authors_row_whatever_the_order_of_the_repoints(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The upstream's two rows were replaced at two keys. The first re-point keeps the old
    # edge; the second moves it, and each replacement then takes the other author's row,
    # dated below its newest live row, so which key was named last changes nothing.
    from server.memory.domain.upstream import Successor

    for mid, sha, to in (("up", "u2", "s2"), ("up2", "w1", "s3")):
        head = ver("assumption/pg", mid, 6, sha, agent="b" if mid == "up2" else "a")
        store.versions.append(replace(head, status="superseded", superseded_by=to))

    async def successor_chains(*_: Any, **__: Any) -> dict[str, Any]:
        return {
            "s2": (Successor("assumption/pg-v2", "s2", "a", "-", "-", "h2"), "human:a"),
            "s3": (Successor("assumption/pg-v3", "s3", "b", "-", "-", "h3"), "human:b"),
        }

    monkeypatch.setattr(upstream, "successor_chains", successor_chains)
    ana = _edge_row(
        "assumption/pg",
        author="ana",
        created_at=DECLARED + timedelta(days=1),
        declared_at=DECLARED,
    )
    bo = _edge_row(
        "assumption/pg",
        author="bo",
        explanation="the replica order rests on it",
        confidence=0.5,
        created_at=DECLARED,
        declared_at=DECLARED,
    )
    results = []
    for order in (
        ("assumption/pg-v2", "assumption/pg-v3"),
        ("assumption/pg-v3", "assumption/pg-v2"),
    ):
        stored = [ana, bo]
        plans = []
        for successor_key in order:
            plan = await _plan(
                monkeypatch,
                stored,
                _edge_row("assumption/pg"),
                reaffirm=True,
                successor_key=successor_key,
            )
            plans.append(plan)
            stored = _kept(stored, plan.writes)
        assert plans[0].kept_old_edge is not None and plans[1].kept_old_edge is None
        live = [r for r in stored if r["tombstoned_at"] is None]
        assert sorted((r["to_key"], r["author"]) for r in live) == [
            ("assumption/pg-v2", "ana"),
            ("assumption/pg-v2", "bo"),
            ("assumption/pg-v3", "ana"),
            ("assumption/pg-v3", "bo"),
        ]
        edges = operator_edges.collapse(live)
        assert {e["to_key"]: e["author"] for e in edges} == {
            "assumption/pg-v2": "ana",
            "assumption/pg-v3": "ana",
        }
        held = sorted((r["to_key"], r["author"], r["explanation"], r["confidence"]) for r in live)
        assert [h[2:] for h in held if h[1] == "bo"] == [("the replica order rests on it", 0.5)] * 2
        results.append(held)
    assert results[0] == results[1]


async def test_a_removal_another_author_still_holds_settles_nothing(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The upstream changed after the edge was declared, so the edge holds a note: the
    # caller's tombstone settles it only once no other author's row keeps the edge live.
    gone = _edge_row("assumption/pg", author="bo", tombstoned_at=T0.replace(tzinfo=None))
    ana = _edge_row("assumption/pg", author="ana", created_at=DECLARED, declared_at=DECLARED)
    bo = ana | {"author": "bo"}
    held = await _plan(monkeypatch, [ana, bo], dict(gone))
    assert held.notes_settled == []
    alone = await _plan(monkeypatch, [bo], dict(gone))
    assert [n.upstream_key for n in alone.notes_settled] == ["assumption/pg"]


async def test_a_record_check_reads_an_edge_of_two_authors_once(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.memory.app import upstream_settle

    seen: list[list[str]] = []

    async def watched_edge_rows(*_: Any, **__: Any) -> list[dict[str, Any]]:
        row = _edge_row("assumption/pg", created_at=DECLARED, declared_at=DECLARED)
        return [row, row | {"author": "bo"}]

    async def open_notes(
        _org: str, _ns: str, _key: str, live: list[dict[str, Any]], *_: Any, **__: Any
    ) -> dict[Any, Any]:
        seen.append([str(r["author"]) for r in live])
        return {}

    monkeypatch.setattr(operator_edges, "watched_edge_rows", watched_edge_rows)
    monkeypatch.setattr(upstream_settle, "_open_notes", open_notes)
    check = await upstream_settle.check_edges("o", DEP, [], "the lock order", op="decision.record")
    assert seen == [["bo"]] and list(check.live) == [("assumption/pg", "depends_on")]


async def test_other_writers_rows_at_the_key_are_counted(store: Store) -> None:
    store.versions.append(ver("decisions/db", "dep-b", -10, "d1", agent="b"))
    found = await upstream.notes_for_rows("o", [DEP], scope=WHOLE_NAMESPACE, with_others=True)
    assert found[DEP].others == {("assumption/pg", "depends_on"): 1}
    entries, _ = upstream.change_entries(found[DEP], NS)
    assert entries[0].also_settles_other_writers == 1


async def test_a_refuted_upstream_is_listed_with_its_cause(store: Store) -> None:
    """Fails when a read merges no state change into the edge's note, or serves it without
    its cause and its own reference time, or serves `cause` on a change that has none."""
    store.edges = [
        Edge("decisions/db", "assumption/pg", "depends_on", T0, author="eli", declared=T0)
    ]
    store.versions = [
        ver("decisions/db", "dep", -10, "d1"),
        ver("assumption/pg", "up", -20, "u1", memory_type="hypothesis"),
        ver("assumption/pg", "up", 5, "u2", memory_type="hypothesis"),
        ver(
            "assumption/pg",
            "up",
            9,
            "u2",
            memory_type="hypothesis",
            state="refuted",
            state_cause="exp:latency-run",
            actor="human:eli",
        ),
    ]
    found = await upstream.notes_for_rows("o", [DEP], scope=WHOLE_NAMESPACE)
    [note] = found[DEP].notes
    assert [c.kind for c in note.changes] == ["revised", "refuted"]
    entries, _ = upstream.change_entries(found[DEP], NS)
    refuted, revised = (e.model_dump(mode="json") for e in entries)
    assert refuted["change"] == "refuted" and refuted["changed_by"] == "human:eli"
    assert refuted["cause"] == {
        "kind": "experiment",
        "experiment_key": "exp:latency-run",
        "reason": None,
        "note": "",
    }
    # Eli declared the edge after Dana's decision, so the refutation is compared with the
    # epoch, and the revision with the edge's write.
    assert refuted["since"] == "1970-01-01T00:00:00Z" and revised["since"] != refuted["since"]
    assert "cause" not in revised
    # One call settles the edge: it rides the newest change only.
    assert refuted["keep_call"] is not None and revised["keep_call"] is None
    flag = upstream.upstream_flag(found[DEP])
    assert flag is not None and flag.change == "refuted"


# --- search ------------------------------------------------------------------------------


def _hit(key: str, score: float, **kw: Any) -> Any:
    from server.memory.api.models_search import _MemorySearchHit

    hit = _MemorySearchHit(
        memory_key=key,
        memory_type="semantic",
        content_excerpt="x",
        distance=0.0,
        similarity=1.0,
        namespace=NS,
        **kw,
    )
    hit._row_identity = ("a", "-", "-")
    hit.rank_score = score
    return hit


def _search() -> Any:
    from server.memory.api.models_search import MemorySearchInput

    return MemorySearchInput(org="o", namespace=NS, query="q")


async def test_a_flagged_hit_moves_down_and_a_held_one_stays(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.memory.app.search import output

    monkeypatch.setattr(output, "request_scope", lambda: WHOLE_NAMESPACE)
    hits = [_hit("decisions/db", 0.05)] + [_hit(f"other/{i}", 0.04 - 0.01 * i) for i in range(4)]
    await output.flag_upstream(_search(), hits, move=True)
    flagged = hits[0]
    assert flagged.upstream_changed is True and flagged._upstream_flag == "changed"
    wire = flagged.model_dump(mode="json")
    assert wire["upstream_change"]["key"] == "assumption/pg"
    assert "upstream_changed" not in hits[1].model_dump(mode="json")
    out = code_change.rank_down(hits, 3)
    assert [h.memory_key for h in out][3] == "decisions/db"
    assert out[3].score_components["upstream_changed_places"] == -3.0
    assert "code_changed_places" not in out[3].score_components
    # a parked page only flags
    parked = [_hit("decisions/db", 0.05)]
    await output.flag_upstream(_search(), parked, move=False)
    assert parked[0].upstream_changed is True and parked[0]._upstream_ranked_down is False
    # a row a person holds (pinned, locked or verified) keeps its place
    store.versions[0] = replace(store.versions[0], held=True)
    held = [_hit("decisions/db", 0.05)]
    await output.flag_upstream(_search(), held, move=True)
    assert held[0].upstream_changed is True and held[0]._upstream_ranked_down is False


async def test_a_labelled_hit_is_flagged_under_its_target(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a search hit whose row is stored in its target's derived shadow
    (`stored_namespace`) is flagged under the shadow: no edge is stored there, and its
    versions would be read under a label scope whose target is the shadow, which reads
    every row of it."""
    from server.memory.app.search import output

    named = _read_by_target(store, monkeypatch)
    monkeypatch.setattr(output, "request_scope", lambda: WHOLE_NAMESPACE)
    hit = _hit("decisions/db", 0.05)
    hit._row_namespace = naming.shadow_of(NS)
    await output.flag_upstream(_search(), [hit], move=False)
    assert hit.upstream_changed is True and hit._upstream_flag == "changed"
    assert set(named) == {NS}


async def test_a_read_for_another_time_carries_no_note(store: Store) -> None:
    from server.memory.api.models_search import MemorySearchInput
    from server.memory.app.search import output

    hits = [_hit("decisions/db", 0.05)]
    past = MemorySearchInput(org="o", namespace=NS, query="q", as_of="2026-03-01T00:00:00Z")
    await output.flag_upstream(past, hits, move=True)
    assert hits[0].upstream_changed is None and hits[0]._upstream_flag == "not_applicable"


def _window_ctx() -> Any:
    return SimpleNamespace(input=_search(), demoted_names=set(), named_replacements=set())


async def _read_until_cancelled(stopped: list[bool]) -> None:
    try:
        await asyncio.Event().wait()
    except asyncio.CancelledError:
        stopped.append(True)
        raise


async def test_the_upstream_read_runs_beside_the_guidance(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.memory.app.search import output

    guiding = asyncio.Event()
    moves: list[bool] = []

    async def flag(input: Any, hits: list[Any], *, move: bool) -> None:
        await guiding.wait()
        moves.append(move)

    async def guide(input: Any, hits: list[Any], *, upstream: Any, **_: Any) -> Any:
        guiding.set()
        await upstream
        return hits

    monkeypatch.setattr(output, "flag_upstream", flag)
    monkeypatch.setattr(output, "attach_search_guidance", guide)
    hits = [_hit("decisions/db", 0.05)]
    assert await asyncio.wait_for(output._current_hits(_window_ctx(), hits, None), 5) == hits
    assert moves == [True]


async def test_a_failed_guidance_stops_the_upstream_read(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.memory.app.search import output

    stopped: list[bool] = []

    async def flag(input: Any, hits: list[Any], *, move: bool) -> None:
        await _read_until_cancelled(stopped)

    async def guide(input: Any, hits: list[Any], *, upstream: Any, **_: Any) -> Any:
        await asyncio.sleep(0)  # let the upstream read start
        raise RuntimeError("guidance failed")

    monkeypatch.setattr(output, "flag_upstream", flag)
    monkeypatch.setattr(output, "attach_search_guidance", guide)
    with pytest.raises(RuntimeError, match="guidance failed"):
        await asyncio.wait_for(
            output._current_hits(_window_ctx(), [_hit("decisions/db", 0.05)], None), 5
        )
    assert stopped == [True]


async def test_a_cancelled_pass_stops_the_upstream_read(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.memory.app.search import output

    stopped: list[bool] = []

    async def flag(input: Any, hits: list[Any], *, move: bool) -> None:
        await _read_until_cancelled(stopped)

    async def guide(input: Any, hits: list[Any], *, upstream: Any, **_: Any) -> Any:
        await asyncio.Event().wait()

    monkeypatch.setattr(output, "flag_upstream", flag)
    monkeypatch.setattr(output, "attach_search_guidance", guide)
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(
            output._current_hits(_window_ctx(), [_hit("decisions/db", 0.05)], None), 0.05
        )
    assert stopped == [True]


async def test_an_error_in_flag_upstream_fails_the_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.memory.app.search import output

    async def flag(input: Any, hits: list[Any], *, move: bool) -> None:
        raise ValueError("flag_upstream failed")

    async def guide(input: Any, hits: list[Any], *, upstream: Any, **_: Any) -> Any:
        await upstream
        return hits

    monkeypatch.setattr(output, "flag_upstream", flag)
    monkeypatch.setattr(output, "attach_search_guidance", guide)
    with pytest.raises(ValueError, match="flag_upstream failed"):
        await output._current_hits(_window_ctx(), [_hit("decisions/db", 0.05)], None)


async def test_the_notes_of_the_upstream_read_reach_the_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The read runs in a copy of the request's context, so what it notes lands in the
    request's `degraded`. Fails when the read is started in a context of its own."""
    from server.memory.app.search import output
    from server.observability import degradations

    async def flag(input: Any, hits: list[Any], *, move: bool) -> None:
        degradations.partial("memory.search", "upstream_unavailable", "TimeoutError")

    async def guide(input: Any, hits: list[Any], *, upstream: Any, **_: Any) -> Any:
        await upstream
        return hits

    monkeypatch.setattr(output, "flag_upstream", flag)
    monkeypatch.setattr(output, "attach_search_guidance", guide)
    with degradations.scoped() as noted:
        await output._current_hits(_window_ctx(), [_hit("decisions/db", 0.05)], None)
    assert noted == ["memory.search: upstream_unavailable (TimeoutError)"]


async def test_a_successor_stored_in_a_shadow_the_request_reads_is_named(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A labelled write stored the row that superseded a departed upstream row in the
    namespace's derived shadow. Fails when the successor is read by id in the namespace
    alone: the note names no successor for a row the request reads. Under a set the
    request does not read, none is named."""
    from server.core import label_scope, naming
    from server.memory.store import reads

    def row(mid: str, namespace: str, **over: Any) -> MemoryRow:
        return MemoryRow(
            memory_id=mid, org="o", namespace=namespace, agent="a", user_id="-",
            session_id="-", memory_key=f"decisions/{mid}", memory_type="decision",
            value="pick a store => ClickHouse", confidence=1.0, version=1, pinned=False,
            created_at=T0, expires_at=None, actor="human:ana@acme.com", **over,
        )  # fmt: skip

    shadow = naming.shadow_of(NS)
    held = [
        row("11111111-1111-4111-8111-111111111111", NS, status="superseded",
            superseded_by="22222222-2222-4222-8222-222222222222"),
        row("22222222-2222-4222-8222-222222222222", shadow, label_set_id=7),
    ]  # fmt: skip
    departed, successor = (r.memory_id for r in held)

    async def stored(org: str, ids: Any, names: str, params: Any, **_: Any) -> list[MemoryRow]:
        return [r for r in held if r.memory_id in ids and r.namespace in params["lk_n"]]

    def reading(*sets: int) -> None:
        async def load(org: str, targets: Any) -> label_scope.LabelScope:
            return label_scope.LabelScope(targets=targets, shadows={shadow: sets})

        monkeypatch.setattr(label_scope, "_loader", load)

    monkeypatch.setattr(reads, "_clickhouse_rows_by_ids", stored)
    now = datetime.now(UTC)
    reading(7)
    found = await upstream.successor_chains("o", NS, [departed], scope=WHOLE_NAMESPACE, now=now)
    named, actor = found[departed]
    assert (named is not None and named.memory_id, actor) == (successor, "human:ana@acme.com")
    reading(8)
    found = await upstream.successor_chains("o", NS, [departed], scope=WHOLE_NAMESPACE, now=now)
    assert found[departed] == (None, "human:ana@acme.com")
