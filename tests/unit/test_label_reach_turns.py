"""An erasure of a label namespace takes the turns a capture stored apart beside the facts
it takes (`label_reach`, `steps_labels.reached_turns`), on clickhouse-local over the
production tables: the evidence rows of a derived shadow that the links of a memory key the
step takes whole name, or that a raw-turn chunk it reaches copies under its own user and
agent, with the chunks that copy them, unless a link of another memory names them, in the
shadow or in its target, or an evidence link held for retry does. Its census counts those
still stored, as the step reads them.

A defect these fail on: a step that takes the facts and their chunks and leaves the turns
(`loom.memory_evidence` carries no label column); a step that takes a turn a fact of
another label, a key whose newest version stays, a memory of the target, a memory whose
copy has not reached ClickHouse, or a link held for retry still names, or a turn of the
target, or of another capture that chunked the same text; a step that takes the facts
before the turns, or the reached chunks before the turns, so a rerun no longer finds them,
or the turns before the chunks that copy them, whose user a person erasure reads from the
turn; a census that misses a turn beside a reached fact stored after the step.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.core import pg
from server.core.naming import shadow_of
from server.erasure.app import hold_waits, label_reach
from server.erasure.store import steps_labels
from server.erasure.store.mutations import recorded_scope
from server.memory.app import labels, projection_failures
from server.memory.app.labels import Reached
from server.memory.store import apart_turns, redaction
from tests.unit.clickhouse_local import CLICKHOUSE, VECTOR, KeptCH, ddl, view

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse is not installed"),
]

TARGET = "eng"
SHADOW = shadow_of(TARGET)
REACHED, OTHER = 7, 8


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
    (SHADOW, "k4", 4, 8),  # k4 goes whole: goes
]
# (chunk index, hash character, turn, label set id) of each raw-turn chunk of the shadow:
# turn 5 no fact links (its link write failed), and a reached chunk copies it; chunk 3, of
# another label, copies turn 8, which goes.
_CHUNKS = [(0, "a", 1, REACHED), (1, "b", 5, REACHED), (2, "c", 3, OTHER), (3, "d", 8, OTHER)]
# The turns of the shadow, and the target's own turn 6.
_TURNS = [(SHADOW, n) for n in (1, 2, 3, 4, 5, 7, 8)] + [(TARGET, 6)]


def _facts(facts: list[tuple[str, str, str, int, int, int]]) -> str:
    rows = ", ".join(
        f"('o', '{ns}', 'a', '{user}', 's1', '{key}', '{_id(mid)}', {version}, {set_id})"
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


def _turns(turns: list[tuple[str, int]]) -> str:
    rows = ", ".join(f"('o', '{ns}', 'a', 'p1', 's1', '{_id(e)}', 'said')" for ns, e in turns)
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


def _failure(namespace: str, projection: str, status: str, turns: list[int]) -> str:
    """A failed evidence link of memory 10, held for retry, naming `turns`."""
    payload = json.dumps({"evidence_ids": [_id(e) for e in turns], "memory_ids": [_id(10)]})
    return (
        "INSERT INTO loom.memory_projection_failures (failure_id, org, namespace, projection,"
        f" payload, status) VALUES (generateUUIDv4(), 'o', '{namespace}', '{projection}',"
        f" '{payload}', '{status}')"
    )


def _setup() -> list[str]:
    chunks = ", ".join(
        f"('o', '{SHADOW}', 'a', 'p1', 's1', {i}, repeat('{sha}', 64), 'said', {VECTOR}, 'm',"
        f" 'memory.set_from_messages:s1', 'k1', {set_id})"
        for i, sha, _e, set_id in _CHUNKS
    )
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
        _facts(_FACTS),
        _links(_LINKS),
        _turns(_TURNS),
        _sources([("a", i, sha, e) for i, sha, e, _set in _CHUNKS]),
        "INSERT INTO loom.memory_chunks (org, namespace, agent, user_id, session_id, chunk_index,"
        " content_sha256, content, embedding, embedding_model, source_url, parent_memory_key,"
        f" label_set_id) VALUES {chunks}",
    ]


@pytest.fixture
def ch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> KeptCH:
    """The tables, the step's ClickHouse reads and deletes on them, and its other legs
    (Postgres, documents, episodes, index purges) out of the way. The memory family alone
    of the tables the step erases from."""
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
    monkeypatch.setattr(projection_failures, "get_client", lambda: client)
    monkeypatch.setattr(steps_labels, "delete_scoped", delete_scoped)
    monkeypatch.setattr(steps_labels, "APPENDED", ())
    monkeypatch.setattr(steps_labels, "FAMILIES", (family,))
    monkeypatch.setattr(
        steps_labels, "REACH_TABLES", tuple(t for t, _k in (*family.versions, *family.dependents))
    )
    monkeypatch.setattr(steps_labels, "_untitle_threads", AsyncMock(return_value=0))
    monkeypatch.setattr(steps_labels, "reached_documents", AsyncMock(return_value=[]))
    monkeypatch.setattr(steps_labels, "reached_episodes", AsyncMock(return_value=[]))
    monkeypatch.setattr(steps_labels, "count_outside", AsyncMock(return_value=0))
    monkeypatch.setattr(hold_waits, "record_waits", AsyncMock(return_value=0))
    monkeypatch.setattr(label_reach.index_state, "request_purge", AsyncMock())
    monkeypatch.setattr(redaction.index_state, "request_purge", AsyncMock())

    async def label_reached_rows(org: str, names: Any, *, before: int) -> Any:
        return {SHADOW: Reached((REACHED,), ())}

    monkeypatch.setattr(labels, "label_reached_rows", label_reached_rows)
    return client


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
    # 1 (k1's alone), 5 (a reached chunk copies it) and 8 (k4, taken whole) go; 2 (k2 of
    # another label), 3 (k2's), 4 (an unlabelled memory of the target), 7 (k3, whose newest
    # version stays) and the target's own 6 stay.
    assert turns == [(SHADOW, 2), (SHADOW, 3), (SHADOW, 4), (TARGET, 6), (SHADOW, 7)]
    # The reached chunks went, and so did the chunk of another label that copies turn 8;
    # the one that copies turn 3 stays.
    assert chunks == [2]
    # A rerun finds nothing more, and the census counts nothing.
    await _step(_row(plan))
    assert await _left(ch) == (turns, chunks)
    assert await _residue(_row(plan)) == {}


async def test_a_plan_that_leaves_the_set_leaves_its_turns(ch: KeptCH) -> None:
    await _step(_row({SHADOW: [OTHER]}))
    turns, _chunks = await _left(ch)
    assert turns == sorted(_TURNS, key=lambda t: (t[1], t[0]))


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
    """The first delete of the turns fails after the chunk of another label that copies
    turn 8 went: the reached chunks, which the step takes after the turns, still name turn
    5, which no fact links, so the census counts every turn the step should have taken, and
    a rerun takes them."""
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
    assert (await _left(ch))[1] == [0, 1, 2]
    residue = await _residue(row)
    assert residue["label_reached:loom.memory_evidence"] == 3
    assert residue["label_reached:loom.memory_chunks"] == 2
    await _step(row)
    turns, chunks = await _left(ch)
    assert turns == [(SHADOW, 2), (SHADOW, 3), (SHADOW, 4), (TARGET, 6), (SHADOW, 7)]
    assert chunks == [2]
    assert await _residue(row) == {}


async def test_a_link_of_a_memory_clickhouse_does_not_hold_keeps_its_turn(ch: KeptCH) -> None:
    """Memory 10's copy has not reached ClickHouse (under the Postgres authority it is
    published after the commit), but its link to turn 1 has: the turn stays, and the census
    does not count it."""
    await ch.execute(_links([(SHADOW, "k6", 10, 1)]))
    row = _row("org")
    await _step(row)
    turns, _chunks = await _left(ch)
    assert turns == [(SHADOW, 1), (SHADOW, 2), (SHADOW, 3), (SHADOW, 4), (TARGET, 6), (SHADOW, 7)]
    assert await _residue(row) == {}


@pytest.mark.parametrize(
    ("namespace", "projection", "status", "kept"),
    [
        (SHADOW, projection_failures.BELIEF_SOURCES_APART, "active", True),
        (TARGET, "memory_belief_sources", "active", True),
        (SHADOW, projection_failures.BELIEF_SOURCES_APART, "resolved", False),
    ],
)
async def test_a_link_held_for_retry_keeps_its_turn(
    ch: KeptCH, namespace: str, projection: str, status: str, *, kept: bool
) -> None:
    """The capture's link of memory 10 to turn 1 failed and waits for its retry, which runs
    once no erasure does, of a row stored apart (recorded under the shadow) or of one of
    the capture's own rows (under the target): the turn stays while the failure is
    active."""
    await ch.execute(_failure(namespace, projection, status, [1]))
    row = _row("org")
    await _step(row)
    turns, _chunks = await _left(ch)
    assert ((SHADOW, 1) in turns) is kept
    assert (SHADOW, 5) not in turns
    assert await _residue(row) == {}


async def test_more_held_links_than_one_read_takes_keep_every_turn(
    ch: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A shadow holding as many failed links as one read takes keeps every turn the step
    names: one it did not read might name any of them."""
    monkeypatch.setattr(projection_failures, "HELD_LINKS_READ", 1)
    await ch.execute(_failure(SHADOW, projection_failures.BELIEF_SOURCES_APART, "active", [3]))
    row = _row("org")
    await _step(row)
    turns, _chunks = await _left(ch)
    assert turns == sorted(_TURNS, key=lambda t: (t[1], t[0]))
    assert await _residue(row) == {}


async def test_a_reached_chunk_names_only_the_turn_its_own_capture_stored(ch: KeptCH) -> None:
    """Another capture of the session chunked the text of chunk 1 at the same place: one
    under another user (turn 11) and one under another agent (turn 12). Their turns stay."""
    await ch.execute(_sources([("a", 1, "b", 11), ("z", 1, "b", 12)]))
    await ch.execute(
        "INSERT INTO loom.memory_evidence (org, namespace, agent, user_id, session_id,"
        f" evidence_id, content) VALUES ('o', '{SHADOW}', 'a', 'p2', 's1', '{_id(11)}', 'said'),"
        f" ('o', '{SHADOW}', 'z', 'p1', 's1', '{_id(12)}', 'said')"
    )
    await _step(_row("org"))
    turns, _chunks = await _left(ch)
    assert (SHADOW, 11) in turns and (SHADOW, 12) in turns
    assert (SHADOW, 5) not in turns


@pytest.mark.parametrize("target_first", [True, False])
async def test_a_target_memory_the_erasure_takes_still_keeps_the_shadows_turn(
    ch: KeptCH, monkeypatch: pytest.MonkeyPatch, *, target_first: bool
) -> None:
    """t1 of the target carries a removal naming the erased name at its newest version, so
    the erasure takes it too, in the target's own pass: its link names turn 4 by an id no
    key the shadow's pass takes holds, so turn 4 stays, whichever namespace goes first. A
    leftover, never a loss: the link reads as one of a memory whose copy has not landed."""
    entry = "r#5:everyone"
    await ch.execute(
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,"
        f" memory_id, version, reach_removed) VALUES ('o', '{TARGET}', 'a', 'p1', 's1', 't1',"
        f" '{_id(5)}', 2, ['{entry}'])"
    )
    reach = [(SHADOW, Reached((REACHED,), ())), (TARGET, Reached((), (entry,)))]

    async def label_reached_rows(org: str, names: Any, *, before: int) -> Any:
        return dict(reversed(reach) if target_first else reach)

    monkeypatch.setattr(labels, "label_reached_rows", label_reached_rows)
    await _step(_row("org"))
    turns, _chunks = await _left(ch)
    assert turns == [(SHADOW, 2), (SHADOW, 3), (SHADOW, 4), (TARGET, 6), (SHADOW, 7)]
    assert not await ch.query_all(f"SELECT 1 FROM loom.memory WHERE namespace = '{TARGET}'")
