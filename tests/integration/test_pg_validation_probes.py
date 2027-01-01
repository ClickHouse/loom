"""Search validation's reads of the Postgres authority's heads (`pg_memory.live_versions`,
`pg_memory.chunk_heads`): the rows each serves for every filter it applies, and that each
probes the heads one asked key at a time by index, never a scan of the org's heads, under
the custom plan and under the generic one a cached statement may move to."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.core import label_scope, pg
from server.core.label_scope import LabelScope
from server.memory.store import pg_memory
from tests.integration._pg_database import own_connection
from tests.integration._pg_plans import Statement, plan_nodes, record_statements
from tests.integration._stored_memory import seal_as_boot

pytestmark = pytest.mark.asyncio

PAST = "2000-01-01T00:00:00"
SHA_A, SHA_B, SHA_C = "a" * 64, "b" * 64, "c" * 64


# One column of a writer's scope other than the asked one ("o", "n", "a", "u", "s").
OTHER_SCOPES: list[dict[str, Any]] = [
    {"org": "p"},
    {"namespace": "m"},
    {"agent": "b"},
    {"user": "v"},
    {"session": "s2"},
]


@pytest.fixture
async def conn(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Any]:
    async with own_connection() as c:
        monkeypatch.setattr(pg, "fetch", c.fetch)
        yield c


async def _head(
    conn: Any,
    key: str,
    version: int,
    sha: str = SHA_A,
    *,
    org: str = "o",
    namespace: str = "n",
    agent: str = "a",
    user: str = "u",
    session: str = "s",
    memory_id: uuid.UUID | None = None,
    **row: Any,
) -> uuid.UUID:
    memory_id = memory_id or uuid.uuid4()
    await conn.execute(
        "INSERT INTO loom.memory_current (org, namespace, agent, user_id, session_id, "
        "memory_key, memory_id, version, seq, content_sha256, row) "
        "VALUES ($1, $2, $3, $4, $5, $6, $7, $8, nextval('seqs'), $9, $10)",
        org,
        namespace,
        agent,
        user,
        session,
        key,
        memory_id,
        version,
        sha,
        {"memory_type": "semantic", "value": key, **row},
    )
    return memory_id


async def _revision(
    conn: Any,
    memory_id: uuid.UUID,
    key: str,
    version: int,
    sha: str = SHA_A,
    *,
    org: str = "o",
    namespace: str = "n",
    agent: str = "a",
    user: str = "u",
    session: str = "s",
) -> None:
    """A revision in the journal, which `live_versions` reads."""
    await conn.execute(
        f"INSERT INTO loom.memory_journal ({pg_memory.JOURNAL_COLUMNS}) VALUES ($1, $2, "
        "nextval('seqs'), now(), $3, $4, $5, $6, $7, $8, $9, 'human:test', 'user', '', "
        """'{"row": {}, "audit": {}}')""",
        org,
        namespace,
        user,
        agent,
        session,
        key,
        memory_id,
        version,
        sha,
    )


async def _written(
    conn: Any,
    key: str,
    *revisions: tuple[int, str],
    scope: dict[str, Any] | None = None,
    **row: Any,
) -> None:
    """A head of `key` in `scope` at its last revision, with the revisions it was written
    through."""
    version, sha = revisions[-1]
    memory_id = await _head(conn, key, version, sha, **(scope or {}), **row)
    for v, s in revisions:
        await _revision(conn, memory_id, key, v, s, **(scope or {}))


def _doc(key: str, version: int, sha: str = "", memory_type: str = "") -> tuple[Any, ...]:
    return ("n", "a", "u", "s", key, memory_type, version, sha)


async def test_live_versions_serve_a_document_only_while_its_head_shows_it(conn: Any) -> None:
    await _written(conn, "k", (10, SHA_B), (20, SHA_A))
    # a change of tags writes a revision with the same content
    await _written(conn, "tagged", (10, SHA_A), (20, SHA_A))
    await _written(conn, "deleted", (10, SHA_A), tombstoned_at=PAST)
    await _written(conn, "expired", (10, SHA_A), expires_at=PAST)
    await _written(conn, "rejected", (10, SHA_A), status="rejected")
    await _written(conn, "high", (10, SHA_A), sensitivity="high")
    await _written(conn, "scrubbed", (10, SHA_A), redacted_at=PAST)
    # the key written only under another org, namespace, agent, user or session
    for scope in OTHER_SCOPES:
        await _written(conn, "elsewhere", (10, SHA_A), scope=scope)
    # A document is judged by its head's id under its own key alone: the id's revisions
    # under another scope or key (a namespace restored into itself), and an earlier
    # memory's under this key, hold version 20 with the head's content.
    copied = await _head(conn, "copied", 30, SHA_A)
    await _revision(conn, copied, "copied", 10, SHA_C)
    await _revision(conn, copied, "copied", 30, SHA_A)
    for scope in OTHER_SCOPES:
        await _revision(conn, copied, "copied", 20, SHA_A, **scope)
    await _revision(conn, copied, "copy", 20, SHA_A)
    await _revision(conn, uuid.uuid4(), "copied", 20, SHA_A)
    # In a namespace whose floor stands above a document's revision, the journal no
    # longer tells that content.
    aged = await _head(conn, "aged", 30, SHA_A, namespace="aged")
    await _revision(conn, aged, "aged", 15, SHA_B, namespace="aged")
    await conn.execute(
        "INSERT INTO loom.memory_journal_floor (org, namespace, through_seq) "
        "SELECT org, namespace, seq FROM loom.memory_journal WHERE memory_id = $1",
        aged,
    )
    await _revision(conn, aged, "aged", 30, SHA_A, namespace="aged")

    served = [
        _doc("k", 20),
        _doc("k", 25, memory_type="semantic"),  # above the head's version: the head's revision
        _doc("k", 20, SHA_A),
        _doc("tagged", 10),
        _doc("copied", 30),
        ("aged", "a", "u", "s", "aged", "", 20, ""),
    ]
    refused = [
        _doc("k", 15),  # built from the revision before the head's
        _doc("k", 20, SHA_C),  # carries a hash the head does not hold
        _doc("k", 20, memory_type="episodic"),
        _doc("k", 0),  # a leg that read no version
        ("n", "a", "u", "s2", "k", "", 20, ""),  # no head in that session
        _doc("deleted", 10),
        _doc("expired", 10),
        _doc("rejected", 10),
        _doc("high", 10),
        _doc("scrubbed", 10),
        _doc("elsewhere", 10),
        _doc("copied", 25),  # built from the id's revision 10 under this key
        _doc("missing", 10),
    ]
    assert await pg_memory.live_versions("o", served + refused) == (set(served), set())


async def test_live_versions_report_apart_a_key_moved_to_a_head_left_out_under_its_other_name(
    conn: Any,
) -> None:
    """With no principal the condition is the plain filter of "n", which leaves out every
    row of "n~derived". A document whose head under "n" is the deletion a move made is
    reported apart where the key's head under "n~derived" is live, or deleted under a newer
    version, and refused where that head was deleted before the one under "n", or is of
    another session, where the head under "n" is live, or where it is a plain deletion,
    whatever the head under "n~derived" holds."""
    shadow = {"namespace": "n~derived"}
    move = {"tombstoned_at": PAST, "source_trace": "superseded:label"}
    for key in ("moved", "moved_deleted", "deleted_after", "other_session"):
        await _written(conn, key, (10, SHA_A), (30, SHA_A), **move)
    await _head(conn, "moved", 20, SHA_B, **shadow)
    await _head(conn, "moved_deleted", 40, SHA_B, tombstoned_at=PAST, **shadow)
    await _head(conn, "deleted_after", 20, SHA_B, tombstoned_at=PAST, **shadow)
    await _head(conn, "other_session", 20, SHA_B, session="s2", **shadow)
    await _written(conn, "live_here", (10, SHA_A), (30, SHA_B))
    await _head(conn, "live_here", 20, SHA_B, **shadow)
    await _written(conn, "plain_deleted", (10, SHA_A), (20, SHA_A), tombstoned_at=PAST)
    await _head(conn, "plain_deleted", 30, SHA_B, **shadow)
    hidden = [_doc("moved", 10), _doc("moved_deleted", 10)]
    refused = [
        _doc("deleted_after", 10),
        _doc("other_session", 10),
        _doc("live_here", 10),
        _doc("plain_deleted", 10),
    ]
    assert await pg_memory.live_versions("o", hidden + refused) == (set(), set(hidden))


async def test_chunk_heads_report_apart_a_writer_holding_a_head_left_out_under_the_other_name(
    conn: Any,
) -> None:
    """A writer whose key's head under "n" is the deletion a move made and whose head of
    that session under "n~derived", which the plain filter of "n" leaves out, is live, or
    deleted under a newer version than the move's deletion, is reported apart. A head
    there deleted before the move's deletion is not, a plain deletion under "n" is not a
    move's, a head of another session under "n~derived" is not the one a move left, and a
    head under another namespace's shadow, of the same session too, is not the key's."""
    move = {"tombstoned_at": PAST, "source_trace": "superseded:label"}
    shadow, foreign = {"namespace": "n~derived"}, {"namespace": "m~derived"}
    await _head(conn, "k", 3, session="s1", value="one", **move)
    await _head(conn, "k", 2, session="s1", value="two", **shadow)
    await _head(conn, "j", 3, session="s1", value="three")
    await _head(conn, "j", 4, session="s2", value="four", **foreign)
    await _head(conn, "plain", 3, session="s1", value="five", tombstoned_at=PAST)
    await _head(conn, "plain", 4, session="s1", value="six", **shadow)
    await _head(conn, "elsewhere", 3, session="s1", value="seven", **move)
    await _head(conn, "elsewhere", 2, session="s2", value="eight", **shadow)
    await _head(conn, "since", 3, session="s1", value="nine", **move)
    await _head(conn, "since", 5, session="s1", value="ten", tombstoned_at=PAST, **shadow)
    await _head(conn, "before", 3, session="s1", value="eleven", **move)
    await _head(conn, "before", 2, session="s1", value="twelve", tombstoned_at=PAST, **shadow)
    await _head(conn, "other_target", 3, session="s1", value="thirteen", **move)
    await _head(conn, "other_target", 2, session="s1", value="fourteen", **foreign)
    await seal_as_boot(conn)
    writers = {
        key: ("n", "a", "u", key)
        for key in ("k", "j", "plain", "elsewhere", "since", "before", "other_target")
    }
    served, apart = await pg_memory.chunk_heads("o", list(writers.values()))
    assert list(served) == [writers["j"]]
    assert apart == {writers["k"], writers["since"]}


async def test_live_versions_refuse_a_moved_key_whose_head_under_the_other_name_is_read(
    conn: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A caller whose scope reads label set 7 of "n~derived" reads the key's head there,
    so a move's deletion under "n" decides as any deletion it reads: the document is
    refused, not reported apart. A head of another set there is one the scope leaves out."""
    reads_the_set = LabelScope(targets=("n",), shadows={"n~derived": (7,)})
    monkeypatch.setattr(label_scope, "scope", AsyncMock(return_value=reads_the_set))
    move = {"tombstoned_at": PAST, "source_trace": "superseded:label"}
    for key in ("read_there", "left_out_there"):
        await _written(conn, key, (10, SHA_A), (30, SHA_A), **move)
    await _head(conn, "read_there", 20, SHA_B, namespace="n~derived", label_set_id=7)
    await _head(conn, "left_out_there", 20, SHA_B, namespace="n~derived", label_set_id=8)
    read, left_out = _doc("read_there", 10), _doc("left_out_there", 10)
    assert await pg_memory.live_versions("o", [read, left_out]) == (set(), {left_out})


async def test_chunk_heads_read_each_writers_heads_in_every_session(conn: Any) -> None:
    await _head(conn, "k", 1, session="s1", value="one")
    await _head(conn, "k", 2, session="s2", value="two", memory_type="episodic")
    await _head(conn, "k", 3, session="s3", value="gone", tombstoned_at=PAST)
    await _head(conn, "k", 4, session="s4", value="lapsed", expires_at=PAST)
    await _head(conn, "k", 5, session="s5", value="refused", status="rejected")
    await _head(conn, "k", 6, session="s6", value="high", sensitivity="high")
    await _head(conn, "k", 7, session="s7", value="scrubbed", redacted_at=PAST)
    # the key's heads under another org, namespace, agent or user (any session is asked)
    for scope in OTHER_SCOPES:
        if "session" not in scope:
            await _head(conn, "k", 8, value="elsewhere", **scope)
    await _head(conn, "other", 10, value="not asked")
    await seal_as_boot(conn)
    ident, missing = ("n", "a", "u", "k"), ("n", "a", "u", "missing")

    served, apart = await pg_memory.chunk_heads("o", [ident, missing])
    assert list(served) == [ident] and apart == set()
    assert sorted(served[ident]) == [("one", "semantic"), ("two", "episodic")]
    every, apart = await pg_memory.chunk_heads("o", [ident, missing], servable=False)
    assert list(every) == [ident] and apart == set()
    assert sorted(every[ident]) == [
        ("high", "semantic"),
        ("lapsed", "semantic"),
        ("one", "semantic"),
        ("refused", "semantic"),
        ("scrubbed", "semantic"),
        ("two", "episodic"),
    ]


async def _head_reads(conn: Any, statement: Statement, plan: str) -> list[dict[str, Any]]:
    """The plan nodes that read `memory_current` when a sent `statement` runs again under
    `plan`, checked to be index scans, in a plan with a nested loop and no hash or merge
    join."""
    nodes = await plan_nodes(conn, statement, plan)
    assert not [n for n in nodes if n["Node Type"] in ("Hash Join", "Merge Join")], nodes
    assert [n for n in nodes if n["Node Type"] == "Nested Loop"], nodes
    reads = [n for n in nodes if n.get("Relation Name") == "memory_current"]
    assert reads and {n["Node Type"] for n in reads} <= {"Index Scan", "Index Only Scan"}, reads
    return reads


async def _an_org_of_heads(
    conn: Any, monkeypatch: pytest.MonkeyPatch, *, sessions: int = 1
) -> list[Statement]:
    """An org of 20,000 heads in 20 namespaces, each written once, beside two smaller orgs,
    each asked writer of the org (`_ASKED`) holding its key's head in `sessions` sessions;
    the statements the reads then send."""
    for org, count in (("o", 20_000), ("p", 5_000), ("q", 5_000)):
        await conn.execute(
            f"INSERT INTO loom.memory_journal ({pg_memory.JOURNAL_COLUMNS}) "
            "SELECT $1, 'n' || (i % 20), i, now(), 'u' || (i % 100), 'a', 's' || (i % 50), "
            "'k' || i, md5($1 || i)::uuid, i, md5(i::text), 'human:test', 'user', '', "
            """'{"row": {}, "audit": {}}' FROM generate_series(1, $2) AS i""",
            org,
            count,
        )
        await conn.execute(
            "INSERT INTO loom.memory_current (org, namespace, agent, user_id, session_id, "
            "memory_key, memory_id, version, seq, content_sha256, row) "
            "SELECT $1, 'n' || (i % 20), 'a', 'u' || (i % 100), 's' || (i % 50), 'k' || i, "
            "md5($1 || i)::uuid, i, i, md5(i::text), "
            "jsonb_build_object('memory_type', 'semantic', 'value', 'v' || i) "
            "FROM generate_series(1, $2) AS i",
            org,
            count,
        )
    await conn.execute(
        "INSERT INTO loom.memory_current (org, namespace, agent, user_id, session_id, "
        "memory_key, memory_id, version, seq, content_sha256, row) "
        "SELECT 'o', 'n' || (i % 20), 'a', 'u' || (i % 100), 'x' || s, 'k' || i, "
        "md5('o' || i || 'x' || s)::uuid, i, i, md5(i::text), "
        "jsonb_build_object('memory_type', 'semantic', 'value', 'v' || i) "
        "FROM unnest($1::bigint[]) AS i, generate_series(2, $2) AS s",
        _ASKED,
        sessions,
    )
    await seal_as_boot(conn)
    await conn.execute("ANALYZE loom.memory_current")
    await conn.execute("ANALYZE loom.memory_journal")
    return record_statements(conn, monkeypatch)


# A page's worth of hits, spread over the org's namespaces.
_ASKED = [i * 97 % 20_000 + 1 for i in range(60)]


@pytest.mark.parametrize("plan", ["force_custom_plan", "force_generic_plan"])
async def test_live_versions_probe_one_head_per_document(
    conn: Any, plan: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent = await _an_org_of_heads(conn, monkeypatch)
    docs = [
        (f"n{i % 20}", "a", f"u{i % 100}", f"s{i % 50}", f"k{i}", "semantic", i, "") for i in _ASKED
    ]
    assert await pg_memory.live_versions("o", docs) == (set(docs), set())
    (statement,) = sent
    reads = await _head_reads(conn, statement, plan)
    assert sum(n["Actual Rows"] * n["Actual Loops"] for n in reads) == len(docs)


@pytest.mark.parametrize("plan", ["force_custom_plan", "force_generic_plan"])
async def test_chunk_heads_probe_only_the_asked_writers_heads(
    conn: Any, plan: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent = await _an_org_of_heads(conn, monkeypatch)
    idents = [(f"n{i % 20}", "a", f"u{i % 100}", f"k{i}") for i in _ASKED]
    heads, apart = await pg_memory.chunk_heads("o", idents)
    assert len(heads) == len(idents) and apart == set()
    (statement,) = sent
    reads = await _head_reads(conn, statement, plan)
    assert sum(n["Actual Rows"] * n["Actual Loops"] for n in reads) == len(idents)


@pytest.mark.parametrize("plan", ["force_custom_plan", "force_generic_plan"])
async def test_chunk_heads_probe_each_writer_once_for_a_head_left_out(
    conn: Any, plan: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each asked writer holds a head in five sessions: the probe for a head the scope
    leaves out runs once a writer, not once for each of its heads."""
    sent = await _an_org_of_heads(conn, monkeypatch, sessions=5)
    idents = [(f"n{i % 20}", "a", f"u{i % 100}", f"k{i}") for i in _ASKED]
    heads, apart = await pg_memory.chunk_heads("o", idents)
    assert {len(values) for values in heads.values()} == {5} and apart == set()
    (statement,) = sent
    nodes = await plan_nodes(conn, statement, plan)
    probes = [
        child
        for node in nodes
        if node["Node Type"] == "Limit"
        for child in node.get("Plans", [])
        if child.get("Relation Name") == "memory_current"
    ]
    assert len(probes) == 1 and probes[0]["Actual Loops"] == len(idents), probes
