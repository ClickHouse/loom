"""The turns a capture stored apart beside a fact it stored apart, as a person erasure of
the fact deletes them (`server.memory.store.apart_turns`), on clickhouse-local over the
production tables: the evidence rows the links of the fact's versions up to the erased head
name, and the chunks that copy one of them, in the shadow the fact is in.

A defect these fail on: another person's turns of the same key in the same shadow, which
their own fact links, deleted with the erased fact's; a turn a later write of the key
links, past the erased head, deleted; a chunk of the target that shares a deleted chunk's
key, or one that copies no linked turn, deleted; a turn a kept fact of the same capture
links alone deleted, or one the erased fact links too kept; a second purge that finds
anything left; an erasure's purge or census that reads another namespace than the row's,
or another bound, or that reads each erased row on its own; a chunk stored apart before
its links, which a failed link write would leave where no erasure finds it, or a repair
that links one capture's chunks to another capture's turns of the shared session; another
person's capture of the same text in the session, whose chunk shares the erased one's key,
deleted with it, before a merge or once the merge kept theirs, or another agent's capture
of it for the same person deleted with it; a chunk stored under the call's user left, and
counted as gone, when the erased fact is kept for a person under another user, or when the
session's erasure deleted the evidence row of its turn first.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.core.naming import shadow_of
from server.erasure.domain.scopes import ERASURE_ACTOR
from server.erasure.store import steps_memory
from server.memory.app import chunk_projection, derived_erasure, labels
from server.memory.app import projection_failures as pf
from server.memory.domain.vector_index import MEMORY_CHUNK_INDEX
from server.memory.store import apart_turns, redaction
from tests.unit.clickhouse_local import (
    CLICKHOUSE,
    VECTOR,
    KeptCH,
    ddl,
    ddl_less_vector_codec,
    view,
)

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse is not installed"),
]

SHADOW = shadow_of("eng")
KEY = (SHADOW, "a", "p1", "s1", "k1")


def _id(n: int) -> str:
    return f"00000000-0000-0000-0000-{n:012x}"


# p1's fact `k1` stored apart (memory id 1), deleted and written again later (memory id 9),
# and p2's fact of the same key in the same shadow (memory id 2).
_FACTS = [(1, "p1", "k1", 1), (9, "p1", "k1", 3), (2, "p2", "k1", 1)]
# The turns each memory id links: the erased fact's 1 and 2, the later write's 5, p2's 3.
_LINKS = [(1, "k1", 1), (1, "k1", 2), (9, "k1", 5), (2, "k1", 3)]
# The chunks of the shadow, each copying one turn, under the user of the capture that
# stored it; turn 4 is the target's, linked by none.
_CHUNKS = [(0, "a", 1, "p1"), (1, "b", 2, "p1"), (0, "c", 3, "p2"), (2, "d", 5, "p1")]
_TURNS = [(SHADOW, 1), (SHADOW, 2), (SHADOW, 3), (SHADOW, 5), ("eng", 4)]
# A kept fact of the erased fact's capture, `k2` (memory id 7): it links the erased fact's
# turn 2 and its own turn 6, which one chunk copies.
_SIBLING = ([(7, "p1", "k2", 1)], [(7, "k2", 2), (7, "k2", 6)], [(3, "e", 6, "p1")], [(SHADOW, 6)])


def _setup(
    facts: list[tuple[int, str, str, int]] = _FACTS,
    links: list[tuple[int, str, int]] = _LINKS,
    copies: list[tuple[int, str, int, str]] = _CHUNKS,
    turns: list[tuple[str, int]] = _TURNS,
) -> list[str]:
    rows = ", ".join(
        f"('o', '{SHADOW}', 'a', '{user}', 's1', '{key}', '{_id(mid)}', {version})"
        for mid, user, key, version in facts
    )
    linked = ", ".join(f"('o', '{SHADOW}', '{k}', '{_id(m)}', '{_id(e)}')" for m, k, e in links)
    # Each turn under the user its capture stored its chunks under.
    user_of = {e: user for _i, _sha, e, user in copies}
    said = ", ".join(
        f"('o', '{ns}', 'a', '{user_of.get(e, '-')}', 's1', '{_id(e)}', 'said')" for ns, e in turns
    )
    sources = ", ".join(
        f"('o', '{SHADOW}', 'a', 's1', {i}, repeat('{sha}', 64), '{_id(e)}')"
        for i, sha, e, _u in copies
    )
    chunks = ", ".join(
        f"('o', '{ns}', 'a', '{user}', 's1', {i}, repeat('{sha}', 64), 'said', {VECTOR}, 'm',"
        " 'memory.set_from_messages:s1')"
        for ns, i, sha, user in [
            *((SHADOW, i, sha, user) for i, sha, _e, user in copies),
            ("eng", 0, "a", "p1"),
        ]
    )
    return [
        "SET enable_quantized_codec = 1",
        ddl("memory"),
        ddl("memory_versions"),
        view("memory_versions_mv"),  # the history every version of a key keeps
        ddl("memory_belief_sources"),
        ddl("memory_evidence"),
        ddl("memory_chunk_sources"),
        ddl("memory_chunks"),
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,"
        f" memory_id, version) VALUES {rows}",
        "INSERT INTO loom.memory_belief_sources (org, namespace, memory_key, memory_id,"
        f" evidence_id) VALUES {linked}",
        "INSERT INTO loom.memory_evidence (org, namespace, agent, user_id, session_id,"
        f" evidence_id, content) VALUES {said}",
        "INSERT INTO loom.memory_chunk_sources (org, namespace, agent, session_id, chunk_index,"
        f" content_sha256, evidence_id) VALUES {sources}",
        "INSERT INTO loom.memory_chunks (org, namespace, agent, user_id, session_id, chunk_index,"
        f" content_sha256, content, embedding, embedding_model, source_url) VALUES {chunks}",
    ]


def _with_sibling() -> list[str]:
    facts, links, copies, turns = _SIBLING
    return _setup(_FACTS + facts, _LINKS + links, _CHUNKS + copies, _TURNS + turns)


async def _left(ch: KeptCH) -> tuple[list[tuple[str, str]], list[tuple[str, int, str]]]:
    """The evidence rows (namespace, id) and chunks (namespace, index, hash's first
    character) still stored."""
    turns = await ch.query_all(
        "SELECT namespace, toString(evidence_id) AS e FROM loom.memory_evidence ORDER BY e"
    )
    chunks = await ch.query_all(
        "SELECT namespace, chunk_index, substring(content_sha256, 1, 1) AS sha"
        " FROM loom.memory_chunks ORDER BY namespace, chunk_index, sha"
    )
    return (
        [(r["namespace"], r["e"]) for r in turns],
        [(r["namespace"], r["chunk_index"], r["sha"]) for r in chunks],
    )


async def test_an_erased_facts_turns_and_their_chunks_go_and_no_other(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    purged = AsyncMock()
    monkeypatch.setattr(redaction.index_state, "request_purge", purged)
    ch = KeptCH(tmp_path, *_setup())
    found = await apart_turns.linked("o", [(KEY, 1)], ch=ch)
    chunks = [("s1", 0, "a" * 64, "a", "p1"), ("s1", 1, "b" * 64, "a", "p1")]
    assert found == {SHADOW: apart_turns.Turns([("s1", _id(1)), ("s1", _id(2))], chunks)}
    counts = await redaction.run_scrubs(apart_turns.scrubs("o", found), apply=True, ch=ch)
    assert counts == {"loom.memory_chunks": 2, "loom.memory_evidence": 2}
    assert purged.await_count == 1  # the chunk index's copies of the deleted chunks
    assert await _left(ch) == (
        [(SHADOW, _id(3)), ("eng", _id(4)), (SHADOW, _id(5))],
        [("eng", 0, "a"), (SHADOW, 0, "c"), (SHADOW, 2, "d")],
    )
    again = apart_turns.scrubs("o", await apart_turns.linked("o", [(KEY, 1)], ch=ch))
    assert await redaction.run_scrubs(again, apply=False, ch=ch) == {
        "loom.memory_chunks": 0,
        "loom.memory_evidence": 0,
    }


async def test_a_fact_whose_links_name_no_turn_has_nothing_to_delete(tmp_path: Path) -> None:
    ch = KeptCH(tmp_path, *_setup())
    found = await apart_turns.linked("o", [((SHADOW, "a", "p1", "s1", "k2"), 1)], ch=ch)
    assert found == {} and apart_turns.scrubs("o", found) == []
    assert await apart_turns.linked("o", [], ch=ch) == {}


async def test_a_turn_a_kept_fact_of_the_capture_links_goes_with_the_erased_fact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(redaction.index_state, "request_purge", AsyncMock())
    ch = KeptCH(tmp_path, *_with_sibling())
    found = await apart_turns.linked("o", [(KEY, 1)], ch=ch)
    await redaction.run_scrubs(apart_turns.scrubs("o", found), apply=True, ch=ch)
    turns, chunks = await _left(ch)
    # Turn 2, which the kept fact links too, and its chunk go; the kept fact's own turn 6
    # and the chunk that copies it stay.
    assert (SHADOW, _id(2)) not in turns and (SHADOW, _id(6)) in turns
    assert (SHADOW, 1, "b") not in chunks and (SHADOW, 3, "e") in chunks
    # The kept fact keeps its links, one of which names no stored turn now.
    sibling = await apart_turns.linked("o", [((SHADOW, "a", "p1", "s1", "k2"), 1)], ch=ch)
    assert sorted(sibling[SHADOW].turns) == [("s1", _id(2)), ("s1", _id(6))]
    assert await redaction.run_scrubs(apart_turns.scrubs("o", sibling), apply=False, ch=ch) == {
        "loom.memory_chunks": 1,
        "loom.memory_evidence": 1,
    }


async def test_the_erasure_purges_what_its_census_counts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ch = KeptCH(tmp_path, *_setup())
    monkeypatch.setattr(redaction.index_state, "request_purge", AsyncMock())
    monkeypatch.setattr(apart_turns, "_default_client", lambda: ch)
    monkeypatch.setattr(redaction, "_default_client", lambda: ch)
    left = {"loom.memory_chunks": 2, "loom.memory_evidence": 2}
    assert await derived_erasure.turns_left("o", [(KEY, 1)]) == left
    assert await derived_erasure.purge_turns("o", [(KEY, 1)]) == 4
    assert await derived_erasure.turns_left("o", [(KEY, 1)]) == {}
    # The later write's turn, linked past the erased head, is still there.
    assert await derived_erasure.turns_left("o", [(KEY, 3)]) == {
        "loom.memory_chunks": 1,
        "loom.memory_evidence": 1,
    }


def _census_on(monkeypatch: pytest.MonkeyPatch, ch: KeptCH) -> None:
    """`derived_erasure`'s purge and its census on `ch`."""
    monkeypatch.setattr(redaction.index_state, "request_purge", AsyncMock())
    monkeypatch.setattr(apart_turns, "_default_client", lambda: ch)
    monkeypatch.setattr(redaction, "_default_client", lambda: ch)


async def test_a_fact_kept_for_a_person_takes_the_chunks_stored_under_the_calls_user(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """p1's fact `k1`, which revised p1's kept row, of a call whose label stored its turn
    under the request's user '-': the turn's evidence row and its chunk are under '-'."""
    ch = KeptCH(tmp_path, *_setup(_FACTS[:1], _LINKS[:1], [(0, "a", 1, "-")], [(SHADOW, 1)]))
    _census_on(monkeypatch, ch)
    left = {"loom.memory_chunks": 1, "loom.memory_evidence": 1}
    assert await derived_erasure.turns_left("o", [(KEY, 1)]) == left
    assert await derived_erasure.purge_turns("o", [(KEY, 1)]) == 2
    assert await derived_erasure.turns_left("o", [(KEY, 1)]) == {}
    assert await _left(ch) == ([], [("eng", 0, "a")])


async def test_a_session_erasure_takes_the_chunks_with_the_evidence_rows_they_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """p1's fact `k1`, kept for p1, of a call that stored its turn and the chunk copying it
    under the request's user '-'. The session's erasure deletes that chunk before the
    turn's evidence row: once the row is gone, p1's erasure would bind the chunk to p1, and
    neither delete nor count it. The chunk of the namespace itself stays."""
    ch = KeptCH(
        tmp_path,
        *_setup(_FACTS[:1], _LINKS[:1], [(0, "a", 1, "-")], [(SHADOW, 1)]),
        ddl("memory_extraction_queue"),
        ddl("memory_user_corrections"),
    )
    _census_on(monkeypatch, ch)
    purged = AsyncMock()
    monkeypatch.setattr(steps_memory.index_state, "request_purge", purged)
    assert await steps_memory.delete_memory_chunks_by_session("o", "eng", "s1", ch=ch) == 1
    # The shadow's chunk index holds copies of the deleted chunk's vector.
    purged.assert_awaited_once_with(MEMORY_CHUNK_INDEX, "o", SHADOW, actor=ERASURE_ACTOR, ch=ch)
    assert await steps_memory.delete_raw_evidence_by_session("o", "eng", "s1", ch=ch) == 1
    assert await _left(ch) == ([], [("eng", 0, "a")])
    assert await derived_erasure.turns_left("o", [(KEY, 1)]) == {}


async def test_the_chunks_of_a_turn_whose_evidence_row_is_gone_go_under_the_facts_user(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A turn of the erased fact whose evidence row is gone while its chunk stays: the
    chunk is bound to the user of the fact that links the turn."""
    ch = KeptCH(tmp_path, *_setup())
    _census_on(monkeypatch, ch)
    await ch.execute(f"DELETE FROM loom.memory_evidence WHERE evidence_id = '{_id(1)}'")
    left = {"loom.memory_chunks": 2, "loom.memory_evidence": 1}
    assert await derived_erasure.turns_left("o", [(KEY, 1)]) == left
    assert await derived_erasure.purge_turns("o", [(KEY, 1)]) == 3
    assert await derived_erasure.turns_left("o", [(KEY, 1)]) == {}


async def test_another_agents_capture_of_the_same_text_keeps_its_chunk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Agent z's capture for p1 in the session chunked the text of chunk 0 at the same
    place, copying its own turn 0x12: p1's erasure of `k1` takes agent a's chunk, which
    copies the erased fact's turn 1, and leaves agent z's. The rows share a sort key, so
    no merge may fold them into one first."""
    ch = KeptCH(
        tmp_path,
        *_setup(),
        "ALTER TABLE loom.memory_chunks MODIFY SETTING"
        " max_bytes_to_merge_at_max_space_in_pool = 1, max_bytes_to_merge_at_min_space_in_pool = 1",
        "INSERT INTO loom.memory_evidence (org, namespace, agent, user_id, session_id,"
        f" evidence_id, content) VALUES ('o', '{SHADOW}', 'z', 'p1', 's1', '{_id(0x12)}', 'said')",
        "INSERT INTO loom.memory_chunk_sources (org, namespace, agent, session_id, chunk_index,"
        f" content_sha256, evidence_id) VALUES ('o', '{SHADOW}', 'z', 's1', 0, repeat('a', 64),"
        f" '{_id(0x12)}')",
        "INSERT INTO loom.memory_chunks (org, namespace, agent, user_id, session_id, chunk_index,"
        " content_sha256, content, embedding, embedding_model, source_url) VALUES"
        f" ('o', '{SHADOW}', 'z', 'p1', 's1', 0, repeat('a', 64), 'said', {VECTOR}, 'm',"
        " 'memory.set_from_messages:s1')",
    )
    _census_on(monkeypatch, ch)
    left = {"loom.memory_chunks": 2, "loom.memory_evidence": 2}
    assert await derived_erasure.turns_left("o", [(KEY, 1)]) == left
    assert await derived_erasure.purge_turns("o", [(KEY, 1)]) == 4
    chunks = await ch.query_all(
        "SELECT agent, user_id, chunk_index FROM loom.memory_chunks"
        f" WHERE namespace = '{SHADOW}' ORDER BY agent, chunk_index"
    )
    assert [(r["agent"], r["user_id"], r["chunk_index"]) for r in chunks] == [
        ("a", "p2", 0),
        ("a", "p1", 2),
        ("z", "p1", 0),
    ]


async def test_a_census_and_a_purge_read_every_erased_row_of_a_page_at_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ch = KeptCH(tmp_path, *_setup())
    statements: list[str] = []
    query_all, execute = ch.query_all, ch.execute

    async def counted(sql: str, *args: Any, **kwargs: Any) -> list[Any]:
        statements.append(sql)
        return await query_all(sql, *args, **kwargs)

    async def executed(sql: str, *args: Any, **kwargs: Any) -> int:
        statements.append(sql)
        return await execute(sql, *args, **kwargs)

    purge = AsyncMock()
    monkeypatch.setattr(ch, "query_all", counted)
    monkeypatch.setattr(ch, "execute", executed)
    monkeypatch.setattr(redaction.index_state, "request_purge", purge)
    monkeypatch.setattr(apart_turns, "_default_client", lambda: ch)
    monkeypatch.setattr(redaction, "_default_client", lambda: ch)
    ends = [(KEY, 1), ((SHADOW, "a", "p2", "s1", "k1"), 1)]
    left = await derived_erasure.turns_left("o", ends)
    assert left == {"loom.memory_chunks": 3, "loom.memory_evidence": 3}
    # The links, the chunks that copy them, and a count of each table.
    assert len(statements) == 4
    statements.clear()
    assert await derived_erasure.purge_turns("o", ends) == 6
    # The same reads and counts, a delete of each table and one chunk index purge request.
    assert len(statements) == 6 and purge.await_count == 1
    assert await derived_erasure.turns_left("o", ends) == {}


# Two attributed captures of one shared session in the shadow, each kept for its person,
# whose facts (`k1` of each user) link their own turn.
P1_TURN, P2_TURN = _id(0xE1), _id(0xE2)
_LABEL = {"label_set_id": 7, "reach_removed": []}


def _said(user: str) -> str:
    return f"what {user} was told about the plan"


def _two_captures(said: Callable[[str], str] = _said) -> list[str]:
    turns = ", ".join(
        f"('o', '{SHADOW}', 'a', '{user}', 's1', 'memory.set_from_messages:s1:-', '{turn}',"
        f" 'user', '{said(user)}')"
        for user, turn in (("p1", P1_TURN), ("p2", P2_TURN))
    )
    facts = ", ".join(
        f"('o', '{SHADOW}', 'a', '{user}', 's1', 'k1', '{_id(n)}', 1)"
        for user, n in (("p1", 1), ("p2", 2))
    )
    links = ", ".join(
        f"('o', '{SHADOW}', 'k1', '{_id(n)}', '{turn}')" for n, turn in ((1, P1_TURN), (2, P2_TURN))
    )
    return [
        "SET enable_quantized_codec = 1",
        ddl("memory"),
        ddl("memory_versions"),
        view("memory_versions_mv"),
        ddl("memory_belief_sources"),
        ddl("memory_evidence"),
        ddl("memory_chunk_sources"),
        ddl_less_vector_codec("memory_chunks"),
        "INSERT INTO loom.memory_evidence (org, namespace, agent, user_id, session_id,"
        f" source_resource_id, evidence_id, role, content) VALUES {turns}",
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,"
        f" memory_id, version) VALUES {facts}",
        "INSERT INTO loom.memory_belief_sources (org, namespace, memory_key, memory_id,"
        f" evidence_id) VALUES {links}",
    ]


class _LinksFail(KeptCH):
    """KeptCH whose first insert of chunk links fails, as a failed flush does."""

    failed = False

    async def insert(self, table: str, rows: list[dict[str, Any]], *a: Any, **kw: Any) -> None:
        if table == "loom.memory_chunk_sources" and not self.failed:
            self.failed = True
            raise RuntimeError("flush failed")
        await super().insert(table, rows, *a, **kw)


def _chunking(monkeypatch: pytest.MonkeyPatch, ch: KeptCH) -> None:
    """`write_memory_chunks`, `derived_erasure`'s purge and its census on `ch`, each chunk
    embedded."""

    async def embedded(_text: Any, _ranges: Any, texts: list[str], _embed: Any) -> list[Any]:
        return [SimpleNamespace(written=True, vector=[0.6, 0.8]) for _ in texts]

    async def stored(client: Any, table: str, rows: Any) -> None:
        await client.insert(table, list(rows))

    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    monkeypatch.setattr("server.embedding.get_embedder", lambda: SimpleNamespace(model_name="m"))
    monkeypatch.setattr(chunk_projection, "embed_chunks_of", embedded)
    monkeypatch.setattr("server.memory.store.refusals.insert_content_rows", stored)
    monkeypatch.setattr(
        "server.memory.store.conflict_resolver.under_erasure", AsyncMock(return_value=False)
    )
    monkeypatch.setattr(redaction.index_state, "request_purge", AsyncMock())
    monkeypatch.setattr(apart_turns, "_default_client", lambda: ch)
    monkeypatch.setattr(redaction, "_default_client", lambda: ch)
    # Each label the chunks carry is current (`tests/unit/test_label_erased_late.py`).
    monkeypatch.setattr(labels, "set_erased_since", AsyncMock(return_value=False))


def _capture(user: str) -> SimpleNamespace:
    return SimpleNamespace(
        org="o", namespace=SHADOW, agent="a", user_id=user, session_id="s1", source_class=None
    )


def _turn(text: str) -> list[dict[str, str]]:
    return [{"role": "user", "content": text}]


async def test_chunks_stored_apart_are_stored_after_their_links_and_repaired_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ch = _LinksFail(tmp_path, *_two_captures())
    _chunking(monkeypatch, ch)
    # p1's link write fails: no chunk of p1's is stored, which no erasure would find.
    with pytest.raises(RuntimeError):
        await chunk_projection.write_memory_chunks(
            _capture("p1"), _turn(_said("p1")), ["k1"], [P1_TURN], label=_LABEL
        )
    assert await ch.query_all("SELECT 1 FROM loom.memory_chunks") == []
    await chunk_projection.write_memory_chunks(
        _capture("p2"), _turn(_said("p2")), ["k1"], [P2_TURN], label=_LABEL
    )
    # The repair of p1's chunks stores them with links to p1's turn alone.
    failure = pf.ProjectionFailureRow(
        failure_id="f1",
        org="o",
        namespace=SHADOW,
        agent="a",
        projection=pf.CHUNKS_APART,
        source_operation="memory.set_from_messages",
        source_resource_id="memory.set_from_messages:s1:-",
        memory_keys=["k1"],
        error_type="RuntimeError",
        error_message="flush failed",
        payload={**_LABEL, "user_id": "p1", "evidence_ids": [P1_TURN]},
    )
    assert (await pf._retry(failure, ch=ch)).resolved
    p2 = (SHADOW, "a", "p2", "s1", "k1")
    each = {"loom.memory_chunks": 1, "loom.memory_evidence": 1}
    assert await derived_erasure.turns_left("o", [(KEY, 1)]) == each
    assert await derived_erasure.turns_left("o", [(p2, 1)]) == each
    # p2's erasure leaves p1's chunk, and p1's takes it.
    assert await derived_erasure.purge_turns("o", [(p2, 1)]) == 2
    rows = await ch.query_all("SELECT user_id, content FROM loom.memory_chunks")
    assert [(r["user_id"], "p1" in r["content"]) for r in rows] == [("p1", True)]
    assert await derived_erasure.purge_turns("o", [(KEY, 1)]) == 2
    assert await ch.query_all("SELECT 1 FROM loom.memory_chunks") == []


@pytest.mark.parametrize("merged", [False, True], ids=["both-rows", "merged"])
async def test_another_persons_capture_of_the_same_text_keeps_its_chunk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, merged: bool
) -> None:
    """p1's capture, kept for p1, and then p2's, under another label, chunk the same text in
    the session: one chunk key, a row each until a merge keeps p2's, the last written."""
    text = "the launch moves to the spring"
    ch = KeptCH(tmp_path, *_two_captures(lambda _user: text))
    _chunking(monkeypatch, ch)
    for user, turn, label in (("p1", P1_TURN, 7), ("p2", P2_TURN, 8)):
        columns = {"label_set_id": label, "reach_removed": []}
        await chunk_projection.write_memory_chunks(
            _capture(user), _turn(text), ["k1"], [turn], label=columns
        )
    if merged:
        await ch.execute("OPTIMIZE TABLE loom.memory_chunks FINAL")
    chunks = "SELECT user_id, label_set_id FROM loom.memory_chunks ORDER BY user_id"
    p2_chunk = [{"user_id": "p2", "label_set_id": 8}]
    p1_chunks = [] if merged else [{"user_id": "p1", "label_set_id": 7}]
    assert await ch.query_all(chunks) == p1_chunks + p2_chunk
    # p1's erasure counts and deletes p1's turn and p1's chunk alone, if the merge left it.
    p1_left = {"loom.memory_evidence": 1} | ({} if merged else {"loom.memory_chunks": 1})
    assert await derived_erasure.turns_left("o", [(KEY, 1)]) == p1_left
    assert await derived_erasure.purge_turns("o", [(KEY, 1)]) == sum(p1_left.values())
    assert await derived_erasure.turns_left("o", [(KEY, 1)]) == {}
    # p2's chunk stays under p2's label, for p2's erasure to take.
    assert await ch.query_all(chunks) == p2_chunk
    p2 = (SHADOW, "a", "p2", "s1", "k1")
    assert await derived_erasure.turns_left("o", [(p2, 1)]) == {
        "loom.memory_chunks": 1,
        "loom.memory_evidence": 1,
    }
