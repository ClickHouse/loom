"""`speaker_decisions.purge`: a decision with history takes more than one purge call (its
history and entity mutations are sent unwaited), so the purge waits for the decision
tables' mutations and calls again with the keys left, within `PURGE_SETTLE_S`, and
answers the keys still unconfirmed for the caller to keep.

A defect these fail on: a first call that leaves a key answered as done, a confirmed key
purged again, a wait past the bound, a busy mutation table spun on without a pause, a key
written since its judgement purged, or taken for one whose purge waits, or a purge begun
stopped by a record written at the key with no row; a key taken for one with no row left
while a head of it lives, or for one no person wrote in since a bound while their version
with content stands in either history, or read so under Postgres before ClickHouse holds
what the authority committed; a person's delete, their tombstone, read as their
content."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from server.memory.app import decision_purge, speaker_decisions
from server.memory.domain.labels import SUPERSEDED_TRACE
from server.memory.domain.lineage import (
    ERASURE_CAUSE,
    EXTRACTOR_AGENT,
    CheckFlag,
    Quote,
    flags_to_json,
    quotes_to_json,
)
from server.memory.domain.redaction_lineage import ERASURE_SCRUB_REASON
from server.memory.store import decision_purge as purge_store
from server.memory.store import decision_sources
from server.memory.store.decision_sources import _unquoted
from tests.unit import speaker_world as sw
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl

_A = ("eng", "extractor", "-", "-", "decision:a")
_B = ("eng", "extractor", "-", "-", "decision:b")


class Store:
    """Keys a purge call confirms only once `calls_to_confirm` calls named them."""

    def __init__(self, calls_to_confirm: dict[Any, int]) -> None:
        self.left = dict(calls_to_confirm)
        self.calls: list[list[Any]] = []
        self.sleeps: list[float] = []
        self.mutations_running = 0  # reads of system.mutations still answering one

    async def purge_decisions(self, org: str, keys: list[Any], **kw: Any) -> int:
        assert kw == {
            "cause": "erasure",
            "pass_id": "e1",
            "vectors": "now",
            "saga": "e1",
            "held_at": None,
            "held_there": None,
        }
        self.calls.append(list(keys))
        for k in keys:
            self.left[k] -= 1
        return sum(1 for k in keys if self.left[k] <= 0)

    async def edges_of_decisions(self, org: str, keys: list[Any]) -> dict[Any, list[Any]]:
        return {k: [SimpleNamespace(state="live")] for k in keys if self.left[k] > 0}

    async def unfinished_mutations(self) -> dict[str, int]:
        if self.mutations_running:
            self.mutations_running -= 1
            return {"memory_versions": 1}
        return {}


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> Store:
    s = Store({_A: 1, _B: 3})
    now = [0.0]

    async def sleep(seconds: float) -> None:
        s.sleeps.append(seconds)
        now[0] += seconds

    monkeypatch.setattr(decision_purge, "purge_decisions", s.purge_decisions)
    monkeypatch.setattr(decision_sources, "edges_of_decisions", s.edges_of_decisions)
    monkeypatch.setattr(purge_store, "unfinished_mutations", s.unfinished_mutations)
    monkeypatch.setattr(speaker_decisions.asyncio, "sleep", sleep)
    monkeypatch.setattr(speaker_decisions.time, "monotonic", lambda: now[0])
    return s


async def test_a_key_with_history_is_called_again_until_confirmed(store: Store) -> None:
    store.mutations_running = 2
    assert await speaker_decisions.purge("o", [_B, _A, _B], erasure_id="e1") == []
    # The confirmed key is not purged again; each retry waits for the mutations first.
    assert store.calls == [[_A, _B], [_B], [_B]]
    assert len(store.sleeps) == 4 and all(s == speaker_decisions.PURGE_POLL_S for s in store.sleeps)


async def test_keys_still_unconfirmed_at_the_bound_are_answered(store: Store) -> None:
    store.mutations_running = 10**6  # a backlog that outlasts the wait
    assert await speaker_decisions.purge("o", [_A, _B], erasure_id="e1") == [_B]
    assert store.calls == [[_A, _B]]
    assert sum(store.sleeps) == pytest.approx(speaker_decisions.PURGE_SETTLE_S)


async def test_a_call_that_confirms_every_key_reads_nothing_more(store: Store) -> None:
    store.left[_B] = 1
    assert await speaker_decisions.purge("o", [_A, _B], erasure_id="e1") == []
    assert store.calls == [[_A, _B]] and store.sleeps == []


async def test_no_keys_cost_no_call(store: Store) -> None:
    assert await speaker_decisions.purge("o", [], erasure_id="e1") == []
    assert store.calls == []


async def test_the_purge_writes_as_the_speaker_erasure(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the purge's link erase and the holders' sets it sends fall back to the
    source sync worker's actor: a link row they write would name that worker, not the
    erasure, as its writer."""
    from server.knowledge.domain.sources import SYNC_WORKER_ACTOR
    from server.knowledge.domain.speaker_text import SPEAKER_ERASURE_ACTOR
    from server.memory.app.provenance import writer_actor

    actors: list[str] = []
    purge = store.purge_decisions

    async def purge_as(org: str, keys: list[Any], **kw: Any) -> int:
        actors.append(writer_actor(SYNC_WORKER_ACTOR))
        return await purge(org, keys, **kw)

    monkeypatch.setattr(decision_purge, "purge_decisions", purge_as)
    await speaker_decisions.purge("o", [_A], erasure_id="e1")
    assert actors == [SPEAKER_ERASURE_ACTOR]


async def test_a_purge_over_held_heads_leaves_a_key_written_since(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`purge_held` hands each call the head versions its caller judged under each name, a
    key with none left out of that name's map, and leaves out a key the purge answers was
    written since, purging the rest."""
    calls: list[tuple[list[Any], Any, Any]] = []

    async def purge_decisions(org: str, keys: list[Any], **kw: Any) -> int:
        calls.append((list(keys), kw["held_at"], kw["held_there"]))
        if _B in keys:
            raise decision_purge.HeadsMoved([_B[4]])
        return len(keys)

    monkeypatch.setattr(decision_purge, "purge_decisions", purge_decisions)
    held = {_A: (5, 9), _B: (None, 4)}
    left, moved = await speaker_decisions.purge_held("o", [_B, _A], held, erasure_id="e1")
    assert (left, moved) == ([], [_B])
    assert calls == [
        ([_A, _B], {"decision:a": 5}, {"decision:a": 9, "decision:b": 4}),
        ([_A], {"decision:a": 5}, {"decision:a": 9}),
    ]


async def test_a_key_whose_head_under_the_other_name_moved_is_not_purged_again(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A purge leaves a key whose head under the other name moved after the namespace's
    deletes unconfirmed (`_purge_other_name`): `purge_over` reads the heads there of the
    keys left before it waits, answers that key as written since and purges only the rest
    again, where a key whose head there is gone, or stands where it was judged, waits."""
    _c = ("eng", "extractor", "-", "-", "decision:c")
    _d = ("eng", "extractor", "-", "-", "decision:d")
    calls: list[list[Any]] = []

    async def purge_decisions(org: str, keys: list[Any], **kw: Any) -> int:
        calls.append(list(keys))
        return int(_A in keys)

    async def edges_of_decisions(org: str, keys: list[Any]) -> dict[Any, list[Any]]:
        return {k: [SimpleNamespace(state="live")] for k in keys if k != _A}

    async def rows_under_other_name(identities: list[Any]) -> dict[Any, Any]:
        there = {_B: 7, _c: 8}
        return {i: SimpleNamespace(version=there[i[1:]]) for i in identities if i[1:] in there}

    monkeypatch.setattr(decision_purge, "purge_decisions", purge_decisions)
    monkeypatch.setattr(decision_sources, "edges_of_decisions", edges_of_decisions)
    monkeypatch.setattr(decision_purge, "rows_under_other_name", rows_under_other_name)
    held = {"decision:b": 4, "decision:c": 8, "decision:d": 6}
    left, moved = await speaker_decisions.purge_over(
        "o", [_d, _c, _B, _A], erasure_id="e1", held_at={}, held_there=held
    )
    assert (left, moved) == ([_c, _d], [_B])
    assert calls[0] == [_A, _B, _c, _d] and len(calls) > 1
    assert all(c == [_c, _d] for c in calls[1:])


async def test_a_bounded_key_is_judged_by_what_it_held_at_its_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A person erasure's later judgement of decisions a person wrote since it completed
    (`bounded`, that completion) judges one version by version while a version of it
    stood by the completion: a memory version at or below it, or, for one no memory
    version states, a record written by then. Fails when a key whose only versions were
    written since is judged by them (A, and D, whose record no row states, and F, whose
    one entry from before is a proposal, no version until a review accepts it), or one
    whose record from before the completion states no memory version is judged whole (C),
    or a version written since is scrubbed (E's r8): a key with no bound is judged as
    before."""
    since = datetime(2026, 10, 3, tzinfo=UTC)
    bound = int(since.timestamp()) * 10**9
    later = sw.version("r9", "Ship it later", current=True, memory_versions=(bound + 20,))
    early = sw.version("r0", "Ana: ship it", memory_versions=(5,))
    old = sw.version("r1", "Ana: ship it")
    unstated = sw.version("r8", "Ana: ship it", written_at=since + timedelta(minutes=1))
    keys = ("decision:c", "decision:d", "decision:e", "decision:f")
    _c, _d, _e, _f = (replace_key(_A, k) for k in keys)
    proposed = replace(sw.version("p1", "Ana: ship it"), proposal=True, status="pending")
    read = {
        _A: [later],
        _B: [early, later],
        _c: [old, later],
        _d: [replace(unstated, current=True, status="active")],
        _e: [early, unstated, later],
        _f: [later, proposed],
    }

    async def versions(org: str, ns: str, names: Any, **kw: Any) -> Any:
        assert kw == {"with_proposals": True, "every_name": True}
        return read

    async def holding_of(*_a: Any, **_kw: Any) -> set[str]:
        return set()

    async def quoted_of(got: Any) -> set[Any]:
        assert got == {**read, _A: [], _d: [], _f: []}
        return {
            (k, v.version_id) for k, vs in got.items() for v in vs if "Ana" in v.texts["outcome"]
        }

    monkeypatch.setattr(speaker_decisions.decision_versions_read, "versions", versions)
    monkeypatch.setattr(speaker_decisions.purge_store, "holding_of", holding_of)
    judged = await speaker_decisions.judge_keys(
        "o",
        [_A, _B, _c, _d, _e, _f],
        quoted_of,
        person_keys=(),
        needles=frozenset(),
        apart=True,
        bounded={k: bound for k in (_A, _B, _c, _d, _e, _f)},
    )
    versioned = [judged[k].versioned for k in (_A, _B, _c, _d, _e, _f)]
    assert versioned == [False, True, True, False, True, False]
    assert dict(judged[_c].scrub) == {"r1": ()}
    assert dict(judged[_e].scrub) == {"r0": (5,)}


def replace_key(key: Any, memory_key: str) -> Any:
    return (*key[:4], memory_key)


async def test_a_purge_begun_runs_to_confirmation_reading_no_record(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`purge_held` purges a key a call left unconfirmed again until it is confirmed,
    reading no record of it before the wait: a record written at the key with no row since
    the call's deletes moves no head, and goes with the key. Only a key whose head under
    the other name moved is left out of the calls after it."""
    _a, _b, _c = (
        ("eng", EXTRACTOR_AGENT, "-", "-", k) for k in ("decision:a", "decision:b", "decision:c")
    )
    calls: list[list[Any]] = []

    async def purge_decisions(org: str, keys: list[Any], **kw: Any) -> int:
        calls.append(list(keys))
        return len(keys) if len(calls) > 1 else int(_a in keys)

    async def edges_of_decisions(org: str, keys: list[Any]) -> dict[Any, list[Any]]:
        live = set(keys) - ({_a} if len(calls) == 1 else set(keys))
        return {k: [SimpleNamespace(state="live")] for k in keys if k in live}

    async def versions(*a: Any, **kw: Any) -> Any:
        raise AssertionError("no record is read before the wait")

    async def rows_under_other_name(identities: list[Any]) -> dict[Any, Any]:
        return {}

    monkeypatch.setattr(decision_purge, "purge_decisions", purge_decisions)
    monkeypatch.setattr(decision_sources, "edges_of_decisions", edges_of_decisions)
    monkeypatch.setattr(speaker_decisions.decision_versions_read, "versions", versions)
    monkeypatch.setattr(decision_purge, "rows_under_other_name", rows_under_other_name)
    held = {k: (5, None) for k in (_a, _b, _c)}
    assert await speaker_decisions.purge_held("o", [_c, _b, _a], held, erasure_id="e1") == (
        [],
        [],
    )
    assert calls == [[_a, _b, _c], [_b, _c]]


async def test_a_decision_moved_back_is_one_whose_row_there_is_a_moves_tombstone_since(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`moved_back`: the key's newest row under the other name is the tombstone a move
    left (`left_by_a_move`) above the bound. One moved at the bound, a tombstone of
    another cause, a live row there, and a key with no row there are not."""
    _c, _d, _e = (replace_key(_A, k) for k in ("decision:c", "decision:d", "decision:e"))

    def row(version: int, *, moved: bool = True, tombstoned: bool = True) -> Any:
        return SimpleNamespace(
            version=version,
            tombstoned_at="2026-10-03 09:00:00" if tombstoned else None,
            source_trace=SUPERSEDED_TRACE if moved else "",
        )

    there = {
        ("o", *_A): row(11),
        ("o", *_B): row(10),
        ("o", *_c): row(11, moved=False),
        ("o", *_d): row(11, tombstoned=False),
    }

    async def rows_under_other_name(idents: Any) -> Any:
        return {i: there[i] for i in idents if i in there}

    monkeypatch.setattr(decision_purge, "rows_under_other_name", rows_under_other_name)
    assert await speaker_decisions.moved_back("o", [_A, _B, _c, _d, _e], 10) == {_A}


async def test_a_head_is_read_with_whether_it_is_a_tombstone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`head_rows` answers each head under both names with whether it is a tombstone, a
    delete's or a move's, whatever its status; `tombstoned` holds when each head is one or
    gone, and fails for a key with a head that lives under either name, a row no read
    serves (rejected) included."""
    _c, _d = (replace_key(_A, k) for k in ("decision:c", "decision:d"))

    def row(version: int, *, gone: bool, status: str = "active") -> Any:
        at = "2026-10-03 09:00:00" if gone else None
        return SimpleNamespace(version=version, actor="human:ben", tombstoned_at=at, status=status)

    here = {
        ("o", *_A): row(5, gone=True),
        ("o", *_B): row(6, gone=False),
        ("o", *_c): row(7, gone=True),
    }
    there = {
        ("o", *_A): row(8, gone=True),
        ("o", *_B): row(9, gone=True),
        ("o", *_c): row(9, gone=False, status="rejected"),
    }

    async def heads(idents: Any, **kw: Any) -> Any:
        assert kw == {"sequential": True, "include_tombstoned": True}
        return {i: here[i] for i in idents if i in here}

    async def rows_under_other_name(idents: Any) -> Any:
        return {i: there[i] for i in idents if i in there}

    monkeypatch.setattr(speaker_decisions, "memory_rows_by_identity_keys", heads)
    monkeypatch.setattr(decision_purge, "rows_under_other_name", rows_under_other_name)
    read = await speaker_decisions.head_rows("o", [_A, _B, _c, _d])
    Head = speaker_decisions.Head
    assert read == {
        _A: (Head(5, "human:ben", True), Head(8, "human:ben", True)),
        _B: (Head(6, "human:ben", False), Head(9, "human:ben", True)),
        _c: (Head(7, "human:ben", True), Head(9, "human:ben", False)),
        _d: (None, None),
    }
    assert [speaker_decisions.tombstoned(read[k]) for k in (_A, _B, _c, _d)] == [
        True,
        False,
        False,
        True,
    ]
    assert speaker_decisions.tombstoned((None, Head(9, "human:ben", True)))
    assert not speaker_decisions.tombstoned((Head(5, "worker:x", False), None))


@pytest.mark.parametrize("postgres", [False, True], ids=["clickhouse", "postgres"])
async def test_content_a_person_wrote_since_is_read_under_both_names(
    monkeypatch: pytest.MonkeyPatch, postgres: bool
) -> None:
    """`content_written_since` reads the history under the shadow's name and under the
    namespace's name for a version a person wrote above the bound that is no tombstone
    (`written_by_people` with `content`), of the extractor's keys alone; under the
    Postgres authority after the wait at both names' delivery barrier, answering None
    when a delivery is owed past it."""
    from server.memory.app.search import pg_validation

    a, b, c = (("eng", EXTRACTOR_AGENT, "-", "-", f"decision:{k}") for k in "abc")
    person = ("eng", "bot", "u1", "-", "decision:d")
    reads: list[tuple[str, list[str], dict[str, Any]]] = []
    waits: list[list[str]] = []

    async def written_by_people(org: str, ns: str, keys: list[str], **kw: Any) -> set[str]:
        reads.append((ns, list(keys), kw))
        return {"decision:a"} if kw["own_name"] else {"decision:c"}

    owed = [False]

    async def admit_review_rows(org: str, names: list[str], **kw: Any) -> bool:
        waits.append(list(names))
        if owed[0]:
            raise pg_validation.ProjectionBehindError("a delivery is owed")
        return False

    monkeypatch.setattr(decision_sources, "written_by_people", written_by_people)
    monkeypatch.setattr(speaker_decisions.pg, "enabled", lambda: postgres)
    monkeypatch.setattr(pg_validation, "admit_review_rows", admit_review_rows)
    found = await speaker_decisions.content_written_since("o", [a, b, c, person], 10)
    assert found == {a, c}
    assert [(ns, kw["own_name"], kw["content"], kw["since"]) for ns, _k, kw in reads] == [
        ("eng", False, True, 10),
        ("eng", True, True, 10),
    ]
    assert all(
        sorted(keys) == ["decision:a", "decision:b", "decision:c"] for _n, keys, _kw in reads
    )
    assert waits == ([["eng", "eng~derived"]] if postgres else [])
    if postgres:
        owed[0] = True
        assert await speaker_decisions.content_written_since("o", [a], 10) is None
        assert len(reads) == 2
    assert await speaker_decisions.content_written_since("o", [], 10) == set()


def _history_row(key: str, version: int, actor: str, *, tombstone: bool = False) -> str:
    """A version of the extractor's row of `key` in the history under `eng`'s shadow."""
    gone = "now()" if tombstone else "NULL"
    return (
        "INSERT INTO loom.memory_versions (org, namespace, agent, user_id, session_id,"
        " memory_key, memory_type, value, version, memory_id, actor, tombstoned_at) VALUES"
        f" ('o', 'eng~derived', '{EXTRACTOR_AGENT}', '-', '-', '{key}', 'decision',"
        f" 'Decided.', {version}, generateUUIDv4(), '{actor}', {gone})"
    )


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
async def test_a_persons_tombstone_is_no_content_on_the_real_schema() -> None:
    """On the real schema, in the history under the shadow's name, above the bound 10: a
    person's edit of a, a person's delete of b (a tombstone) beside an edit of theirs
    below the bound, and a worker's edit of c. Fails when the read with `content` counts
    the person's tombstone, or the read without it leaves the tombstone out: with
    `content` only a is answered, without it a and b."""
    person = "human:user:u-1"
    local = LocalCH(
        ddl("memory_versions"),
        _history_row("decision:a", 11, person),
        _history_row("decision:b", 9, person),
        _history_row("decision:b", 12, person, tombstone=True),
        _history_row("decision:c", 13, "worker:decision-cascade"),
    )
    keys = ["decision:a", "decision:b", "decision:c"]
    read = decision_sources.written_by_people
    assert await read("o", "eng", keys, since=10, content=True, ch=local) == {"decision:a"}
    assert await read("o", "eng", keys, since=10, ch=local) == {"decision:a", "decision:b"}


async def test_a_decision_kept_whole_loses_her_quotes_and_its_versions_up_to_the_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A decision a person wrote since the erasure completed, no record version of which
    stood by then, is kept whole: under the review leases of its memory key, held until
    every write is done, the quotes of its edges that hold her words go, with the speaker
    her keys name, her keys go from its records, its memory versions under both names up
    to the completion are redacted, one after it staying, and her people tags go from its
    rows."""
    calls: list[Any] = []

    @asynccontextmanager
    async def rewrite_lease(org: str, key: Any) -> AsyncIterator[None]:
        calls.append(("lease", key))
        yield
        calls.append(("released", key))

    async def stamp_quotes(org: str, key: Any, quoted: Any, **kw: Any) -> int:
        texts = ["Ana: ship it", "Ben: later"]
        calls.append(("stamp", key, [t for t in texts if quoted(t)], kw))
        return 0

    async def writer_versions(org: str, ns: str, writers: list[Any], **kw: Any) -> Any:
        assert kw == {"every_name": True}
        return {writers[0]: [SimpleNamespace(version=v) for v in (3, 10, 12)]}

    async def redact(org: str, key: Any, versions: Any, **kw: Any) -> int:
        calls.append(("redact", key, sorted(versions), kw))
        return 0

    async def restamp_kept(org: str, key: Any, scrubbed: Any, **kw: Any) -> int:
        calls.append(("restamp", key, tuple(scrubbed), kw))
        return 0

    async def clear_people(org: str, key: Any, person_keys: Any) -> int:
        calls.append(("clear", key, person_keys))
        return 1

    monkeypatch.setattr(speaker_decisions, "rewrite_lease", rewrite_lease)
    monkeypatch.setattr(speaker_decisions, "restamp_kept", restamp_kept)
    monkeypatch.setattr(decision_purge, "clear_people", clear_people)
    monkeypatch.setattr(decision_sources, "stamp_quotes", stamp_quotes)
    monkeypatch.setattr(speaker_decisions.records, "writer_versions", writer_versions)
    monkeypatch.setattr(decision_purge, "redact_decision_versions", redact)
    left = await speaker_decisions.keep_whole(
        "o",
        _A,
        lambda text: text.startswith("Ana"),
        10,
        person_keys={"p1"},
        redacted_by="speaker-erasure",
    )
    assert left == 0
    assert calls == [
        ("lease", _A),
        ("stamp", _A, ["Ana: ship it"], {"person_keys": {"p1"}, "cause": ERASURE_CAUSE}),
        ("restamp", _A, (), {"person_keys": {"p1"}}),
        (
            "redact",
            _A,
            [3, 10],
            {"reason": ERASURE_SCRUB_REASON, "redacted_by": "speaker-erasure"},
        ),
        ("clear", _A, {"p1"}),
        ("released", _A),
    ]


def test_a_stamp_by_quote_drops_her_quotes_and_a_speaker_left_with_none() -> None:
    """The quotes a stamp by quote takes, with the check flags on them: an edge left with
    a quote keeps its speaker unless its person keys are hers, one left with none loses
    it, and one it changes nothing of is not rewritten."""
    f = sw.decision("d1", "zoom://m/1")
    edge = sw.mined_edge(f, "eng", "zoom://m/1", 2, 1)
    hers = Quote("Ana: ship it", 1, "", None, None, None, "")
    his = Quote("Ben: later", 2, "", None, None, None, "")
    flag = CheckFlag("name", "Ben", "quote", 1, 0, 3, None, None, "")
    both = replace(
        edge, quotes=(hers, his), check_flags=(flag,), speaker="Ben", speaker_keys=("b",)
    )

    def quoted(text: str) -> bool:
        return text.startswith("Ana")

    values = _unquoted(both, quoted, {"a"}, ERASURE_CAUSE)
    assert values is not None
    assert values[0] == quotes_to_json([his]) and values[2:] == ("Ben", ["b"], ERASURE_CAUSE)
    assert values[1] == flags_to_json([replace(flag, quote_index=0)])
    named = replace(both, speaker_keys=("a",))
    assert _unquoted(named, quoted, {"a"}, ERASURE_CAUSE)[2:4] == ("", [])  # type: ignore[index]
    only = replace(edge, quotes=(hers,), speaker="Ana", speaker_keys=("x",))
    assert _unquoted(only, quoted, {"a"}, ERASURE_CAUSE)[2:4] == ("", [])  # type: ignore[index]
    assert _unquoted(replace(edge, quotes=(his,), speaker="Ben"), quoted, {"a"}, "") is None
