"""An erasure of a label namespace takes the turns a capture stored apart beside the facts it
takes (`label_reach`, `steps_labels.reached_turns`), on clickhouse-local over the production
tables: the evidence rows of a derived shadow that the links of a memory key the step takes,
in the shadow or in its target, name, or that a raw-turn chunk it reaches copies under its
own user and agent, with the chunks that copy them, unless another row names them: a live
link of a memory the erasure does not take, in the shadow or in its target, a chunk the step
leaves under the turn's own user and agent, or an evidence link held for retry of a memory
that stays. Under the Postgres authority a memory whose head stays keeps the turns it links,
whatever its ClickHouse copy says. Its census counts those still stored, as the step reads
them.

A defect these fail on: a step that takes the facts and their chunks and leaves the turns
(`loom.memory_evidence` carries no label column); a step that takes a turn a fact of another
label, a key whose newest version stays, a memory of the target, a memory whose copy has not
reached ClickHouse, a chunk the plan leaves or a link held for retry of a memory that stays
still names, or a turn of the target, or of another capture that chunked the same text; one
whose chunk of another capture at the same place keeps a turn, or that deletes that chunk
with the turn; one that keeps a turn only a held link of a memory it takes, or of one no row
holds, names; one that leaves a turn only a target memory the same erasure takes links,
whether a key of the shadow it takes links it too, under any plan, or, under an org-wide
plan, no row of the shadow names it, or that takes such a turn under a scoped plan, which
reads no label of it; one that judges a memory by its id alone, so the shared row beside a
person's kept version, which holds the kept version's id, keeps a turn only the kept version
links, or loses one it links itself; one that judges a memory by the key the step takes, so
a turn that a link, or one held for retry, of a memory another agent's key it leaves holds
too, in the shadow or in its target, names goes, or that reads those ids one slice at a
time; one that lets a retired link keep a turn, or takes one a link written again since, or
in the second its retirement is dated, keeps; under the Postgres authority, one that takes a
turn a key whose head a revision moved off the reach links, or that reads the turns before
the heads of every namespace went; a step that takes the facts before the turns, or the
reached chunks before the turns, so a rerun no longer finds them, or the turns before the
chunks that copy them, whose user a person erasure reads from the turn; one that binds every
session of the turns to one parameter; a census that misses a turn beside a reached fact
stored after the step; a step or census that, under a profile that joins with nulls, misses
a turn only a reached chunk names.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest

from server.core import content_directory, pg
from server.core.naming import shadow_of
from server.erasure.app import hold_waits, label_reach
from server.erasure.store import steps_labels
from server.erasure.store.mutations import recorded_scope
from server.memory.app import derived_erasure, labels, projection_failures
from server.memory.app.labels import Reached
from server.memory.store import apart_turns, redaction
from tests.unit.clickhouse_local import CLICKHOUSE, VECTOR, KeptCH, ddl, run, view

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse is not installed"),
]

TARGET = "eng"
SHADOW = shadow_of(TARGET)
REACHED, OTHER, LEFT = 7, 8, 9


def _id(n: int) -> str:
    return f"00000000-0000-0000-0000-{n:012x}"


# (namespace, user, key, memory id, version, label set id) of each memory version: k1 a
# fact of the erased name; k2 one of another label of the same capture; k3 a key reached at
# version 1 whose newest version is of another label; k4 a key of another label whose
# newest version is reached; t1 an unlabelled memory of the target.
_FACTS = [
    (SHADOW, "p1", "k1", 1, 1, REACHED),
    (SHADOW, "p1", "k2", 2, 1, OTHER),
    (SHADOW, "p1", "k3", 3, 1, REACHED),
    (SHADOW, "p1", "k3", 3, 2, OTHER),
    (SHADOW, "p1", "k4", 4, 1, OTHER),
    (SHADOW, "p1", "k4", 4, 2, REACHED),
    (TARGET, "p1", "t1", 5, 1, 0),
]
# (namespace, key, memory id, turn) of each link.
_LINKS = [
    (SHADOW, "k1", 1, 1),  # k1's alone: goes
    (SHADOW, "k1", 1, 2),
    (SHADOW, "k2", 2, 2),  # k2 links it too: stays
    (SHADOW, "k2", 2, 3),  # k2's alone: stays
    (SHADOW, "k1", 1, 4),
    (TARGET, "t1", 5, 4),  # an unlabelled memory of the target links it too: stays
    (SHADOW, "k3", 3, 7),  # k3's newest version stays: stays
    (SHADOW, "k4", 4, 8),  # k4 goes whole, but chunk 3, which stays, copies it: stays
    (SHADOW, "k4", 4, 10),  # k4's alone: goes
]
# (chunk index, hash character, turn, label set id, parent key) of each raw-turn chunk of
# the shadow: turn 5 no fact links (its link write failed), and a reached chunk copies it;
# chunk 3, of another label under k1, which the step does not take whole, stays and keeps
# turn 8; chunk 4, of another label under k4, which the step takes whole, goes with turn 10.
_CHUNKS = [
    (0, "a", 1, REACHED, "k1"),
    (1, "b", 5, REACHED, "k1"),
    (2, "c", 3, OTHER, "k1"),
    (3, "d", 8, OTHER, "k1"),
    (4, "e", 10, OTHER, "k4"),
]
# The turns of the shadow, and the target's own turn 6.
_TURNS = [(SHADOW, n) for n in (1, 2, 3, 4, 5, 7, 8, 10)] + [(TARGET, 6)]
# The turns the step leaves.
_KEPT = [(SHADOW, 2), (SHADOW, 3), (SHADOW, 4), (TARGET, 6), (SHADOW, 7), (SHADOW, 8)]


def _facts(facts: list[tuple[str, str, str, int, int, int]], session: str = "s1") -> str:
    rows = ", ".join(
        f"('o', '{ns}', 'a', '{user}', '{session}', '{key}', '{_id(mid)}', {version}, {set_id})"
        for ns, user, key, mid, version, set_id in facts
    )
    return (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,"
        f" memory_id, version, label_set_id) VALUES {rows}"
    )


def _links(links: list[tuple[str, str, int, int]]) -> str:
    rows = ", ".join(f"('o', '{ns}', '{k}', '{_id(m)}', '{_id(e)}')" for ns, k, m, e in links)
    return (
        "INSERT INTO loom.memory_belief_sources (org, namespace, memory_key, memory_id,"
        f" evidence_id) VALUES {rows}"
    )


def _turns(turns: list[tuple[str, int]], session: str = "s1") -> str:
    rows = ", ".join(
        f"('o', '{ns}', 'a', 'p1', '{session}', '{_id(e)}', 'said')" for ns, e in turns
    )
    return (
        "INSERT INTO loom.memory_evidence (org, namespace, agent, user_id, session_id,"
        f" evidence_id, content) VALUES {rows}"
    )


def _sources(sources: list[tuple[str, int, str, int]]) -> str:
    """(agent, chunk index, hash character, turn) of each chunk link of the shadow."""
    rows = ", ".join(
        f"('o', '{SHADOW}', '{agent}', 's1', {i}, repeat('{sha}', 64), '{_id(e)}')"
        for agent, i, sha, e in sources
    )
    return (
        "INSERT INTO loom.memory_chunk_sources (org, namespace, agent, session_id, chunk_index,"
        f" content_sha256, evidence_id) VALUES {rows}"
    )


def _chunks(chunks: list[tuple[int, str, int, int, str]]) -> list[str]:
    """The raw-turn chunks of the shadow in session s1, and their links to their turns."""
    rows = ", ".join(
        f"('o', '{SHADOW}', 'a', 'p1', 's1', {i}, repeat('{sha}', 64), 'said', {VECTOR}, 'm',"
        f" 'memory.set_from_messages:s1', '{parent}', {set_id})"
        for i, sha, _e, set_id, parent in chunks
    )
    return [
        "INSERT INTO loom.memory_chunks (org, namespace, agent, user_id, session_id, chunk_index,"
        " content_sha256, content, embedding, embedding_model, source_url, parent_memory_key,"
        f" label_set_id) VALUES {rows}",
        _sources([("a", i, sha, e) for i, sha, e, _set, _parent in chunks]),
    ]


def _failure(
    namespace: str,
    projection: str,
    status: str,
    turns: list[int],
    memory: int = 10,
    *,
    links: list[int] | None = None,
) -> str:
    """A failed evidence link of `memory`, held for retry, naming `turns`; with `links`,
    the turns its capture recorded that it links the memory to."""
    payload: dict[str, Any] = {"evidence_ids": [_id(e) for e in turns], "memory_ids": [_id(memory)]}
    if links is not None:
        refs = [[_id(e), 0, 4] for e in links]
        payload["links"] = {_id(memory): {"support_type": "extracted_from", "refs": refs}}
    return (
        "INSERT INTO loom.memory_projection_failures (failure_id, org, namespace, projection,"
        f" payload, status) VALUES (generateUUIDv4(), 'o', '{namespace}', '{projection}',"
        f" '{json.dumps(payload)}', '{status}')"
    )


def _setup() -> list[str]:
    return [
        "SET enable_quantized_codec = 1",
        ddl("memory"),
        ddl("memory_versions"),
        view("memory_versions_mv"),
        ddl("memory_embeddings"),
        ddl("memory_belief_sources"),
        ddl("memory_evidence"),
        ddl("memory_chunk_sources"),
        ddl("memory_chunks"),
        ddl("memory_projection_failures"),
        ddl("memory_change_requests"),
        _facts(_FACTS),
        _links(_LINKS),
        _turns(_TURNS),
        *_chunks(_CHUNKS),
    ]


@pytest.fixture
def ch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> KeptCH:
    """The tables, the step's ClickHouse reads and deletes on them, and its other legs
    (Postgres, documents, drafts, episodes, index purges) out of the way. The memory
    family alone of the tables the step erases from, and the change requests' asks, which
    hold none."""
    client = KeptCH(tmp_path, *_setup())

    async def delete_scoped(table: str, *, org: str, scope_where: str, params: Any, ch: Any) -> int:
        where = f"org = {{org:String}} AND {scope_where}"
        (row,) = await ch.query_all(
            f"SELECT count() AS n FROM {table} WHERE {where}", {"org": org, **params}
        )
        await ch.execute(
            f"ALTER TABLE {table} DELETE WHERE {where} SETTINGS mutations_sync = 2",
            {"org": org, **params},
        )
        return int(row["n"])

    family = steps_labels.FAMILIES[0]
    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(steps_labels, "_default_client", lambda: client)
    monkeypatch.setattr(apart_turns, "_default_client", lambda: client)
    monkeypatch.setattr(redaction, "_default_client", lambda: client)
    monkeypatch.setattr(steps_labels, "delete_scoped", delete_scoped)
    monkeypatch.setattr(steps_labels, "APPENDED", ())
    monkeypatch.setattr(steps_labels, "FAMILIES", (family,))
    monkeypatch.setattr(
        steps_labels, "REACH_TABLES", tuple(t for t, _k in (*family.versions, *family.dependents))
    )
    monkeypatch.setattr(steps_labels, "_untitle_threads", AsyncMock(return_value=0))
    monkeypatch.setattr(steps_labels, "reached_documents", AsyncMock(return_value=[]))
    monkeypatch.setattr(steps_labels, "reached_episodes", AsyncMock(return_value=[]))
    monkeypatch.setattr(steps_labels, "reached_drafts", AsyncMock(return_value={}))
    monkeypatch.setattr(steps_labels, "count_outside", AsyncMock(return_value=0))
    monkeypatch.setattr(hold_waits, "record_waits", AsyncMock(return_value=0))
    monkeypatch.setattr(label_reach.index_state, "request_purge", AsyncMock())
    monkeypatch.setattr(redaction.index_state, "request_purge", AsyncMock())
    _reach(monkeypatch, {SHADOW: Reached((REACHED,), ())})
    return client


def _reach(monkeypatch: pytest.MonkeyPatch, reach: dict[str, Reached]) -> None:
    async def label_reached_rows(org: str, names: Any, *, before: int) -> Any:
        return reach

    monkeypatch.setattr(labels, "label_reached_rows", label_reached_rows)


def _row(plan: Any) -> dict[str, Any]:
    return {"detail": json.dumps({"label_reach": plan}), "reference": ""}


async def _step(row: dict[str, Any]) -> int:
    with label_reach.request_scope(row), recorded_scope(datetime(2026, 1, 1, tzinfo=UTC)):
        return await label_reach.erase_label_reached("o", ["r"])


async def _residue(row: dict[str, Any]) -> dict[str, int]:
    with recorded_scope(datetime(2026, 1, 1, tzinfo=UTC)):
        return await label_reach.residue("o", ["r"], row)


async def _left(ch: KeptCH) -> tuple[list[tuple[str, int]], list[int]]:
    """The turns (namespace, number) and the shadow's chunks (index) still stored."""
    turns = await ch.query_all(
        "SELECT namespace, toString(evidence_id) AS e FROM loom.memory_evidence"
        " ORDER BY e, namespace"
    )
    chunks = await ch.query_all("SELECT chunk_index FROM loom.memory_chunks ORDER BY chunk_index")
    return (
        [(r["namespace"], int(r["e"][-12:], 16)) for r in turns],
        [int(r["chunk_index"]) for r in chunks],
    )


@pytest.mark.parametrize("plan", ["org", {SHADOW: [REACHED]}])
async def test_the_step_takes_the_turns_only_the_facts_it_takes_link(ch: KeptCH, plan: Any) -> None:
    await _step(_row(plan))
    turns, chunks = await _left(ch)
    # 1 (k1's alone), 5 (a reached chunk copies it) and 10 (k4, taken whole) go; 2 (k2 of
    # another label), 3 (k2's), 4 (an unlabelled memory of the target), 7 (k3, whose newest
    # version stays), 8 (a chunk the step leaves copies it) and the target's own 6 stay.
    assert turns == _KEPT
    # The reached chunks went, and so did chunk 4, of a key taken whole; the chunks of
    # another label under a key the step leaves stay.
    assert chunks == [2, 3]
    # A rerun finds nothing more, and the census counts nothing.
    await _step(_row(plan))
    assert await _left(ch) == (turns, chunks)
    assert await _residue(_row(plan)) == {}


async def test_a_plan_that_leaves_the_set_leaves_its_turns(ch: KeptCH) -> None:
    await _step(_row({SHADOW: [OTHER]}))
    turns, _chunks = await _left(ch)
    assert turns == sorted(_TURNS, key=lambda t: (t[1], t[0]))


async def test_a_chunk_of_a_set_the_plan_leaves_keeps_the_turn_it_copies(
    ch: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One capture's turns and chunks carry set 9, which the erasure reaches and the plan
    leaves; its fact k7 settled to set 7, which the plan admits, and alone links turns 12
    and 13. Turn 12, which a chunk of set 9 copies, stays with that chunk; turn 13, whose
    chunk is of set 7, goes with it."""
    _reach(monkeypatch, {SHADOW: Reached((REACHED, LEFT), ())})
    await ch.execute(_facts([(SHADOW, "p1", "k7", 11, 1, REACHED)]))
    await ch.execute(_links([(SHADOW, "k7", 11, 12), (SHADOW, "k7", 11, 13)]))
    await ch.execute(_turns([(SHADOW, 12), (SHADOW, 13)]))
    for statement in _chunks([(5, "f", 12, LEFT, "k7"), (6, "g", 13, REACHED, "k7")]):
        await ch.execute(statement)
    row = _row({SHADOW: [REACHED]})
    await _step(row)
    turns, chunks = await _left(ch)
    assert turns == sorted([*_KEPT, (SHADOW, 12)], key=lambda t: (t[1], t[0]))
    assert chunks == [2, 3, 5]
    assert await _residue(row) == {}


async def test_the_census_counts_the_turns_beside_a_reached_fact_stored_after_the_step(
    ch: KeptCH,
) -> None:
    """A capture whose label check ran right before the bump stores its fact and its turn
    after the step read what the name reaches: the census counts the turn with the fact,
    and the step, run again, takes both."""
    row = _row("org")
    await _step(row)
    await ch.execute(_facts([(SHADOW, "p1", "k5", 9, 1, REACHED)]))
    await ch.execute(_links([(SHADOW, "k5", 9, 9)]))
    await ch.execute(_turns([(SHADOW, 9)]))
    residue = await _residue(row)
    assert residue["label_reached:loom.memory_evidence"] == 1
    assert residue["label_reached:loom.memory"] == 1
    await _step(row)
    assert await _residue(row) == {}
    turns, _chunks = await _left(ch)
    assert (SHADOW, 9) not in turns


async def test_a_run_cut_off_before_the_turns_go_leaves_them_to_the_census_and_a_rerun(
    ch: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first delete of the turns fails after chunk 4, which copies turn 10, went: the
    reached chunks, which the step takes after the turns, still name turn 5, which no fact
    links, so the census counts every turn the step should have taken, and a rerun takes
    them."""
    real = redaction.mutate_org
    failed: list[str] = []

    async def mutate_org(orgs: Any, sql: str, **kw: Any) -> Any:
        if sql.startswith("DELETE FROM loom.memory_evidence") and not failed:
            failed.append(sql)
            raise RuntimeError("the delete failed")
        return await real(orgs, sql, **kw)

    monkeypatch.setattr(redaction, "mutate_org", mutate_org)
    row = _row("org")
    with pytest.raises(RuntimeError):
        await _step(row)
    assert (await _left(ch))[1] == [0, 1, 2, 3]
    residue = await _residue(row)
    assert residue["label_reached:loom.memory_evidence"] == 3
    assert residue["label_reached:loom.memory_chunks"] == 2
    await _step(row)
    assert await _left(ch) == (_KEPT, [2, 3])
    assert await _residue(row) == {}


async def test_the_turns_of_many_sessions_are_bound_with_their_sessions(
    ch: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A parameter carries one session here, and the turns the step takes span two: each
    read and delete of the turns binds the sessions of its own slice of them."""
    monkeypatch.setattr(apart_turns, "FIELD_BYTES", 10)
    await ch.execute(_facts([(SHADOW, "p1", "k8", 12, 1, REACHED)], session="s2"))
    await ch.execute(_links([(SHADOW, "k8", 12, 14)]))
    await ch.execute(_turns([(SHADOW, 14)], session="s2"))
    real = redaction.mutate_org
    bound: list[dict[str, Any]] = []

    async def mutate_org(orgs: Any, sql: str, **kw: Any) -> Any:
        if sql.startswith("DELETE FROM loom.memory_evidence"):
            bound.append(kw["params"])
        return await real(orgs, sql, **kw)

    monkeypatch.setattr(redaction, "mutate_org", mutate_org)
    row = _row("org")
    await _step(row)
    assert await _left(ch) == (_KEPT, [2, 3])
    assert sorted(t for p in bound for t in p["turns"]) == [
        ("s1", _id(1)),
        ("s1", _id(5)),
        ("s1", _id(10)),
        ("s2", _id(14)),
    ]
    assert all(p["sessions"] == sorted({s for s, _ in p["turns"]}) for p in bound)
    assert await _residue(row) == {}


async def test_a_link_of_a_memory_clickhouse_does_not_hold_keeps_its_turn(ch: KeptCH) -> None:
    """Memory 10's copy has not reached ClickHouse (under the Postgres authority it is
    published after the commit), but its link to turn 1 has: the turn stays, and the census
    does not count it."""
    await ch.execute(_links([(SHADOW, "k6", 10, 1)]))
    row = _row("org")
    await _step(row)
    turns, _chunks = await _left(ch)
    assert turns == [(SHADOW, 1), *_KEPT]
    assert await _residue(row) == {}


@pytest.mark.parametrize(
    ("namespace", "projection", "status", "memory", "kept"),
    [
        # Memory 2, k2 of another label, stays.
        (SHADOW, projection_failures.BELIEF_SOURCES_APART, "active", 2, True),
        (TARGET, "memory_belief_sources", "active", 2, True),
        (SHADOW, projection_failures.BELIEF_SOURCES_APART, "resolved", 2, False),
        # The retry links memory 1 alone, which the erasure takes: it will link nothing.
        (SHADOW, projection_failures.BELIEF_SOURCES_APART, "active", 1, False),
        # No row holds memory 10, deleted since: the retry gives it up.
        (SHADOW, projection_failures.BELIEF_SOURCES_APART, "active", 10, False),
    ],
)
async def test_a_link_held_for_retry_keeps_its_turn(
    ch: KeptCH, namespace: str, projection: str, status: str, memory: int, *, kept: bool
) -> None:
    """The capture's link of `memory` to turns 1 and 10 failed and waits for its retry,
    which runs once no erasure does, of a row stored apart (recorded under the shadow),
    which links the memory the failure names while it is stored, or of one of the
    capture's own rows (under the target), which links whatever row each of its keys then
    holds: the turns stay while the failure is active and its memory one that stays,
    stored and not taken by the erasure, beside other active failures of the namespace."""
    await ch.execute(_failure(namespace, projection, status, [1], memory))
    await ch.execute(_failure(namespace, projection, status, [10], memory))
    await ch.execute(_failure(namespace, "memory_chunks", "active", [5]))
    row = _row("org")
    await _step(row)
    turns, _chunks = await _left(ch)
    assert ((SHADOW, 1) in turns) is kept and ((SHADOW, 10) in turns) is kept
    assert (SHADOW, 5) not in turns
    assert await _residue(row) == {}


@pytest.mark.parametrize("recorded", [False, True], ids=["no_links", "links"])
async def test_a_link_held_for_retry_keeps_only_the_turns_its_retry_links(
    ch: KeptCH, *, recorded: bool
) -> None:
    """A failed link of memory 2, k2 of another label, which stays, names turns 1 and 10.
    Where its capture recorded that it links memory 2 to turn 1 alone, the retry links
    that turn alone, and turn 10 goes; where it recorded no links, the retry links memory 2
    to both, and both stay. Fails when a turn the retry never links is kept, or one it
    links is taken."""
    projection = projection_failures.BELIEF_SOURCES_APART
    links = [1] if recorded else None
    await ch.execute(_failure(SHADOW, projection, "active", [1, 10], 2, links=links))
    row = _row("org")
    await _step(row)
    turns, _chunks = await _left(ch)
    assert (SHADOW, 1) in turns
    assert ((SHADOW, 10) in turns) is not recorded
    assert await _residue(row) == {}


async def test_a_reached_chunk_names_only_the_turn_its_own_capture_stored(ch: KeptCH) -> None:
    """Another capture of the session chunked the text of chunk 1 at the same place under
    another label: one under another user (turn 11) and one under another agent (turn 12).
    Their turns stay, and neither chunk row, which the step leaves, keeps turn 5, which
    only the reached chunk of its own capture copies; nor does the delete of turn 5's
    chunks take either. The rows share a sort key, so no merge may fold them into one
    before the step reads them."""
    await ch.execute(
        "ALTER TABLE loom.memory_chunks MODIFY SETTING"
        " max_bytes_to_merge_at_max_space_in_pool = 1, max_bytes_to_merge_at_min_space_in_pool = 1"
    )
    await ch.execute(_sources([("a", 1, "b", 11), ("z", 1, "b", 12)]))
    await ch.execute(
        "INSERT INTO loom.memory_evidence (org, namespace, agent, user_id, session_id,"
        f" evidence_id, content) VALUES ('o', '{SHADOW}', 'a', 'p2', 's1', '{_id(11)}', 'said'),"
        f" ('o', '{SHADOW}', 'z', 'p1', 's1', '{_id(12)}', 'said')"
    )
    # An insert apiece: one insert keeps the last of the rows of a sort key it carries.
    for agent, user in (("a", "p2"), ("z", "p1")):
        await ch.execute(
            "INSERT INTO loom.memory_chunks (org, namespace, agent, user_id, session_id,"
            " chunk_index, content_sha256, content, embedding, embedding_model, source_url,"
            f" parent_memory_key, label_set_id) VALUES ('o', '{SHADOW}', '{agent}', '{user}',"
            f" 's1', 1, repeat('b', 64), 'said', {VECTOR}, 'm', 'memory.set_from_messages:s1',"
            f" '', {OTHER})"
        )
    row = _row("org")
    await _step(row)
    turns, _chunks = await _left(ch)
    assert (SHADOW, 11) in turns and (SHADOW, 12) in turns
    assert (SHADOW, 5) not in turns
    chunks = await ch.query_all(
        "SELECT agent, user_id, chunk_index FROM loom.memory_chunks"
        " ORDER BY chunk_index, agent, user_id"
    )
    assert [(r["agent"], r["user_id"], r["chunk_index"]) for r in chunks] == [
        ("a", "p2", 1),
        ("z", "p1", 1),
        ("a", "p1", 2),
        ("a", "p1", 3),
    ]
    assert await _residue(row) == {}


@pytest.mark.parametrize("plan", ["org", {SHADOW: [REACHED], TARGET: [0]}], ids=["org", "scoped"])
@pytest.mark.parametrize("target_first", [True, False])
async def test_a_target_memory_the_erasure_takes_keeps_no_turn_of_the_shadow(
    ch: KeptCH, monkeypatch: pytest.MonkeyPatch, *, target_first: bool, plan: Any
) -> None:
    """t1 of the target carries a removal naming the erased name at its newest version, so
    the erasure takes it too, in the target's own pass: the shadow's pass, which runs first
    whatever order the reach lists them in, reads the keys the target's pass takes, so turn
    4, which only k1 and t1 link, goes, under a plan that admits set 7 of the shadow and the
    target's unlabelled rows alone as under an org-wide one."""
    entry = "r#5:everyone"
    await ch.execute(
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,"
        f" memory_id, version, reach_removed) VALUES ('o', '{TARGET}', 'a', 'p1', 's1', 't1',"
        f" '{_id(5)}', 2, ['{entry}'])"
    )
    reach = [(SHADOW, Reached((REACHED,), ())), (TARGET, Reached((), (entry,)))]
    _reach(monkeypatch, dict(reversed(reach) if target_first else reach))
    row = _row(plan)
    await _step(row)
    turns, _chunks = await _left(ch)
    assert turns == [t for t in _KEPT if t != (SHADOW, 4)]
    assert not await ch.query_all(f"SELECT 1 FROM loom.memory WHERE namespace = '{TARGET}'")
    assert await _residue(row) == {}


@pytest.mark.parametrize("held", [False, True], ids=["linked", "held_for_retry"])
async def test_a_memory_a_key_the_erasure_leaves_holds_too_keeps_its_turns(
    ch: KeptCH, *, held: bool
) -> None:
    """A restore of the namespace into itself under agent b wrote k1 again under b's key,
    with memory 1, its id, and a later write of b moved that key to set 8, which leaves out
    the erased name and admits no reader set 7 does not, so memory 1's links stand (a write
    that reads them wider retires them). The erasure takes a's key k1, but memory 1 stays
    under b's: turn 1, which only k1's link names (a link carries no agent), stays, and so
    does turn 10, which only k4 links, while a link of memory 1 to it waits for its retry.
    The census counts neither."""
    await ch.execute(
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,"
        f" memory_id, version, label_set_id) VALUES ('o', '{SHADOW}', 'b', 'p1', 's1', 'k1',"
        f" '{_id(1)}', 2, {OTHER})"
    )
    if held:
        await ch.execute(
            _failure(SHADOW, projection_failures.BELIEF_SOURCES_APART, "active", [10], 1)
        )
    row = _row("org")
    assert (await _residue(row))["label_reached:loom.memory_evidence"] == (1 if held else 2)
    await _step(row)
    turns, _chunks = await _left(ch)
    kept = [*_KEPT, (SHADOW, 1), *([(SHADOW, 10)] if held else [])]
    assert turns == sorted(kept, key=lambda t: (t[1], t[0]))
    assert await ch.query_all(
        f"SELECT 1 FROM loom.memory WHERE namespace = '{SHADOW}' AND agent = 'b'"
    )
    assert await _residue(row) == {}


async def test_a_target_memory_a_key_the_erasure_leaves_holds_too_keeps_its_turns(
    ch: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same restore wrote t1 of the target under b's key too, with memory 5, and the
    erasure takes a's t1, whose newest version carries a removal naming the erased name:
    memory 5 stays under b's key, so turn 4, which k1 and t1 link, stays. The census
    counts turns 1, 5 and 10."""
    entry = "r#5:everyone"
    await ch.execute(
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,"
        f" memory_id, version, reach_removed) VALUES ('o', '{TARGET}', 'a', 'p1', 's1', 't1',"
        f" '{_id(5)}', 2, ['{entry}'])"
    )
    await ch.execute(
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,"
        f" memory_id, version) VALUES ('o', '{TARGET}', 'b', 'p1', 's1', 't1', '{_id(5)}', 1)"
    )
    _reach(monkeypatch, {SHADOW: Reached((REACHED,), ()), TARGET: Reached((), (entry,))})
    row = _row("org")
    assert (await _residue(row))["label_reached:loom.memory_evidence"] == 3
    query_all = ch.query_all
    shared: list[str] = []

    async def counted(sql: str, params: Any = None, **kw: Any) -> Any:
        if "AS id FROM loom.memory" in sql and "{ids:" not in sql:
            shared.append(str(params["ns"]))
        return await query_all(sql, params, **kw)

    monkeypatch.setattr(ch, "query_all", counted)
    await _step(row)
    # One read of the ids a key the step leaves holds too for each namespace the turns'
    # ids name, with no id bound, however many keys the step takes.
    assert sorted(shared) == [TARGET, SHADOW]
    turns, _chunks = await _left(ch)
    assert turns == _KEPT
    assert await ch.query_all(
        f"SELECT 1 FROM loom.memory WHERE namespace = '{TARGET}' AND agent = 'b'"
    )
    assert await _residue(row) == {}


@pytest.mark.parametrize("linked_again", [False, True], ids=["retired", "linked_again"])
async def test_a_retired_link_keeps_no_turn(ch: KeptCH, *, linked_again: bool) -> None:
    """k2, of set 8, which the erasure leaves, linked turn 5, which a reached chunk copies,
    until a write stored memory 2 under a label that reads its links wider and retired
    that link (a tombstone above it, `apart_turns.retire_links_of`): no reader follows it,
    so turn 5 goes with the chunk, and the census counts it. A capture that linked the turn
    again since keeps it."""
    versions = [("2026-01-01 00:00:00", None), ("2026-01-01 00:00:01", "2026-01-01 00:00:01")]
    if linked_again:
        versions.append(("2026-01-01 00:00:02", None))
    for created, tombstoned in versions:
        # One insert a version, so none collapses into another on insert.
        await ch.execute(
            "INSERT INTO loom.memory_belief_sources (org, namespace, memory_key, memory_id,"
            f" evidence_id, created_at, tombstoned_at) VALUES ('o', '{SHADOW}', 'k2',"
            f" '{_id(2)}', '{_id(5)}', '{created}',"
            f" {'NULL' if tombstoned is None else repr(tombstoned)})"
        )
    row = _row("org")
    counted = (await _residue(row))["label_reached:loom.memory_evidence"]
    assert counted == (2 if linked_again else 3)
    await _step(row)
    turns, chunks = await _left(ch)
    assert turns == sorted(
        [*_KEPT, *([(SHADOW, 5)] if linked_again else [])], key=lambda t: (t[1], t[0])
    )
    assert chunks == [2, 3]
    assert await _residue(row) == {}


class _Unmerged:
    """A client whose read runs in one clickhouse-local process over the kept tables after
    `versions` of k2's link to turn 5, each in a part of its own with merges stopped, on one
    thread, which meets the parts in the order they were written."""

    def __init__(self, path: Path, versions: list[tuple[str, str | None]]) -> None:
        self.path = path
        self.writes = [
            "INSERT INTO loom.memory_belief_sources (org, namespace, memory_key, memory_id,"
            f" evidence_id, created_at, tombstoned_at) VALUES ('o', '{SHADOW}', 'k2',"
            f" '{_id(2)}', '{_id(5)}', '{created}',"
            f" {'NULL' if tombstoned is None else repr(tombstoned)})"
            for created, tombstoned in versions
        ]

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **_: Any) -> Any:
        stop = "SYSTEM STOP MERGES loom.memory_belief_sources"
        return run([stop, *self.writes], sql, params, path=self.path, settings={"max_threads": 1})


# The link as first written, and the second its tombstone is dated.
_LINKED, _TIE = ("2026-01-01 00:00:00", None), "2026-01-01 00:00:01"


@pytest.mark.parametrize(
    ("versions", "taken"),
    [
        ([_LINKED, (_TIE, _TIE)], True),
        ([_LINKED, (_TIE, None), (_TIE, _TIE)], False),
        ([_LINKED, (_TIE, _TIE), (_TIE, None)], False),
    ],
    ids=["retired", "tombstone_last", "live_last"],
)
async def test_a_link_written_again_in_its_retirement_second_keeps_its_turn(
    ch: KeptCH, versions: list[tuple[str, str | None]], *, taken: bool
) -> None:
    """k2's link to turn 5, which a reached chunk copies, written again in the second its
    retirement's tombstone is dated (`apart_turns.retire_links_of` dates it a second above
    the link), reads as live before a merge (`link_rows.TIE_TO_LIVE`), whichever of the two
    rows was written last, and so whichever the read meets first, and keeps turn 5, since
    an erased turn cannot come back. Retired alone, the link keeps none."""
    named = await steps_labels.reached_turns(
        "o", SHADOW, (REACHED,), (), None, target=None, ch=cast(Any, _Unmerged(ch.path, versions))
    )
    assert (_id(5) in named) is taken
    assert _id(1) in named


def _postgres(
    monkeypatch: pytest.MonkeyPatch, reach: dict[str, Reached], live: set[tuple[str, int]]
) -> list[str]:
    """The Postgres authority over the ClickHouse copies of `reach`: the heads of the
    memories `live` (namespace, memory id) stay, and every other head the step reaches
    goes. The namespaces whose heads the step deleted, in the order it deleted them."""
    deleted: list[str] = []

    async def delete_pg_reached(org: str, ns: str, _reach: Any) -> int:
        deleted.append(ns)
        return 0

    async def head_keys_by_ids(org: str, ns: str, ids: Any) -> dict[str, set[str]]:
        # The turns are judged on the heads every namespace of the plan keeps.
        assert sorted(deleted) == sorted(reach), deleted
        return {i: {"k"} for i in ids if (ns, i) in {(n, _id(m)) for n, m in live}}

    _reach(monkeypatch, reach)
    monkeypatch.setattr(pg, "enabled", lambda: True)
    # No reached namespace is placed on a content shard.
    monkeypatch.setattr(content_directory, "org_entries", AsyncMock(return_value=[]))
    monkeypatch.setattr(label_reach.pg_steps, "delete_pg_reached", delete_pg_reached)
    monkeypatch.setattr(label_reach.pg_steps, "count_pg_reached", AsyncMock(return_value={}))
    monkeypatch.setattr(projection_failures.pg_repairs, "held_turns", AsyncMock(return_value=[]))
    monkeypatch.setattr(derived_erasure.pg_memory, "head_keys_by_ids", head_keys_by_ids)
    return deleted


@pytest.mark.parametrize(("live", "kept"), [((SHADOW, 1), [(SHADOW, 1)]), ((TARGET, 5), [])])
async def test_under_the_postgres_authority_a_head_that_stays_keeps_the_turns_it_links(
    ch: KeptCH,
    monkeypatch: pytest.MonkeyPatch,
    live: tuple[str, int],
    kept: list[tuple[str, int]],
) -> None:
    """A revision, which keeps the memory id, moved a key's Postgres head off the reach
    before the step, and its copy has not reached ClickHouse, which still holds the reached
    version: the key stays, so the turns its links name stay, whatever the copy says. Memory
    1, k1 of the shadow, keeps turn 1, which only it links; memory 5, t1 of the target,
    whose copy carries a removal entry naming the erased name, keeps turn 4, which k1 links
    too. The step judges the turns once the heads of every namespace of the plan went, so
    a head the same erasure takes keeps none."""
    entry = "r#5:everyone"
    await ch.execute(
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,"
        f" memory_id, version, reach_removed) VALUES ('o', '{TARGET}', 'a', 'p1', 's1', 't1',"
        f" '{_id(5)}', 2, ['{entry}'])"
    )
    reach = {SHADOW: Reached((REACHED,), ()), TARGET: Reached((), (entry,))}
    deleted = _postgres(monkeypatch, reach, {live})
    row = _row("org")
    await _step(row)
    assert deleted == [SHADOW, TARGET]
    turns, _chunks = await _left(ch)
    assert turns == sorted([*_KEPT, *kept], key=lambda t: (t[1], t[0]))
    assert await _residue(row) == {}


@pytest.mark.parametrize("postgres", [False, True], ids=["clickhouse", "postgres"])
@pytest.mark.parametrize("linked", [False, True], ids=["unlinked", "linked"])
async def test_a_shared_row_that_holds_a_kept_versions_id_keeps_only_the_turns_it_links(
    ch: KeptCH, monkeypatch: pytest.MonkeyPatch, *, postgres: bool, linked: bool
) -> None:
    """k1 of the shadow is p1's kept version of a row whose shared version in the target,
    which the erasure leaves, holds the same memory id 1. The shared row keeps turn 1 only
    when its own link names it: the kept version's link, which the erasure takes, does not
    keep it through the shared row's id, under the Postgres authority, whose shared head
    stays, as under ClickHouse."""
    await ch.execute(_facts([(TARGET, "p1", "k1", 1, 1, 0)]))
    if linked:
        await ch.execute(_links([(TARGET, "k1", 1, 1)]))
    if postgres:
        _postgres(monkeypatch, {SHADOW: Reached((REACHED,), ())}, {(TARGET, 1)})
    row = _row("org")
    await _step(row)
    turns, _chunks = await _left(ch)
    assert turns == sorted([*_KEPT, *([(SHADOW, 1)] if linked else [])], key=lambda t: (t[1], t[0]))
    assert await _residue(row) == {}


@pytest.mark.parametrize("postgres", [False, True], ids=["clickhouse", "postgres"])
@pytest.mark.parametrize("stays", [False, True], ids=["alone", "beside_a_memory_that_stays"])
async def test_a_turn_only_a_target_key_the_erasure_takes_links_goes_with_it(
    ch: KeptCH, monkeypatch: pytest.MonkeyPatch, *, postgres: bool, stays: bool
) -> None:
    """t2, a fact the capture stored in the target that carries a removal naming the erased
    name, alone links turn 11, which the capture stored apart in the shadow and no chunk
    copies (its chunk write waits for its retry). The shadow's pass, before the target's
    pass takes t2, takes turn 11, and the census counts it before the step; t1, an
    unlabelled memory of the target, keeps it when it links it too, under the Postgres
    authority as under ClickHouse."""
    entry = "r#5:everyone"
    await ch.execute(
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,"
        f" memory_id, version, reach_removed) VALUES ('o', '{TARGET}', 'a', 'p1', 's1', 't2',"
        f" '{_id(12)}', 1, ['{entry}'])"
    )
    await ch.execute(_links([(TARGET, "t2", 12, 11), *([(TARGET, "t1", 5, 11)] if stays else [])]))
    await ch.execute(_turns([(SHADOW, 11)]))
    reach = {SHADOW: Reached((REACHED,), ()), TARGET: Reached((), (entry,))}
    row = _row("org")
    if postgres:
        _postgres(monkeypatch, reach, {(TARGET, 5)})
    else:
        _reach(monkeypatch, reach)
        before = await _residue(row)
        assert before["label_reached:loom.memory_evidence"] == (3 if stays else 4)
    await _step(row)
    turns, _chunks = await _left(ch)
    kept = [*_KEPT, *([(SHADOW, 11)] if stays else [])]
    assert turns == sorted(kept, key=lambda t: (t[1], t[0]))
    assert await _residue(row) == {}


async def test_a_scoped_plan_leaves_a_turn_only_a_target_key_it_takes_links(
    ch: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The caller administers the target and reads shadow set 7 alone, so the plan admits
    the target's unlabelled rows and set 7 of the shadow. t2 of the target, which carries
    a removal naming the erased name, goes, but turn 11, which only t2 links, stays: it was
    stored apart with a capture whose shadow rows carry another set, which the plan does
    not admit, and the step reads no label of a turn that no chunk copies. The turns set 7
    names go, and the census counts none left."""
    entry = "r#5:everyone"
    await ch.execute(
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,"
        f" memory_id, version, reach_removed) VALUES ('o', '{TARGET}', 'a', 'p1', 's1', 't2',"
        f" '{_id(12)}', 1, ['{entry}'])"
    )
    await ch.execute(_links([(TARGET, "t2", 12, 11)]))
    await ch.execute(_turns([(SHADOW, 11)]))
    _reach(monkeypatch, {SHADOW: Reached((REACHED,), ()), TARGET: Reached((), (entry,))})
    row = _row({SHADOW: [REACHED], TARGET: [0]})
    assert (await _residue(row))["label_reached:loom.memory_evidence"] == 3
    await _step(row)
    turns, _chunks = await _left(ch)
    assert turns == sorted([*_KEPT, (SHADOW, 11)], key=lambda t: (t[1], t[0]))
    assert not await ch.query_all(
        f"SELECT 1 FROM loom.memory WHERE namespace = '{TARGET}' AND memory_key = 't2'"
    )
    assert await _residue(row) == {}


async def test_a_profile_that_joins_with_nulls_still_takes_a_turn_only_a_chunk_names(
    ch: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under a ClickHouse profile that sets `join_use_nulls`, the join of turn 5, which no
    fact links and a reached chunk copies, to the links of the named turns answers NULL
    for it: the census still counts it and the step still takes it."""
    query_all = ch.query_all

    async def with_nulls(sql: str, params: Any = None, *, settings: Any = None, **kw: Any) -> Any:
        return await query_all(
            sql, params, settings={**(settings or {}), "join_use_nulls": 1}, **kw
        )

    monkeypatch.setattr(ch, "query_all", with_nulls)
    row = _row("org")
    assert (await _residue(row))["label_reached:loom.memory_evidence"] == 3
    await _step(row)
    assert await _left(ch) == (_KEPT, [2, 3])
    assert await _residue(row) == {}
