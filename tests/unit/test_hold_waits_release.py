"""The release leg's run of an erasure's waiting documents (`hold_waits.run_released`),
against fakes: a released document runs its erasure's runner and its row is made `done`
with one audit row (one insert per call), a document a hold still covers is not run, a
runner's ReleaseLeft or failure leaves rows waiting and names why, the index is rebuilt once per call,
also for vectors only the index's staging table holds, which the count after it reads, a
stop leaves later pages waiting, and done rows past 90 days are deleted with every version
at or below the `done` one."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from datetime import datetime
from typing import Any

import pytest

from server.core import governance_journal
from server.erasure.app import hold_waits
from server.erasure.domain.held_scope import FilterOverflow
from server.erasure.store import hold_waits as store
from server.erasure.store import steps_index_vectors
from server.knowledge.app.removal_audit import address_hmac, address_sha256
from server.knowledge.domain.legal_holds import HeldSet
from server.workers import pass_context

ORG, NS = "acme", "legal"


@pytest.fixture(autouse=True)
def _every_replica_done(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every replica has finished a runner's deletes before its residue read
    (`saga_steps.every_replica_done`, whose wait `test_erasure_mutation_wait.py` checks)."""
    from server.erasure.app import saga_steps

    async def done() -> None:
        return None

    monkeypatch.setattr(saga_steps, "every_replica_done", done)


E1, E2 = "00000000-0000-0000-0000-0000000000e1", "00000000-0000-0000-0000-0000000000e2"


def _row(uri: str, erasure_id: str = E1, *, scope_type: str = "test", name: str = "") -> dict:
    return {
        "org": ORG,
        "namespace": NS,
        "erasure_id": erasure_id,
        "source_uri": uri,
        "source_name": name,
        "agent": "-",
        "user_id": "-",
        "session_id": "-",
        "scope_type": scope_type,
        "reference": "",
        "hold_ids": [1],
        "turns": 0,
        "suppression_entry": "",
        "state": "waiting",
        "created_at": datetime(2026, 1, 2),
        "finished_at": None,
        "version": 100,
    }


class World:
    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []
        self.held = HeldSet(sources={}, docs={})
        self.written: list[dict[str, Any]] = []
        self.audits: list[dict[str, Any]] = []
        self.audit_inserts = 0
        self.runs: list[tuple[str, list[str]]] = []
        self.finished: list[list[str]] = []
        self.rebuilds: list[str] = []
        self.vectors_left: dict[str, int] = {}
        self.expired: dict[tuple[str, str], int] = {}
        self.deleted: list[dict[tuple[str, str], int]] = []
        self.behaviour: Any = None  # what the runner does: None, an exception, or a callable


@pytest.fixture
def w(monkeypatch: pytest.MonkeyPatch) -> World:
    world = World()

    async def held_set(_org: str, _ns: str) -> HeldSet:
        return world.held

    async def free_rows(_org: str, _ns: str, _limit: int) -> list[dict[str, Any]]:
        return [dict(r) for r in world.rows]

    async def write(rows: Sequence[dict[str, Any]], **_k: Any) -> None:
        world.written.extend(rows)

    async def emit_many(event: str, *, subjects: Sequence[Any], **kw: Any) -> None:
        world.audit_inserts += 1
        world.audits.extend({"event": event, "subject": s, **kw} for s in subjects)

    async def expired(_org: str, _ns: str, **_k: Any) -> dict[tuple[str, str], int]:
        return dict(world.expired)

    async def delete_done(_org: str, _ns: str, done: Any, **_k: Any) -> int:
        world.deleted.append(dict(done))
        return len(done)

    async def run(
        org: str, namespace: str, docs: Sequence[str], *, erasure_id: str, rows: Any
    ) -> None:
        world.runs.append((erasure_id, list(docs)))
        b = world.behaviour
        if isinstance(b, BaseException):
            raise b
        if callable(b):
            b(docs)

    async def finished(_org: str, ids: Sequence[str]) -> None:
        world.finished.append(list(ids))

    async def rebuild(_org: str, names: Sequence[str], **_k: Any) -> int:
        world.rebuilds.extend(names)
        return 1

    async def vectors_left(_org: str, _ns: str, uris: Sequence[str], **_k: Any) -> dict:
        return {u: world.vectors_left.get(u, 0) for u in uris}

    from server.erasure.app import saga_steps

    monkeypatch.setattr(hold_waits.legal_holds, "held_set", held_set)
    monkeypatch.setattr(store, "free_waiting_rows", free_rows)
    monkeypatch.setattr(store, "write", write)
    monkeypatch.setattr(store, "expired_done_keys", expired)
    monkeypatch.setattr(store, "delete_done", delete_done)
    monkeypatch.setattr(store, "released_vectors_left", vectors_left)
    monkeypatch.setattr(hold_waits.audit, "emit_many", emit_many)
    monkeypatch.setattr(saga_steps, "rebuild_document_index", rebuild)
    monkeypatch.setitem(
        hold_waits.RELEASE_RUNNERS, "test", hold_waits.ReleaseRunner(run=run, finished=finished)
    )
    return world


def _released(**kw: Any) -> hold_waits.Released:
    """(rows made done, whether free rows were left for a later call, why the call left
    rows it ran, by erasure)."""
    return asyncio.run(hold_waits.run_released(ORG, NS, **kw))


def _run(**kw: Any) -> tuple[int, bool]:
    """(rows made done, whether free rows were left for a later call)."""
    return _released(**kw)[:2]


def test_a_released_document_runs_and_is_made_done(w: World) -> None:
    w.rows = [_row("doc://a"), _row("doc://b"), _row("doc://c", E2)]
    assert _run() == (3, False)
    assert w.runs == [(E1, ["doc://a", "doc://b"]), (E2, ["doc://c"])]
    assert all(r["state"] == "done" and r["finished_at"] is not None for r in w.written)
    assert {r["version"] for r in w.written} == {101}  # a wait recorded since outranks it
    assert [a["event"] for a in w.audits] == ["erasure.hold_wait.finished"] * 3
    assert w.audit_inserts == 1  # one insert for the call, not one per row
    subject = w.audits[0]["subject"]
    assert set(subject) == {"erasure_id", "address_hmac", "scope_type"}
    # The document by the keyed hash of its address alone: no address, no unkeyed hash.
    assert {a["subject"]["address_hmac"] for a in w.audits} == {
        address_hmac(ORG, NS, u) for u in ("doc://a", "doc://b", "doc://c")
    }
    assert "doc://a" not in str(subject) and address_sha256("doc://a") not in str(w.audits)
    assert w.finished == [[E1, E2]]


def test_a_document_a_hold_still_covers_is_not_run(w: World) -> None:
    w.rows = [_row("doc://a", name="planning"), _row("doc://b")]
    w.held = HeldSet(sources={"planning": (2,)}, docs={"doc://b": (3,)})
    assert _run() == (0, False)
    assert w.runs == [] and w.written == [] and w.finished == []


def test_a_document_the_runner_left_stays_waiting(w: World) -> None:
    w.rows = [_row("doc://a"), _row("doc://b")]
    w.behaviour = hold_waits.ReleaseLeft(["doc://b"])
    assert _released() == (1, True, {E1: "ReleaseLeft"})
    assert [r["source_uri"] for r in w.written] == ["doc://a"]


def test_a_failing_runner_leaves_every_row_of_the_call_waiting(w: World) -> None:
    w.rows = [_row("doc://a"), _row("doc://b")]
    w.behaviour = RuntimeError("boom")
    assert _released() == (0, True, {E1: "RuntimeError"})
    assert w.written == [] and w.audits == [] and w.finished == []


def test_a_scope_type_without_a_runner_waits(w: World) -> None:
    w.rows = [_row("doc://a", scope_type="session")]
    assert _released() == (0, False, {E1: "no release runner of its scope"})
    assert w.runs == [] and w.written == []


def test_the_index_is_rebuilt_once_and_a_document_with_vectors_left_waits(w: World) -> None:
    w.rows = [_row("doc://a"), _row("doc://b", E2)]
    w.behaviour = lambda _docs: hold_waits.note_index_due(NS)
    w.vectors_left = {"doc://b": 2}
    assert _run() == (1, True)
    assert w.rebuilds == [NS]
    assert [r["source_uri"] for r in w.written] == ["doc://a"]


def test_a_failed_rebuild_leaves_every_document_waiting(
    w: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.erasure.app import saga_steps

    async def fails(*_a: Any, **_k: Any) -> int:
        raise RuntimeError("rebuild")

    monkeypatch.setattr(saga_steps, "rebuild_document_index", fails)
    w.rows = [_row("doc://a")]
    w.behaviour = lambda _docs: hold_waits.note_index_due(NS)
    assert _released() == (0, True, {E1: "vectors left after the index rebuild"})
    assert w.written == []


def test_no_rebuild_when_no_released_document_had_vectors(w: World) -> None:
    w.rows = [_row("doc://a")]
    assert _run() == (1, False) and w.rebuilds == []


def test_the_runs_and_the_rebuild_delete_inside_the_erasures_journal_path(
    w: World, census_guard: Callable[[Any], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The leg finishes erasures whose records cover what it deletes: the strict guard lets
    a runner's delete from a content table and the rebuild's partition drop through."""
    from server.erasure.app import saga_steps

    def purge(_docs: Sequence[str]) -> None:
        governance_journal.observe_statement("DELETE FROM loom.chunks WHERE org = {org:String}")
        hold_waits.note_index_due(NS)

    rebuild = saga_steps.rebuild_document_index  # the fixture's

    async def drop(org: str, names: Sequence[str], **kw: Any) -> int:
        governance_journal.observe_statement(steps_index_vectors.DROP_PARTITION)
        return await rebuild(org, names, **kw)

    monkeypatch.setattr(saga_steps, "rebuild_document_index", drop)
    w.rows, w.behaviour = [_row("doc://a")], purge
    assert _run() == (1, False) and w.rebuilds == [NS]


def test_a_stop_before_a_page_leaves_it_and_what_finished_waiting(
    w: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stop means no further write: another replica may hold the lease by now. The page
    that finished stays waiting, and the next pass runs it again."""
    monkeypatch.setattr(hold_waits, "RELEASE_PAGE", 1)
    w.rows = [_row("doc://a"), _row("doc://b")]
    calls = {"n": 0}

    def check_stop() -> None:
        calls["n"] += 1
        if calls["n"] > 1:
            raise pass_context.PassStopped

    monkeypatch.setattr(pass_context, "check_stop", check_stop)
    with pytest.raises(pass_context.PassStopped):
        _run()
    assert w.runs == [(E1, ["doc://a"])]
    assert w.written == [] and w.audits == [] and w.finished == []


def test_a_stop_marks_nothing_done_and_rebuilds_or_deletes_nothing(
    w: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pages finished before the stop, one whose runner asked for an index rebuild: both
    wait for the next pass, which runs them again and rebuilds. Nothing is written,
    rebuilt or deleted after the stop."""
    monkeypatch.setattr(hold_waits, "RELEASE_PAGE", 1)
    w.rows = [_row("doc://a"), _row("doc://b"), _row("doc://c")]
    w.expired = {(E1, "doc://old"): 7}
    w.behaviour = lambda docs: hold_waits.note_index_due(NS) if docs == ["doc://a"] else None
    calls = {"n": 0}

    def check_stop() -> None:
        calls["n"] += 1
        if calls["n"] > 2:
            raise pass_context.PassStopped

    monkeypatch.setattr(pass_context, "check_stop", check_stop)
    with pytest.raises(pass_context.PassStopped):
        _run()
    assert [d for _, d in w.runs] == [["doc://a"], ["doc://b"]]
    assert w.written == [] and w.audits == []
    assert w.rebuilds == [] and w.deleted == []


def test_a_page_past_one_filter_runs_as_halves_until_every_document_finishes(
    w: World,
) -> None:
    w.rows = [_row(f"doc://{i}") for i in range(5)]

    def overflows(docs: Sequence[str]) -> None:
        if len(docs) > 2:
            raise FilterOverflow(f"{len(docs)} documents")

    w.behaviour = overflows
    assert _run() == (5, False)
    assert [len(d) for _, d in w.runs] == [5, 2, 3, 1, 2]
    assert sorted(r["source_uri"] for r in w.written) == [f"doc://{i}" for i in range(5)]


def test_a_document_that_overflows_alone_waits_and_the_others_finish(w: World) -> None:
    w.rows = [_row("doc://a"), _row("doc://huge"), _row("doc://c")]

    def overflows(docs: Sequence[str]) -> None:
        if "doc://huge" in docs:
            raise FilterOverflow("one document")

    w.behaviour = overflows
    # No later call fits it either: it waits without holding the leg's round open.
    assert _released() == (2, False, {E1: "FilterOverflow"})
    assert sorted(r["source_uri"] for r in w.written) == ["doc://a", "doc://c"]


def test_a_stop_while_halving_runs_no_further_half(
    w: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each half of an overflowing page is checked against the stop as a page is: a stop
    after the first half runs no other half and writes nothing."""
    w.rows = [_row(f"doc://{i}") for i in range(4)]
    w.behaviour = lambda docs: _overflow_past(docs, 2)
    calls = {"n": 0}

    def check_stop() -> None:
        calls["n"] += 1
        if calls["n"] > 2:  # the page, then its first half
            raise pass_context.PassStopped

    monkeypatch.setattr(pass_context, "check_stop", check_stop)
    with pytest.raises(pass_context.PassStopped):
        _run()
    assert [len(d) for _, d in w.runs] == [4, 2]
    assert w.written == []


def test_stop_at_passing_while_halving_leaves_the_other_half_for_a_later_call(
    w: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    w.rows = [_row(f"doc://{i}") for i in range(4)]
    clock = {"t": 0.0}

    def runs(docs: Sequence[str]) -> None:
        _overflow_past(docs, 2)
        clock["t"] = 10.0  # the first half finishes past the deadline

    w.behaviour = runs
    monkeypatch.setattr(hold_waits.time, "monotonic", lambda: clock["t"])
    assert _run(stop_at=5.0) == (2, True)
    assert [len(d) for _, d in w.runs] == [4, 2]


def _overflow_past(docs: Sequence[str], most: int) -> None:
    if len(docs) > most:
        raise FilterOverflow(f"{len(docs)} documents")


def test_a_users_rebuild_counts_only_the_users_vectors(
    w: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another writer's vectors at a released address are refilled by the rebuild and are
    no residue of the user's runner: only the user's own are counted after it."""
    asked: list[tuple[list[str], str]] = []

    async def vectors_left(_org: str, _ns: str, uris: Sequence[str], **k: Any) -> dict:
        asked.append((list(uris), k.get("user_id", "")))
        return {u: 0 if k.get("user_id") else 3 for u in uris}

    monkeypatch.setattr(store, "released_vectors_left", vectors_left)
    run = hold_waits.RELEASE_RUNNERS["test"].run
    monkeypatch.setitem(hold_waits.RELEASE_RUNNERS, "user_id", hold_waits.ReleaseRunner(run=run))
    w.rows = [{**_row("doc://a", scope_type="user_id"), "user_id": "ana"}, _row("doc://b")]
    w.behaviour = lambda _docs: hold_waits.note_index_due(NS)
    assert _run() == (1, True)
    assert w.rebuilds == [NS]
    assert sorted(asked) == [(["doc://a"], "ana"), (["doc://b"], "")]
    assert [r["source_uri"] for r in w.written] == ["doc://a"]


def test_a_users_runner_asks_for_a_rebuild_by_the_users_vectors_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.erasure.app import saga_steps
    from server.erasure.domain.held_scope import DocFilter
    from server.erasure.store import census, steps_held

    f = DocFilter(mode="include", doc_keys=((1,),), docs=((NS, "doc://a"),))
    asked: list[str] = []

    async def release_keys(*_a: Any, **_k: Any) -> steps_held.ReleaseKeys:
        return steps_held.ReleaseKeys(filter=f)

    async def have_vectors(_org: str, _ns: str, _uris: Any, **k: Any) -> bool:
        asked.append(k.get("user_id", ""))
        return False

    async def spellings(_org: str, user_id: str) -> list[str]:
        return [user_id]

    async def residue(*_a: Any, **_k: Any) -> dict[str, int]:
        return {"doc://a": 0}

    monkeypatch.setattr(steps_held, "release_keys", release_keys)
    monkeypatch.setattr(steps_held, "released_have_vectors", have_vectors)
    monkeypatch.setattr(saga_steps, "authority_steps", lambda _steps: [])
    monkeypatch.setattr(saga_steps, "folded_spellings", spellings)
    monkeypatch.setattr(census, "document_residue", residue)
    asyncio.run(
        hold_waits._run_user_docs(ORG, NS, ["doc://a"], erasure_id=E1, rows=[{"user_id": "ana"}])
    )
    assert asked == ["ana", "ana"]  # before the steps, and after them


class _StagedOnly:
    """Answers a read of the index's staging table with `rows` and any other with none,
    keeping the tables read in order."""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.tables: list[str] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list[Any]:
        staged = " FROM loom.chunk_vectors_staging " in sql
        self.tables.append("staging" if staged else "index")
        return self.rows if staged else []


def test_a_released_documents_vectors_only_the_staging_table_holds_ask_for_the_rebuild(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A build that refilled the staging table after an erasure's drop holds a released
    document's vectors there while the index table holds none: the runner asks for the
    rebuild, which drops both tables. Fails when the runner reads the index table alone:
    no rebuild is asked for, and the build's swap moves the vectors into the index."""
    from server.erasure.app import saga_steps
    from server.erasure.domain.held_scope import DocFilter
    from server.erasure.store import census, steps_held

    f = DocFilter(mode="include", doc_keys=((1,),), docs=((NS, "doc://a"),))
    ch = _StagedOnly([{"1": 1}])

    async def release_keys(*_a: Any, **_k: Any) -> steps_held.ReleaseKeys:
        return steps_held.ReleaseKeys(filter=f)

    async def residue(*_a: Any, **_k: Any) -> dict[str, int]:
        return {"doc://a": 0}

    monkeypatch.setattr(steps_held, "release_keys", release_keys)
    monkeypatch.setattr(steps_held, "_default_client", lambda: ch)
    monkeypatch.setattr(saga_steps, "authority_steps", lambda _steps: [])
    monkeypatch.setattr(census, "document_residue", residue)
    with hold_waits.index_due() as due:
        asyncio.run(hold_waits._run_namespace_docs(ORG, NS, ["doc://a"], erasure_id=E1, rows=[]))
    assert due == {NS}
    assert ch.tables == ["staging"]


def test_the_count_after_a_rebuild_counts_a_vector_left_in_the_staging_table() -> None:
    """A released document's vector the rebuild left in the staging table keeps its row
    waiting, as one left in the index table does: the count reads both, the staging table
    first. Fails when it reads the index table alone."""
    ch = _StagedOnly([{"source_uri": "doc://a", "n": 2}])
    left = asyncio.run(store.released_vectors_left(ORG, NS, ["doc://a", "doc://b"], ch=ch))  # type: ignore[arg-type]
    assert left == {"doc://a": 2}
    assert ch.tables == ["staging", "index"]


class _Race:
    """A release beside a build of NS that is filling its staging table: the chunks and the
    two vector tables, by address and writer, and one fill statement that read the chunks
    of `reading` before the release ran and writes their rows into the staging table when
    it commits, whatever was deleted since. The build's swap moves the staging rows into
    the index table unless the build began again; the erasure's rebuild drops both tables
    and begins it again. Answers the release's reads of the two tables, and fails them
    while `down`, which the runner's steps set to `down_after`."""

    def __init__(self, uri: str, writer: str) -> None:
        self.chunks = {uri: writer}
        self.reading = {uri: writer}
        self.staging: dict[str, str] = {}
        self.index: dict[str, str] = {}
        self.began_again = False
        self.down = self.down_after = False
        self.rebuilds: list[str] = []
        self.written: list[dict[str, Any]] = []

    def commit(self) -> None:
        self.staging.update(self.reading)
        self.reading = {}

    def swap(self) -> None:
        if not self.began_again:
            self.index.update(self.staging)
            self.staging = {}

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list[Any]:
        if self.down:
            raise ConnectionError("ClickHouse unreachable")
        p = params or {}
        table = self.staging if " FROM loom.chunk_vectors_staging " in sql else self.index
        uid = p["uid"] if " AND user_id = {uid:String}" in sql else None
        hits = [u for u in p["uris"] if u in table and uid in (None, table[u])]
        if sql.startswith("SELECT 1 "):
            return [{"1": 1}] if hits else []
        return [{"source_uri": u, "n": 1} for u in hits]


def _race(monkeypatch: pytest.MonkeyPatch, scope_type: str, user_id: str) -> _Race:
    """A `_Race` over one waiting row of `doc://a`, run by the real runner of `scope_type`:
    its steps delete the chunks (`chunks.supersede`), then wait out the fill statements of
    the index build (`chunk_ivf.recentre`), in which the fill commits."""
    from server.erasure.app import saga_steps
    from server.erasure.domain.held_scope import DocFilter
    from server.erasure.store import census, steps_held

    uri = "doc://a"
    race = _Race(uri, "ana")
    row = {**_row(uri, scope_type=scope_type), "user_id": user_id}
    f = DocFilter(mode="include", doc_keys=((1,),), docs=((NS, uri),))

    async def held_set(_org: str, _ns: str) -> HeldSet:
        return HeldSet(sources={}, docs={})

    async def free_rows(_org: str, _ns: str, _limit: int) -> list[dict[str, Any]]:
        return [dict(row)]

    async def write(rows: Sequence[dict[str, Any]], **_k: Any) -> None:
        race.written.extend(rows)

    async def nothing(*_a: Any, **_k: Any) -> Any:
        return {}

    async def release_keys(*_a: Any, **_k: Any) -> steps_held.ReleaseKeys:
        return steps_held.ReleaseKeys(filter=f)

    async def delete_chunks(_org: str, _scope: Any) -> int:
        return 1 if race.chunks.pop(uri, None) else 0

    async def recentre(_org: str, _scope: Any) -> int:
        race.commit()  # the fill statement ends within the wait the step takes first
        race.down = race.down_after
        return 0

    async def residue(*_a: Any, **_k: Any) -> dict[str, int]:
        return {uri: int(uri in race.chunks)}

    async def spellings(_org: str, user: str) -> list[str]:
        return [user]

    async def rebuild(_org: str, names: Sequence[str], **_k: Any) -> int:
        race.rebuilds.extend(names)
        race.staging.clear()
        race.index.clear()
        race.began_again = True
        return 1

    steps = [("chunks.supersede", delete_chunks), ("chunk_ivf.recentre", recentre)]
    monkeypatch.setattr(hold_waits.legal_holds, "held_set", held_set)
    monkeypatch.setattr(store, "free_waiting_rows", free_rows)
    monkeypatch.setattr(store, "write", write)
    monkeypatch.setattr(store, "expired_done_keys", nothing)
    monkeypatch.setattr(store, "delete_done", nothing)
    monkeypatch.setattr(store, "_default_client", lambda: race)
    monkeypatch.setattr(hold_waits.audit, "emit_many", nothing)
    monkeypatch.setattr(steps_held, "release_keys", release_keys)
    monkeypatch.setattr(steps_held, "_default_client", lambda: race)
    monkeypatch.setattr(saga_steps, "authority_steps", lambda _s: steps)
    monkeypatch.setattr(saga_steps, "forget_copy_by_ns", nothing)
    monkeypatch.setattr(saga_steps, "folded_spellings", spellings)
    monkeypatch.setattr(saga_steps, "rebuild_document_index", rebuild)
    monkeypatch.setattr(census, "document_residue", residue)
    return race


@pytest.mark.parametrize(("scope_type", "user_id"), [("namespace", "-"), ("user_id", "ana")])
def test_a_fill_that_read_a_released_documents_chunks_leaves_no_vector_for_the_swap(
    monkeypatch: pytest.MonkeyPatch, scope_type: str, user_id: str
) -> None:
    """A build's fill statement reads a released document's chunks; the runner finds no
    vector of the document in either table; its steps delete the chunks; the statement
    commits the document's rows into the staging table while `chunk_ivf.recentre` waits it
    out, and the build's swap would move them into the index table. The runner reads both
    tables again after its steps, finds the staging rows and asks for the rebuild, which
    drops them and begins the build again, so the swap moves nothing. Fails when the read
    before the steps decides alone: no rebuild is asked for, the row is done, and the swap
    leaves the erased document's vectors in the index table."""
    race = _race(monkeypatch, scope_type, user_id)
    assert asyncio.run(hold_waits.run_released(ORG, NS))[:2] == (1, False)
    race.swap()
    assert [r["state"] for r in race.written] == ["done"]
    assert "doc://a" not in race.index and "doc://a" not in race.staging
    assert race.rebuilds == [NS]


def test_a_failed_read_after_the_steps_leaves_the_row_waiting_for_a_run_that_finds_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The read after the steps fails: the row stays waiting and nothing is rebuilt. The
    next run of the row, whose steps delete nothing new, finds the staging rows by its
    first read and rebuilds."""
    race = _race(monkeypatch, "namespace", "-")
    race.down_after = True
    assert asyncio.run(hold_waits.run_released(ORG, NS))[:2] == (0, True)
    assert race.written == [] and race.rebuilds == []
    assert "doc://a" in race.staging
    race.down = race.down_after = False
    assert asyncio.run(hold_waits.run_released(ORG, NS))[:2] == (1, False)
    assert race.rebuilds == [NS] and "doc://a" not in race.staging


@pytest.mark.parametrize("pg_authority", [False, True])
@pytest.mark.parametrize("user_id", ["", "ana"])
def test_a_runners_steps_wait_out_the_index_fills_after_deleting_the_chunks(
    monkeypatch: pytest.MonkeyPatch, user_id: str, pg_authority: bool
) -> None:
    """What the runner's read after its steps relies on: of the steps a runner runs
    (`_document_steps`), `chunk_ivf.recentre` runs after `chunks.supersede` under either
    authority, and, before it deletes anything, waits out the fill statements of the
    document index's builds, of the namespace for a namespace's runner and of the org for
    a user's (the copy back-fill's wait passes here). Fails when the order changes or the
    step stops waiting: a fill that read the chunks could commit after the second read."""
    from server.core import pg
    from server.erasure.app import saga_steps
    from server.erasure.domain.held_scope import DocFilter
    from server.knowledge.domain.vector_index import DOCUMENT_INDEX

    class Waited(Exception):
        pass

    ran: list[Any] = []
    name = "USER_STEPS" if user_id else "NAMESPACE_STEPS"
    registered = getattr(saga_steps, name)
    real = dict(registered)["chunk_ivf.recentre"]

    def record(step: str) -> Any:
        async def run(_org: str, _scope: Any) -> int:
            ran.append(step)
            return 0

        return run

    async def wait_out_fill(spec: Any, org: str, names: Any, _sleep: Any) -> None:
        ran.append(("wait", spec, org, None if names is None else list(names)))
        raise Waited

    async def no_copy_wait(*_a: Any, **_k: Any) -> None:
        return None

    steps = tuple((n, real if n == "chunk_ivf.recentre" else record(n)) for n, _ in registered)
    monkeypatch.setattr(saga_steps, name, steps)
    monkeypatch.setattr(saga_steps, "wait_out_fill", wait_out_fill)
    monkeypatch.setattr(saga_steps, "wait_out_copy_fill", no_copy_wait)
    monkeypatch.setattr(pg, "enabled", lambda: pg_authority)
    f = DocFilter(mode="include", doc_keys=((1,),), docs=((NS, "doc://a"),))
    with pytest.raises(Waited):
        asyncio.run(hold_waits._document_steps(ORG, NS, f, erasure_id=E1, user_id=user_id))
    assert "chunks.supersede" in ran
    assert ran[-1] == ("wait", DOCUMENT_INDEX, ORG, None if user_id else [NS])


@pytest.mark.parametrize(("docs", "due"), [(((NS, "doc://a"),), {NS}), ((), set())])
def test_steps_that_fail_after_a_read_with_no_vector_ask_for_the_rebuild(
    monkeypatch: pytest.MonkeyPatch, docs: tuple[tuple[str, str], ...], due: set[str]
) -> None:
    """A failed step may have deleted chunks a fill statement still writes the vectors of,
    and a label-reached erasure's rerun no longer finds the documents: the block asks for
    the rebuild with no second read. Not when every document of the page was held again,
    so the steps erased none."""
    from server.erasure.app import saga_steps
    from server.erasure.domain.held_scope import DocFilter
    from server.erasure.store import steps_held

    f = DocFilter(mode="include", doc_keys=((1,),), docs=docs)
    reads: list[list[str]] = []

    async def release_keys(*_a: Any, **_k: Any) -> steps_held.ReleaseKeys:
        return steps_held.ReleaseKeys(filter=f)

    async def no_vectors(_org: str, _ns: str, uris: Sequence[str], **_k: Any) -> bool:
        reads.append(list(uris))
        return False

    async def fails(_org: str, _scope: Any) -> int:
        raise RuntimeError("a step failed")

    monkeypatch.setattr(steps_held, "release_keys", release_keys)
    monkeypatch.setattr(steps_held, "released_have_vectors", no_vectors)
    monkeypatch.setattr(saga_steps, "authority_steps", lambda _s: [("chunks.supersede", fails)])
    run = hold_waits._run_docs(ORG, NS, ["doc://a"], erasure_id=E1, user_id="")
    with hold_waits.index_due() as noted, pytest.raises(RuntimeError, match="a step failed"):
        asyncio.run(run)
    assert noted == due
    assert reads == [["doc://a"]]


def test_a_second_read_that_fails_after_the_steps_asks_for_the_rebuild(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A label-reached erasure's page (`run_page` inside its `index_due` block) whose steps
    deleted the documents and whose read after them failed: the error passes through and
    the block asks for the rebuild, since the step's rerun no longer finds the documents.
    Fails when only a failed step asks for it: the block asks for none, and a fill that
    read the chunks leaves their vectors for the build's swap."""
    from server.erasure.app import saga_steps
    from server.erasure.domain.held_scope import DocFilter
    from server.erasure.store import steps_held
    from server.knowledge.domain.legal_holds import HoldsUnreadable

    f = DocFilter(mode="include", doc_keys=((1,),), docs=((NS, "doc://a"),))
    reads: list[list[str]] = []

    async def release_keys(*_a: Any, **_k: Any) -> steps_held.ReleaseKeys:
        return steps_held.ReleaseKeys(filter=f)

    async def unreadable_after(_org: str, _ns: str, uris: Sequence[str], **_k: Any) -> bool:
        reads.append(list(uris))
        if len(reads) > 1:
            raise HoldsUnreadable("ConnectionError")
        return False

    async def deleted(_org: str, _scope: Any) -> int:
        return 1

    async def no_copy(*_a: Any, **_k: Any) -> int:
        return 0

    monkeypatch.setattr(steps_held, "release_keys", release_keys)
    monkeypatch.setattr(steps_held, "released_have_vectors", unreadable_after)
    monkeypatch.setattr(saga_steps, "authority_steps", lambda _s: [("chunks.supersede", deleted)])
    monkeypatch.setattr(saga_steps, "forget_copy_by_ns", no_copy)
    run = hold_waits.run_page(ORG, NS, ["doc://a"], erasure_id=E1)
    with hold_waits.index_due() as noted, pytest.raises(HoldsUnreadable):
        asyncio.run(run)
    assert noted == {NS}
    assert reads == [["doc://a"], ["doc://a"]]


def test_a_users_runner_rewrites_the_users_name_after_the_documents_step(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a user's release leg leaves out `document_people.scrub`, runs it before
    `documents.tombstone`, or runs it outside the released documents' include filter: a
    released document of another writer would keep the user's name."""
    from server.erasure.app import saga_steps
    from server.erasure.domain.held_scope import DocFilter
    from server.erasure.store import census, mutations, steps_held

    f = DocFilter(mode="include", doc_keys=((1,),), docs=((NS, "doc://a"),))
    ran: list[str] = []

    async def release_keys(*_a: Any, **_k: Any) -> steps_held.ReleaseKeys:
        return steps_held.ReleaseKeys(filter=f)

    async def no_vectors(*_a: Any, **_k: Any) -> bool:
        return False

    async def spellings(_org: str, user_id: str) -> list[str]:
        return [user_id]

    async def residue(*_a: Any, **_k: Any) -> dict[str, int]:
        return {"doc://a": 0}

    def step(name: str) -> Any:
        async def run(_org: str, user_id: str) -> int:
            saga, at = mutations.current_saga()
            assert mutations.current_doc_filter() == f and (saga, user_id) == (E1, "ana")
            ran.append(at)
            return 0

        return run

    names = [name for name, _ in saga_steps.authority_steps(saga_steps.USER_STEPS)]
    monkeypatch.setattr(saga_steps, "USER_STEPS", tuple((n, step(n)) for n in names))
    monkeypatch.setattr(steps_held, "release_keys", release_keys)
    monkeypatch.setattr(steps_held, "released_have_vectors", no_vectors)
    monkeypatch.setattr(saga_steps, "folded_spellings", spellings)
    monkeypatch.setattr(census, "document_residue", residue)
    asyncio.run(
        hold_waits._run_user_docs(ORG, NS, ["doc://a"], erasure_id=E1, rows=[{"user_id": "ana"}])
    )
    assert ran[-1] == "release:document_people.scrub"
    released = saga_steps.DOCUMENT_STEPS.intersection(names) - {"chunk_vectors.drop"}
    assert sorted(ran) == sorted(f"release:{name}" for name in released)


def test_a_runner_reads_its_keys_before_any_step_and_runs_under_their_filter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The include filter is read before the first step deletes anything, every document
    step runs under it as a release step, and the residue is counted after them."""
    from server.erasure.app import saga_steps
    from server.erasure.domain.held_scope import DocFilter
    from server.erasure.store import census, mutations, steps_held

    order: list[str] = []
    f = DocFilter(mode="include", doc_keys=((1,),), docs=((NS, "doc://a"),))

    async def release_keys(*_a: Any, **_k: Any) -> steps_held.ReleaseKeys:
        order.append("keys")
        return steps_held.ReleaseKeys(filter=f)

    async def no_vectors(*_a: Any, **_k: Any) -> bool:
        return False

    def step(name: str) -> Any:
        async def run(_org: str, _scope: Any) -> int:
            saga, at = mutations.current_saga()
            assert mutations.current_doc_filter() == f and saga == E1
            order.append(at)
            return 0

        return run

    async def residue(*_a: Any, **_k: Any) -> dict[str, int]:
        order.append("residue")
        return {"doc://a": 0}

    steps = [(n, step(n)) for n in ("chunks.supersede", "memory.delete", "chunk_vectors.drop")]
    monkeypatch.setattr(steps_held, "release_keys", release_keys)
    monkeypatch.setattr(steps_held, "released_have_vectors", no_vectors)
    monkeypatch.setattr(saga_steps, "authority_steps", lambda _steps: steps)
    monkeypatch.setattr(census, "document_residue", residue)
    asyncio.run(hold_waits._run_namespace_docs(ORG, NS, ["doc://a"], erasure_id=E1, rows=[]))
    assert order == ["keys", "release:chunks.supersede", "residue"]


@pytest.mark.authority_copy
@pytest.mark.parametrize("pg_authority", [False, True])
@pytest.mark.parametrize("user_id", ["", "ana"])
def test_a_release_takes_the_namespace_out_of_the_pre_copy_after_the_documents(
    monkeypatch: pytest.MonkeyPatch, user_id: str, pg_authority: bool
) -> None:
    """Fails when a released document stays in a `loom authority migrate` pre-copy that
    copied it while it was held: under the ClickHouse authority the release runs the
    namespace's removal from the copy, whatever the scope, after the steps that delete the
    document from ClickHouse, so a pass cannot copy it again. No copy exists under the
    Postgres authority."""
    from server.core import authority_copy, pg
    from server.erasure.app import saga_steps
    from server.erasure.domain.held_scope import DocFilter
    from server.erasure.store import census, mutations, steps_held

    ran: list[tuple[str, str, Any]] = []
    f = DocFilter(mode="include", doc_keys=((1,),), docs=((NS, "doc://a"),))

    async def release_keys(*_a: Any, **_k: Any) -> steps_held.ReleaseKeys:
        return steps_held.ReleaseKeys(filter=f)

    async def no_vectors(*_a: Any, **_k: Any) -> bool:
        return False

    async def no_spellings(*_a: Any, **_k: Any) -> list[str]:
        return []

    def step(steps: str) -> Any:
        async def run(_org: str, scope: Any) -> int:
            ran.append((steps, mutations.current_saga()[1], scope))
            return 0

        return run

    async def residue(*_a: Any, **_k: Any) -> dict[str, int]:
        return {"doc://a": 0}

    async def marked(_ch: Any = None) -> authority_copy.Marker:
        return authority_copy.Marker(deployment_id="d", copy_id="c")

    async def forget(_copy: Any, _org: str, namespaces: list[str]) -> int:
        ran.append(("copy", mutations.current_saga()[1], namespaces))
        return 0

    for steps in ("USER_STEPS", "NAMESPACE_STEPS"):
        recorded = tuple((n, step(steps)) for n, _ in getattr(saga_steps, steps))
        monkeypatch.setattr(saga_steps, steps, recorded)
    # Under the Postgres authority the real marker answers that no copy exists.
    if not pg_authority:
        monkeypatch.setattr(authority_copy, "marker", marked)
    monkeypatch.setattr(authority_copy, "forget", forget)
    monkeypatch.setattr(pg, "enabled", lambda: pg_authority)
    monkeypatch.setattr(steps_held, "release_keys", release_keys)
    monkeypatch.setattr(steps_held, "released_have_vectors", no_vectors)
    monkeypatch.setattr(saga_steps, "folded_spellings", no_spellings)
    monkeypatch.setattr(census, "document_residue", residue)
    asyncio.run(hold_waits._run_docs(ORG, NS, ["doc://a"], erasure_id=E1, user_id=user_id))
    forgets = [r for r in ran if r[0] == "copy"]
    if pg_authority:
        assert not forgets
        return
    # The namespace's removal, not the user's namespaces.
    assert forgets == [("copy", "release:authority_copy.forget", [NS])]
    tombstone = ("USER_STEPS" if user_id else "NAMESPACE_STEPS", "release:documents.tombstone")
    assert ran.index(forgets[0]) > ran.index((*tombstone, user_id or NS))


@pytest.mark.parametrize("fails", [True, False])
def test_a_release_removes_from_the_pre_copy_before_it_reads_the_residue(
    monkeypatch: pytest.MonkeyPatch, fails: bool
) -> None:
    """Fails when a release reads its residue before the namespace's removal from a
    `loom authority migrate` pre-copy, or swallows that removal's failure: the residue does
    not count the copy, so its rows would be marked done with the document still copied. A
    document left in ClickHouse still raises ReleaseLeft after the removal."""
    from server.erasure.app import saga_steps
    from server.erasure.domain.held_scope import DocFilter
    from server.erasure.store import census, steps_held

    order: list[str] = []
    f = DocFilter(mode="include", doc_keys=((1,),), docs=((NS, "doc://a"),))

    async def release_keys(*_a: Any, **_k: Any) -> steps_held.ReleaseKeys:
        return steps_held.ReleaseKeys(filter=f)

    async def no_vectors(*_a: Any, **_k: Any) -> bool:
        return False

    async def forget(_org: str, _scope: Any) -> int:
        order.append("forget")
        if fails:
            raise RuntimeError("no long session")
        return 0

    async def residue(*_a: Any, **_k: Any) -> dict[str, int]:
        order.append("residue")
        return {"doc://a": 1}

    monkeypatch.setattr(saga_steps, "NAMESPACE_STEPS", ())
    monkeypatch.setattr(saga_steps, "forget_copy_by_ns", forget)
    monkeypatch.setattr(steps_held, "release_keys", release_keys)
    monkeypatch.setattr(steps_held, "released_have_vectors", no_vectors)
    monkeypatch.setattr(census, "document_residue", residue)
    run = hold_waits._run_docs(ORG, NS, ["doc://a"], erasure_id=E1, user_id="")
    if fails:
        with hold_waits.index_due() as due, pytest.raises(RuntimeError, match="no long session"):
            asyncio.run(run)
        assert order == ["forget"]
        assert due == {NS}  # steps that stopped part way ask for the rebuild
        return
    with hold_waits.index_due() as due, pytest.raises(hold_waits.ReleaseLeft) as left:
        asyncio.run(run)
    assert left.value.left == ("doc://a",)
    assert order == ["forget", "residue"]
    assert due == set()


def test_a_stop_at_already_passed_runs_nothing(w: World) -> None:
    w.rows = [_row("doc://a")]
    assert _run(stop_at=0.0) == (0, True) and w.runs == []


def test_done_rows_past_the_kept_days_are_deleted(w: World) -> None:
    w.expired = {(E1, "doc://old"): 7}
    _run()
    assert w.deleted == [{(E1, "doc://old"): 7}]


def test_the_runners_are_frozen_and_load_their_modules_first() -> None:
    runner = hold_waits.RELEASE_RUNNERS["namespace"]
    with pytest.raises(AttributeError):
        runner.run = None  # type: ignore[misc]
    assert {"namespace", "namespace_list", "user_id"} <= set(hold_waits.RELEASE_RUNNERS)


# ---- the store's statements ----


class _CH:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.reads: list[tuple[str, dict[str, Any]]] = []
        self.executed: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list[Any]:
        if "system.mutations" in sql:
            return [{"mutation_id": "m", "is_done": 1, "parts_to_do": 0, "latest_fail_reason": ""}]
        self.reads.append((sql, params or {}))
        return self.rows

    async def query_one(self, sql: str, params: dict[str, Any] | None = None) -> dict[str, int]:
        return {"n": len(self.rows)}

    async def execute(self, sql: str, params: dict[str, Any] | None = None) -> None:
        self.executed.append((sql, params or {}))


def test_delete_done_takes_the_done_version_and_older_ones_only() -> None:
    ch = _CH(
        [
            {"erasure_id": E1, "source_uri": "doc://a", "version": 5},  # an older waiting
            {"erasure_id": E1, "source_uri": "doc://a", "version": 7},  # the done one
            {"erasure_id": E1, "source_uri": "doc://a", "version": 9},  # reopened since
        ]
    )
    n = asyncio.run(store.delete_done(ORG, NS, {(E1, "doc://a"): 7}, ch=ch))  # type: ignore[arg-type]
    assert n == 2
    (sql, params) = ch.executed[0]
    assert "(erasure_id, source_uri, version) IN {rows:Array(Tuple(UUID, String, UInt64))}" in sql
    assert params["rows"] == [(E1, "doc://a", 5), (E1, "doc://a", 7)]
    assert "FINAL" not in ch.reads[0][0]


def test_the_free_rows_read_leaves_out_what_a_hold_covers() -> None:
    from server.knowledge.domain.legal_holds import covered_sql

    ch = _CH([])
    asyncio.run(store.free_waiting_rows(ORG, NS, 10, ch=ch))  # type: ignore[arg-type]
    ((sql, params),) = ch.reads
    assert f"NOT {covered_sql()}" in sql and params["held_ns"] == [NS]


@pytest.mark.legal_holds  # the store's own read, which the unit fakes stub
def test_discovery_reads_no_final_and_pages_by_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(store, "WAIT_KEYS_PAGE", 2)
    pages = [
        [{"org": "a", "namespace": "x", "v": 1}, {"org": "a", "namespace": "y", "v": 2}],
        [{"org": "b", "namespace": "x", "v": 3}],
    ]
    seen: list[dict[str, Any]] = []

    class Paged:
        async def query_all(self, sql: str, params: dict[str, Any]) -> list[Any]:
            assert "FINAL" not in sql
            seen.append(params)
            return pages[len(seen) - 1]

    out = asyncio.run(store.waiting_versions(days=90, ch=Paged()))  # type: ignore[arg-type]
    assert out == {("a", "x"): 1, ("a", "y"): 2, ("b", "x"): 3}
    assert [(p["a_org"], p["a_ns"]) for p in seen] == [("", ""), ("a", "y")]


def _wait_row(namespace: str, erasure_id: str, uri: str, state: str, version: int) -> str:
    return f"('{ORG}', '{namespace}', '{erasure_id}', '{uri}', 'test', [1], '{state}', {version})"


def test_an_erasure_waits_on_the_asked_addresses_that_hold_a_waiting_row_of_it() -> None:
    """Of the addresses asked, in any namespace, an erasure waits on those whose newest
    row of it reads `waiting`: not one whose row is `done`, one only another erasure
    waits on, one with no row, or one that was not asked. The `done` version is a part
    of its own, as the release leg writes it: a read of the parts as they lie would
    answer its `waiting` version."""
    from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl

    if CLICKHOUSE is None:
        pytest.skip("clickhouse binary not installed")
    rows = [
        _wait_row(NS, E1, "doc://waiting", "waiting", 1),
        _wait_row("open", E1, "doc://waiting", "waiting", 1),
        _wait_row(NS, E1, "doc://finished", "waiting", 1),
        _wait_row(NS, E2, "doc://of-another", "waiting", 1),
        _wait_row(NS, E1, "doc://not-asked", "waiting", 1),
    ]
    insert = (
        "INSERT INTO loom.erasure_hold_waits (org, namespace, erasure_id, source_uri, "
        "scope_type, hold_ids, state, version) VALUES "
    )
    ch = LocalCH(
        ddl("erasure_hold_waits"),
        insert + ", ".join(rows),
        insert + _wait_row(NS, E1, "doc://finished", "done", 2),
    )
    asked = [
        (NS, "doc://waiting"),
        ("open", "doc://waiting"),
        (NS, "doc://finished"),
        (NS, "doc://of-another"),
        (NS, "doc://no-row"),
    ]
    waited = asyncio.run(store.waiting_addresses(ORG, E1, asked, ch=ch))  # type: ignore[arg-type]
    assert waited == {(NS, "doc://waiting"), ("open", "doc://waiting")}
    assert asyncio.run(store.waiting_addresses(ORG, E2, asked, ch=ch)) == {  # type: ignore[arg-type]
        (NS, "doc://of-another")
    }
    assert asyncio.run(store.waiting_addresses("another-org", E1, asked, ch=ch)) == set()  # type: ignore[arg-type]


def test_no_address_asked_reads_no_wait_row() -> None:
    ch = _CH([])
    assert asyncio.run(store.waiting_addresses(ORG, E1, [], ch=ch)) == set()  # type: ignore[arg-type]
    assert ch.reads == []
