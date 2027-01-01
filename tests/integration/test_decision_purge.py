"""The decision purge on the real schema: a mined decision loses every version and copy,
under every `memory_id` its key held, its edges are written `deleted` only once nothing
of it reads, and the other decision of the document stays. The rows derived from a
decision a provider's terms purge leave every table under each writer's identity, the
promoted row included, and another row of the namespace and a conversation's chunk
naming a derived key stay; the cascade takes them out of every read first, finds them
again through their history across passes, and purges the decision last.

A defect these fail on: a statement of `DECISION_PURGE_TABLES` the table refuses, an id
of an earlier incarnation left in a table, a conflict row left that names a record the
purge deleted, an edge written `deleted` while a row of its key is readable, the
history's mutation sent twice, a purge that reaches another key, a name only the purged
rows held left in the entity alias map (two purges beside each other, two groups of one
call, two writers' rows), and a name another decision holds taken out of it. Under the
Postgres authority also the heads, revisions, their unconfirmed markers and content
keys, and the evidence the purge keeps (the `integration-postgres` job).
"""

from __future__ import annotations

import asyncio
import hashlib
from collections import Counter
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import pytest

from server.core import pg
from server.core.ch import get_client
from server.memory.app import decision_purge
from server.memory.domain.lineage import EXTRACTOR_AGENT
from tests.integration import _lineage as lineage
from tests.integration import _speakers
from tests.integration._deliveries import published
from tests.integration._held_insert import HeldInsert
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

URI = "design/storage.md"
_VECTOR = [1.0] + [0.0] * 3071


@pytest.fixture
async def org(ch_client: Any, monkeypatch: pytest.MonkeyPatch) -> str:
    """A fresh org, with this process's client connected and the fake model chosen."""
    from server.settings import Settings, settings

    await get_client().connect()
    monkeypatch.setattr(settings, "llm_provider", "fake")
    monkeypatch.setattr(Settings, "llm_provider_inferred", lambda self: False)
    return unique_org("dcpurge")


async def _purge(org: str, ns: str, key: str) -> list[int]:
    """`purge_decisions` called until it confirms the key; each call's answer. Between
    calls, an unconfirmed key keeps its edges."""
    answers: list[int] = []
    for _ in range(60):
        answers.append(
            await decision_purge.purge_decisions(
                org,
                [(ns, EXTRACTOR_AGENT, "-", "-", key)],
                cause="retention",
                pass_id="p_dc",
                vectors="now",
            )
        )
        if answers[-1]:
            return answers
        assert {e["state"] for e in await lineage.edges(org, memory_key=key)} == {"live"}
        await asyncio.sleep(0.5)
    raise AssertionError(f"the key never read clean: {answers}")


async def _count(table: str, where: str, params: dict[str, Any]) -> int:
    row = await get_client().query_one(f"SELECT count() AS n FROM {table} WHERE {where}", params)
    return int((row or {}).get("n") or 0)


async def _ids_left(org: str, ns: str, key: str, ids: list[str]) -> dict[str, int]:
    """Rows of the key in every ClickHouse table of the purge that names a memory: by its
    ids where the table holds them, else by the key under the extractor's identity."""
    named = {
        str(r["table"])
        for r in await get_client().query_all(
            "SELECT table FROM system.columns WHERE database = 'loom' AND name = 'memory_id'"
        )
    }
    out = {}
    for table in (
        "memory",
        "memory_versions",
        "memory_embeddings",
        "entity_type_rows",
        "entity_edge_rows",
        "entity_triple_rows",
        "memory_code_links",
    ):
        which = (
            "toString(memory_id) IN {ids:Array(String)}"
            if table in named
            else "agent = {agent:String} AND memory_key = {key:String}"
        )
        n = await _count(
            f"loom.{table}",
            f"org = {{org:String}} AND namespace = {{ns:String}} AND {which}",
            {"org": org, "ns": ns, "ids": ids, "key": key, "agent": EXTRACTOR_AGENT},
        )
        if n:
            out[table] = n
    return out


async def _purge_one_of_two(org: str) -> tuple[str, str, list[int]]:
    """Mine the document's two decisions, purge one and check ClickHouse: no row of the
    purged one, its edge `deleted`, a repeat that sends no second history mutation, the
    other decision live. Answers the purged memory id, the kept one and the markers put
    on the purged one's revisions (`_mark`)."""
    ns = "decisions"
    await lineage.add(org, ns, URI)
    keys = sorted(await lineage.mine(org, ns, URI))
    assert len(keys) == 2
    gone, kept = keys
    rows = await lineage.rows(org, ns)
    gone_id, kept_id = rows[gone]["memory_id"], rows[kept]["memory_id"]
    assert await _ids_left(org, ns, gone, [gone_id])

    marked = await _mark(org, [gone_id])
    answers = await _purge(org, ns, gone)
    assert answers[-1] == 1
    assert await _ids_left(org, ns, gone, [gone_id]) == {}
    (edge,) = await lineage.edges(org, memory_key=gone)
    assert (edge["state"], edge["cause"], edge["source_uri"], edge["quotes"]) == (
        "deleted",
        "retention",
        "",
        "[]",
    )
    # A repeat finds nothing left and sends no second history mutation.
    assert (
        await decision_purge.purge_decisions(
            org,
            [(ns, EXTRACTOR_AGENT, "-", "-", gone)],
            cause="retention",
            pass_id="p",
            vectors="now",
        )
        == 1
    )
    mutations = await _count(
        "system.mutations",
        "database = 'loom' AND table = 'memory_versions' AND position(command, {org:String}) > 0",
        {"org": org},
    )
    assert mutations == 1

    after = await lineage.rows(org, ns)
    assert set(after) == {kept} and after[kept]["memory_id"] == kept_id
    assert {e["state"] for e in await lineage.edges(org, memory_key=kept)} == {"live"}
    return gone_id, kept_id, marked


@pytest.mark.skipif(pg.enabled(), reason="the Postgres authority's case checks this too")
async def test_a_purged_decision_leaves_every_table_and_the_other_stays(org: str) -> None:
    await _purge_one_of_two(org)


@pytest.mark.skipif(not pg.enabled(), reason="the Postgres authority's heads and evidence")
async def test_a_purged_decision_leaves_postgres_and_its_id_stays_as_evidence(org: str) -> None:
    """Under the Postgres authority the purged decision has no head, revision, unconfirmed
    marker or content key left and its id is kept in `loom.erased_memories`; the other
    keeps its head."""
    gone_id, kept_id, marked = await _purge_one_of_two(org)
    assert marked
    assert await _pg_left(org, [gone_id], marked) == {"erased": 1}
    assert (await _pg_left(org, [kept_id]))["heads"] == 1


async def test_a_purged_decision_leaves_no_conflict_row_at_its_key(org: str) -> None:
    """A mined decision the extractor records again with another outcome: the second
    record's write stores a conflict row for each field the two records state otherwise,
    naming both records and no memory id. After the purge `loom.memory_record_conflicts`
    holds no row at the key, under either memory authority. Fails when the purge leaves a
    conflict row that names a record it deleted."""
    ns = "decisions"
    await lineage.add(org, ns, URI)
    await lineage.mine(org, ns, URI)
    key, row = min((await lineage.rows(org, ns)).items())
    citation = str(row["source_resource_id"])
    # The fake model names a decision by its section, so the record lands on the mined key.
    section = citation.rpartition("#")[2]
    outcome = "Readers fetch two pages of rows at a time."
    assert await lineage.record_as_extractor(org, ns, citation, section, outcome) == key
    await lineage.projected(org, ns)
    at_key = (
        "org = {org:String} AND namespace = {ns:String} AND schema_name = 'decision'"
        " AND memory_key = {key:String}"
    )
    params = {"org": org, "ns": ns, "key": key}
    # Counted with no memory id: only the delete by record id reaches such a row.
    no_memory_id = at_key + " AND prior_memory_id IS NULL AND incoming_memory_id IS NULL"
    assert await _count("loom.memory_record_conflicts", no_memory_id, params) > 0
    await _purge(org, ns, key)
    assert await _count("loom.memory_record_conflicts", at_key, params) == 0


@pytest.mark.skipif(not pg.enabled(), reason="the Postgres authority's content delivery rows")
async def test_a_vector_send_held_over_a_purged_key_leaves_no_vector(org: str) -> None:
    """A search document of a decision no delivery owes, held inside its insert when the
    purge starts, holds a content delivery row and none of the refusal stripes the purge's
    forget fence takes. The purge deletes what the send landed before it confirms the
    key."""
    from server.memory.store import inserts, pg_memory, refusals
    from server.memory.store.rows import search_document_row

    ns = "decisions"
    await lineage.add(org, ns, URI)
    gone = sorted(await lineage.mine(org, ns, URI))[0]
    gone_id = (await lineage.rows(org, ns))[gone]["memory_id"]
    async with pg.connection() as conn:
        await published(conn, org)  # the search document follows its write's answer
    key = (org, ns, EXTRACTOR_AGENT, "-", "-", gone)
    head = (await pg_memory.heads_by_keys([key]))[key]
    mined = await get_client().query_one(
        "SELECT embedding_model, embedding FROM loom.memory_embeddings FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} AND memory_key = {key:String}",
        {"org": org, "ns": ns, "key": gone},
    )
    assert mined
    excerpt = f"an excerpt only the held send carries {gone_id}"
    document = search_document_row(
        head,
        embedding_model=mined["embedding_model"],
        embedding=list(mined["embedding"]),
        key_embedding=[],
        key_text="",
        excerpt=excerpt,
    )
    forget = refusals.forget_fence([document])
    stripes = [*forget.names, *(n for group in forget.slots for n in group.slots)]
    held = HeldInsert(get_client(), "loom.memory_embeddings")
    sending = asyncio.create_task(inserts.insert_embedding_rows([document], ch=held))
    purging: asyncio.Task[list[int]] | None = None
    try:
        await asyncio.wait_for(held.entered.wait(), timeout=30)
        async with pg.connection() as conn:
            rows = "SELECT count(*) FROM loom.content_deliveries WHERE org = $1"
            assert await conn.fetchval(rows, org) == 1
            taken = "SELECT count(*) FROM loom.leases WHERE name = ANY($1::text[])"
            assert await conn.fetchval(taken, stripes) == 0
        purging = asyncio.create_task(_purge(org, ns, gone))
        await asyncio.sleep(1)
        held.release.set()
        assert len(await asyncio.wait_for(sending, timeout=30)) == 1
        answers = await asyncio.wait_for(purging, timeout=60)
    finally:
        held.release.set()
        await asyncio.gather(sending, *([purging] if purging else []), return_exceptions=True)
    assert answers[-1] == 1
    assert await _ids_left(org, ns, gone, [gone_id]) == {}
    where = "org = {org:String} AND content_excerpt = {excerpt:String}"
    assert await _count("loom.memory_embeddings", where, {"org": org, "excerpt": excerpt}) == 0
    async with pg.connection() as conn:
        assert (
            await conn.fetchval("SELECT count(*) FROM loom.content_deliveries WHERE org = $1", org)
            == 0
        )


async def test_a_purged_decision_takes_the_names_only_it_held_out_of_the_alias_map(
    org: str,
) -> None:
    """Ana's decision and Ben's both name Acme, and the namespace holds nothing else.
    Purging Ana's leaves in the alias map, its blocking keys and the degree rows, every
    version, only names Ben's rows hold, and each table keeps every one of them it held."""
    ns = "decisions"
    ana, _ = await _speakers.mined(
        org,
        ns,
        ns,
        URI,
        scenario="export date",
        speaker="Ana Ruiz",
        words="We ship the Acme export on Friday.",
        turn_id=1,
    )
    ben, _ = await _speakers.mined(
        org,
        ns,
        ns,
        URI,
        scenario="demo date",
        speaker="Ben Ortiz",
        words="The Acme demo moves to Monday.",
        turn_id=2,
    )
    await lineage.reached(org, ns, "ruiz")
    bens = await lineage.projected_names(org, ns, ben, "ortiz")
    assert "acme" in bens and not {"ruiz", "friday"} & bens
    before = await lineage.alias_names(org, ns)
    assert all({"ruiz", "friday", "acme"} <= held for held in before.values()), before

    assert (await _purge(org, ns, ana))[-1] == 1
    after = await lineage.alias_names(org, ns)
    assert after == {table: held & bens for table, held in before.items()}


async def _two_decisions_naming_zephyr(org: str, ns: str) -> tuple[str, str]:
    """Two of Ana's decisions that name Zephyr, which no other row of the namespace holds,
    once the name reaches every alias table: their keys."""
    keys = [
        (
            await _speakers.mined(
                org,
                ns,
                ns,
                URI,
                scenario=scenario,
                speaker="Ana Ruiz",
                words=words,
                turn_id=turn,
            )
        )[0]
        for turn, scenario, words in (
            (1, "export date", "Zephyr ships the export on Friday."),
            (2, "demo date", "The Zephyr demo moves to Monday."),
        )
    ]
    await lineage.reached(org, ns, "zephyr")
    return keys[0], keys[1]


async def test_a_name_two_purges_beside_each_other_held_goes_after_their_deletes(
    org: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two purges take one of the two decisions each, the second whole between the first's
    prune and its fence, so each prune before a fence sees the other's rows and keeps the
    names. The first's prune after its deletes takes every name out."""
    ns = "decisions"
    first, second = await _two_decisions_naming_zephyr(org, ns)
    fenced = decision_purge._fenced

    async def second_purge_first(*args: Any, **kw: Any) -> bool:
        monkeypatch.setattr(decision_purge, "_fenced", fenced)
        assert (await _purge(org, ns, second))[-1] == 1
        assert all("zephyr" in held for held in (await lineage.alias_names(org, ns)).values())
        return await fenced(*args, **kw)

    monkeypatch.setattr(decision_purge, "_fenced", second_purge_first)
    assert (await _purge(org, ns, first))[-1] == 1
    assert not any((after := await lineage.alias_names(org, ns)).values()), after


async def test_a_name_two_groups_held_goes_while_the_first_groups_link_rows_wait(
    org: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One call purges the two decisions a group each, their link rows' mutations held
    back. The first group's prunes keep the names the second's rows hold; the second's
    takes them out, since a link row whose memory row is gone holds no name."""
    ns = "decisions"
    first, second = await _two_decisions_naming_zephyr(org, ns)
    first_id = str((await lineage.rows(org, ns))[first]["memory_id"])

    async def held_back(*args: Any, **kw: Any) -> None:
        return None

    monkeypatch.setattr(decision_purge.store, "GROUP_KEYS", 1)
    monkeypatch.setattr(decision_purge.store, "send_mutations", held_back)
    keys = [(ns, EXTRACTOR_AGENT, "-", "-", key) for key in (first, second)]
    await decision_purge.purge_decisions(org, keys, cause="retention", pass_id="p", vectors="now")
    assert await _count(
        "loom.entity_edge_rows",
        "org = {org:String} AND namespace = {ns:String} AND toString(memory_id) = {id:String}",
        {"org": org, "ns": ns, "id": first_id},
    )
    assert not any((after := await lineage.alias_names(org, ns)).values()), after


async def test_a_name_two_writers_derived_rows_held_goes_with_both(org: str) -> None:
    """agent-x's and agent-y's rows at one key both name Zephyr, which no other row holds.
    The derived purge takes them a group a writer, and sends the mutations once both ran:
    the second group's prune holds the first's link rows, whose memory row is gone, no
    holder, whatever their writer."""
    from server.memory.api.models_crud import MemorySetInput
    from server.memory.app.write import handle_memory_set

    ns = "derived"
    with lineage.as_person(org, [ns], "ana@example.com"):
        for agent in ("agent-x", "agent-y"):
            await handle_memory_set(
                MemorySetInput(
                    org=org,
                    namespace=ns,
                    agent=agent,
                    memory_key="note:z",
                    value="Zephyr ships the export on Friday.",
                    entities=["Zephyr", "Friday"],
                )
            )
    await lineage.projected(org, ns)
    await lineage.reached(org, ns, "zephyr")
    left = set(await decision_purge.derived_identities(org, ns, ["note:z"]))
    assert {row[2] for row in left} == {"agent-x", "agent-y"}
    await decision_purge.purge_derived(
        org,
        ns,
        sorted(left),
        kept=[],
        cause="rolling_expired",
        pass_id="p",
        due_by=datetime.now(UTC),
    )
    # Both groups ran: no memory row is left, and the confirmation waits for the mutations.
    scope = {"org": org, "ns": ns}
    assert not await _count("loom.memory", "org = {org:String} AND namespace = {ns:String}", scope)
    assert not any((after := await lineage.alias_names(org, ns)).values()), after


async def _purge_both_incarnations(org: str) -> tuple[list[str], list[int]]:
    """A key deleted and written again holds two memory ids; the purge reads both from
    the history and deletes the ClickHouse rows of both. Answers the two ids and the
    markers put on their revisions (`_mark`)."""
    ns = "decisions"
    await lineage.add(org, ns, URI)
    await lineage.mine(org, ns, URI)
    first = await lineage.rows(org, ns)
    key = sorted(first)[0]
    first_id = first[key]["memory_id"]
    await _tombstone(org, ns, key)
    await _write_again(org, ns, key)
    second_id = (await lineage.rows(org, ns))[key]["memory_id"]
    assert second_id != first_id

    ids = [first_id, second_id]
    marked = await _mark(org, ids)
    await _purge(org, ns, key)
    assert await _ids_left(org, ns, key, ids) == {}
    return ids, marked


@pytest.mark.skipif(pg.enabled(), reason="the Postgres authority's case checks this too")
async def test_every_incarnation_of_a_key_is_purged(org: str) -> None:
    await _purge_both_incarnations(org)


@pytest.mark.skipif(not pg.enabled(), reason="the Postgres authority's heads and evidence")
async def test_every_incarnation_of_a_key_leaves_postgres(org: str) -> None:
    """Under the Postgres authority neither id keeps a head, revision, unconfirmed marker
    or content key, and both are kept in `loom.erased_memories`."""
    ids, marked = await _purge_both_incarnations(org)
    assert marked
    assert await _pg_left(org, ids, marked) == {"erased": 2}


async def _write_again(org: str, ns: str, key: str) -> None:
    """The extractor's write of `key` over its tombstoned head: a new memory id."""
    from server.knowledge.domain.sources import SYNC_WORKER_ACTOR
    from server.memory.api.models_crud import MemorySetInput
    from server.memory.app.write import handle_memory_set
    from server.memory.domain.provenance import pipeline_actor

    with pipeline_actor(SYNC_WORKER_ACTOR):
        await handle_memory_set(
            MemorySetInput(
                org=org,
                namespace=ns,
                agent=EXTRACTOR_AGENT,
                memory_key=key,
                memory_type="decision",
                value="Readers fetch two pages of rows at a time.",
                source_class="derived",
            )
        )
    await lineage.projected(org, ns)


async def _tombstone(org: str, ns: str, key: str) -> None:
    """The extractor's row of `key` tombstoned through `memory.delete`, as a person's
    delete leaves it: the next mining draws a new id."""
    from server.memory.api.models_crud import MemoryDeleteInput
    from server.memory.app.handlers import handle_memory_delete

    with lineage.as_person(org, [ns], "ana@example.com"):
        await handle_memory_delete(
            MemoryDeleteInput(org=org, namespace=ns, agent=EXTRACTOR_AGENT, memory_key=key)
        )
    await lineage.projected(org, ns)


async def _mark(org: str, ids: list[str]) -> list[int]:
    """Under the Postgres authority, the unconfirmed marker a clear on a replicated
    ClickHouse leaves on each revision of the ids (`pg_memory._mark_sql`): the markers'
    ids. On one server Loom writes no marker and neither sweeps nor waits on one, so these
    stay until a delete. Under ClickHouse none."""
    if not pg.enabled():
        return []
    from server.memory.store import pg_memory

    revisions = await pg.fetch(
        "SELECT namespace, seq, committed_at, actor FROM loom.memory_journal WHERE org = $1"
        " AND memory_id = ANY($2::uuid[])",
        org,
        [UUID(i) for i in ids],
    )
    n = len(revisions)
    markers = await pg.fetch(
        f"{pg_memory._mark_sql()} RETURNING id",
        [org] * n,
        [r["namespace"] for r in revisions],
        [r["seq"] for r in revisions],
        [r["committed_at"] for r in revisions],
        [pg_memory.MEMORY_ROW] * n,
        [""] * n,
        [r["actor"] for r in revisions],
    )
    return [int(m["id"]) for m in markers]


async def _pg_left(org: str, ids: list[str], marked: Sequence[int] = ()) -> dict[str, int]:
    """Under the Postgres authority: heads, revisions (journal rows) and content keys of the
    ids, the `marked` unconfirmed markers left (`_mark`), and how many of the ids the purge
    kept as evidence."""
    async with pg.connection() as conn:
        out = {
            "heads": await conn.fetchval(
                "SELECT count(*) FROM loom.memory_current WHERE org = $1"
                " AND memory_id = ANY($2::uuid[])",
                org,
                [UUID(i) for i in ids],
            ),
            "revisions": await conn.fetchval(
                "SELECT count(*) FROM loom.memory_journal"
                " WHERE org = $1 AND memory_id = ANY($2::uuid[])",
                org,
                [UUID(i) for i in ids],
            ),
            "keys": await conn.fetchval(
                "SELECT count(*) FROM loom.content_keys WHERE org = $1"
                " AND key_id = ANY($2::uuid[])",
                org,
                [UUID(i) for i in ids],
            ),
            "markers": await conn.fetchval(
                "SELECT count(*) FROM loom.memory_unconfirmed WHERE org = $1"
                " AND id = ANY($2::bigint[])",
                org,
                list(marked),
            ),
            "erased": await conn.fetchval(
                "SELECT count(DISTINCT memory_id) FROM loom.erased_memories WHERE org = $1"
                " AND memory_id = ANY($2::uuid[])",
                org,
                [UUID(i) for i in ids],
            ),
        }
    return {k: int(v) for k, v in out.items() if v}


DERIVED_KEYS = ["note:p", "note:x", "note:s"]


async def _write_derived(org: str, ns: str) -> None:
    """A person's row, an agent's row promoted to a third key, and another agent row."""
    from server.memory.api.models_crud import MemorySetInput
    from server.memory.api.models_lifecycle import MemoryPromoteInput
    from server.memory.app.promote import handle_memory_promote
    from server.memory.app.write import handle_memory_set

    agent = {"org": org, "namespace": ns, "agent": "agent-x"}
    with lineage.as_person(org, [ns], "ana@example.com", user_id="u1"):
        await handle_memory_set(
            MemorySetInput(
                **agent,
                user_id="u1",
                session_id="s1",
                memory_key="note:p",
                value="Readers fetch two pages of rows at a time.",
            )
        )
    with lineage.as_person(org, [ns], "ana@example.com"):
        for key, value in (
            ("note:x", "A page holds fifty rows."),
            ("note:kept", "Writers batch their rows by key."),
        ):
            await handle_memory_set(MemorySetInput(**agent, memory_key=key, value=value))
        await handle_memory_promote(
            MemoryPromoteInput(**agent, memory_key="note:x", target_key="note:s")
        )
    await lineage.projected(org, ns)


async def _derived_left(org: str, ns: str, keys: list[str]) -> dict[str, int]:
    """Rows at `keys` in every ClickHouse table of `DERIVED_PURGE_TABLES` keyed by
    `memory_key` (a long value's chunks by `parent_memory_key`)."""
    from server.memory.store.decision_purge import DERIVED_PURGE_TABLES

    column = {
        str(r["table"]): "memory_key" if "memory_key" in r["names"] else "parent_memory_key"
        for r in await get_client().query_all(
            "SELECT table, groupArray(name) AS names FROM system.columns"
            " WHERE database = 'loom' AND name IN ('memory_key', 'parent_memory_key')"
            " GROUP BY table"
        )
    }
    out: dict[str, int] = {}
    for table in sorted(DERIVED_PURGE_TABLES):
        name = table.removeprefix("loom.")
        if table.startswith("pg:") or name not in column:
            continue
        n = await _count(
            table,
            f"org = {{org:String}} AND namespace = {{ns:String}}"
            f" AND {column[name]} IN {{keys:Array(String)}}",
            {"org": org, "ns": ns, "keys": keys},
        )
        if n:
            out[table] = n
    return out


async def _pg_heads_left(org: str, ns: str, keys: list[str]) -> dict[str, int]:
    """Under the Postgres authority, the memory and shared heads at `keys`."""
    out: dict[str, int] = {}
    for table in ("memory_current", "shared_current"):
        n = await pg.fetchval(
            f"SELECT count(*) FROM loom.{table} WHERE org = $1 AND namespace = $2"
            " AND memory_key = ANY($3::text[])",
            org,
            ns,
            keys,
        )
        if n:
            out[f"pg:loom.{table}"] = int(n)
    return out


async def _write_key_rows(org: str, ns: str) -> tuple[str, str]:
    """What names the person's derived row or its key beside it: a kind suggestion of the
    row with its rejection, one of the same writer's session about `note:kept`, a
    correction of the row, at `note:p` and `note:x` a learning candidate and a procedure
    run of the derived row's agent and session, and at `note:p` a run of another agent's.
    Answers the two suggestions' fingerprints."""
    from uuid import uuid4

    from server.memory.store import link_suggestions
    from server.memory.store.rows import next_version
    from tests.integration._suggestions import pending, read_back

    now = datetime.now(UTC)
    rows = await read_back(org, ns, ["note:p", "note:kept"])
    writer = {"agent": "agent-x", "user_id": "u1", "session_id": "s1"}
    derived = {**pending(rows["note:p"], at=now, kind="decision"), **writer}
    kept = {**pending(rows["note:kept"], at=now, kind="decision"), **writer}
    await link_suggestions.put_suggestions([derived, kept])
    await link_suggestions.put_rejections([link_suggestions.rejection_row(derived, now=now)])
    client = get_client()
    await client.insert(
        "loom.memory_user_corrections",
        [
            {
                "org": org,
                "namespace": ns,
                **writer,
                "kind": "correction",
                "author": "ana@example.com",
                "event_id": "e-1",
                "observed_at": now,
                "memory_key": "note:p",
                "claim": "Readers fetch one page at a time.",
                "version": next_version(),
            }
        ],
    )
    runs = [("note:p", "agent-x", "s1"), ("note:x", "agent-x", "-"), ("note:p", "agent-y", "-")]
    await client.insert(
        "loom.procedure_runs",
        [
            {"org": org, "namespace": ns, "memory_key": k, "agent": a, "session_id": s, "ok": True}
            for k, a, s in runs
        ],
    )
    for key in ("note:p", "note:x"):
        await client.insert(
            "loom.learnings_queue",
            [
                {
                    "candidate_id": uuid4(),
                    "org": org,
                    "namespace": ns,
                    "memory_key": key,
                    "memory_type": "semantic",
                    "proposed_value": f"What {key} says, as a team fact.",
                    "supporter_count": 1,
                    "confidence_avg": 0.5,
                    "supporters": ["agent-x"],
                    "status": "pending",
                    "version": next_version(),
                }
            ],
        )
    return derived["fingerprint"], kept["fingerprint"]


async def _prints_left(org: str, prints: list[str]) -> dict[str, int]:
    """Rows of the suggestions `prints` in the suggestion and rejection tables, every
    version."""
    out: dict[str, int] = {}
    for table in ("loom.memory_suggestions", "loom.memory_suggestion_rejections"):
        n = await _count(
            table,
            "org = {org:String} AND toString(fingerprint) IN {prints:Array(String)}",
            {"org": org, "prints": prints},
        )
        if n:
            out[table] = n
    return out


async def _conversation_chunk(org: str, ns: str, parent: str) -> str:
    """A conversation's chunk that names `parent` as its parent key, under the person's
    identity and a session of its own; its content."""
    content = f"a conversation turn about {parent}"
    await get_client().insert(
        "loom.memory_chunks",
        [
            {
                "org": org,
                "namespace": ns,
                "agent": "agent-x",
                "user_id": "u1",
                "session_id": "conversation-1",
                "chunk_index": 0,
                "content_sha256": hashlib.sha256(content.encode()).hexdigest(),
                "content": content,
                "parent_memory_key": parent,
                "embedding_model": "fixture-model",
                "embedding_dim": len(_VECTOR),
                "embedding": _VECTOR,
            }
        ],
    )
    return content


async def _chunk_left(org: str, content: str) -> int:
    return await _count(
        "loom.memory_chunks",
        "org = {org:String} AND content = {c:String}",
        {"org": org, "c": content},
    )


async def _purge_derived_rows(org: str) -> str:
    """Every identity at the derived keys is found, the promoted row's included, and
    purged until each reads clean; nothing of them is left in ClickHouse, with the
    suggestion of the person's row and its rejection, its correction, its procedure runs,
    and a key's learning candidates where the key is taken whole. A key where another row
    is kept keeps its candidates and the kept row's runs, and the namespace's other row,
    another suggestion of the person's session and a conversation's chunk naming a derived
    key stay. Answers the namespace."""
    from server.memory.domain.search_types import SHARED_AGENT

    ns = "derived"
    await _write_derived(org, ns)
    derived_print, kept_print = await _write_key_rows(org, ns)
    chunk = await _conversation_chunk(org, ns, "note:p")
    found = await decision_purge.derived_identities(org, ns, DERIVED_KEYS)
    assert set(found) == {
        (org, ns, "agent-x", "u1", "s1", "note:p"),
        (org, ns, "agent-x", "-", "-", "note:x"),
        (org, ns, SHARED_AGENT, "-", "-", "note:s"),
    }
    assert await _derived_left(org, ns, DERIVED_KEYS)
    assert await _prints_left(org, [derived_print]) == {
        "loom.memory_suggestions": 1,
        "loom.memory_suggestion_rejections": 1,
    }
    # Another writer's row at note:p, as the caller keeps it: that key is not taken whole.
    kept = [(org, ns, "agent-y", "-", "-", "note:p")]
    left = set(found)
    # Once, before the per-name purges, as the cascade runs it: what names no writer at the
    # keys taken whole, and the suggestions of these rows.
    await decision_purge.purge_key_derived(org, ns, sorted(left), kept=kept)
    for _ in range(60):
        purged = await decision_purge.purge_derived(
            org,
            ns,
            sorted(left),
            kept=kept,
            cause="rolling_expired",
            pass_id="p_dd",
            due_by=datetime.now(UTC),
        )
        left -= purged.confirmed
        if not left:
            break
        await asyncio.sleep(0.5)
    assert not left
    assert await _derived_left(org, ns, ["note:x", "note:s"]) == {}
    assert await _derived_left(org, ns, ["note:p"]) == {
        "loom.learnings_queue": 1,
        "loom.memory_chunks": 1,
        "loom.procedure_runs": 1,
    }
    assert await _chunk_left(org, chunk) == 1
    assert await _prints_left(org, [derived_print]) == {}
    assert await _prints_left(org, [kept_print]) == {"loom.memory_suggestions": 1}
    assert await decision_purge.derived_identities(org, ns, DERIVED_KEYS) == {}
    # The other row itself: a suggestion about it is counted at its key too.
    assert "loom.memory" in await _derived_left(org, ns, ["note:kept"])
    return ns


@pytest.mark.skipif(pg.enabled(), reason="the Postgres authority's case checks this too")
async def test_the_rows_derived_from_a_decision_leave_every_table(org: str) -> None:
    await _purge_derived_rows(org)


@pytest.mark.skipif(not pg.enabled(), reason="the Postgres authority's heads")
async def test_the_rows_derived_from_a_decision_leave_postgres(org: str) -> None:
    """Under the Postgres authority no memory or shared head is left at a derived key,
    and the namespace's other row keeps its head."""
    ns = await _purge_derived_rows(org)
    assert await _pg_heads_left(org, ns, DERIVED_KEYS) == {}
    assert await _pg_heads_left(org, ns, ["note:kept"]) == {"pg:loom.memory_current": 1}


async def _link(org: str, ns: str, from_keys: Sequence[str], to_key: str) -> None:
    """A person declares each of `from_keys` derived from `to_key`."""
    from server.memory.api.models_graph import MemoryLinkInput
    from server.memory.app.ops import handle_memory_link

    with lineage.as_person(org, [ns], "ana@example.com"):
        for from_key in from_keys:
            await handle_memory_link(
                MemoryLinkInput(
                    org=org,
                    namespace=ns,
                    from_key=from_key,
                    to_key=to_key,
                    relation="derived_from",
                )
            )


async def _readable(org: str, ns: str, identities: Sequence[Any]) -> list[Any]:
    """Of `identities`, the rows whose head still reads live: a memory head or a promoted
    row."""
    from server.memory.store import memory_rows_by_identity_keys
    from server.memory.store import shared as shared_repo
    from server.memory.store.decision_purge import SHARED

    own = [i for i in identities if i[2:5] != SHARED]
    heads = await memory_rows_by_identity_keys(own, sequential=True, include_tombstoned=True)
    live = [i for i, head in heads.items() if head.tombstoned_at is None]
    for i in identities:
        if i[2:5] == SHARED:
            row = await shared_repo.fetch_shared(org, ns, i[5])
            if row is not None and row["tombstoned_at"] is None:
                live.append(i)
    return live


async def _terms_removal(org: str, monkeypatch: pytest.MonkeyPatch) -> str:
    """A document removed for a provider's terms: a person's row, an agent's row and its
    promoted copy, each declared derived from one of its decisions, leave every read
    before their purge, and the pass that deletes them audits each. While the history's
    mutation is held back the decision waits, and the next passes find the rows again
    through their history alone and audit none again; the decision is purged once they
    are gone. What names the person's row or a derived key beside it goes too: the row's
    suggestion with its rejection, its correction, and each key's procedure runs and
    learning candidates, any agent's, since every derived key is taken whole. The
    namespace's other row, a suggestion about it and a conversation's chunk naming a
    derived key stay. Answers the namespace."""
    from server.memory.app import decision_cascade
    from server.memory.store import decision_purge as store
    from server.settings import settings

    monkeypatch.setattr(settings, "decision_cascade_enabled", True)
    ns = "terms"
    await lineage.add(org, ns, URI)
    decision = sorted(await lineage.mine(org, ns, URI))[0]
    decision_id = (await lineage.rows(org, ns))[decision]["memory_id"]
    await _write_derived(org, ns)
    await _link(org, ns, DERIVED_KEYS, decision)
    derived_print, kept_print = await _write_key_rows(org, ns)
    chunk = await _conversation_chunk(org, ns, "note:p")
    beside = {
        "loom.learnings_queue": 2,
        "loom.memory_user_corrections": 1,
        "loom.procedure_runs": 3,
    }
    stored = await _derived_left(org, ns, DERIVED_KEYS)
    assert {table: stored.get(table) for table in beside} == beside
    assert await _prints_left(org, [derived_print]) == {
        "loom.memory_suggestions": 1,
        "loom.memory_suggestion_rejections": 1,
    }
    await lineage.privacy_remove(org, ns, URI, cause="rolling_expired")

    held = True
    unfinished = store.unfinished_mutations

    async def holding(*, tables: Sequence[str] = store.MUTATION_TABLES, ch: Any = None) -> Any:
        running = await unfinished(tables=tables, ch=ch)
        if held and "memory_versions" in tables:
            running["memory_versions"] = max(1, running.get("memory_versions", 0))
        return running

    live: list[list[Any]] = []
    purge = decision_purge.purge_derived

    async def checked(org_: str, ns_: str, identities: Any, **kw: Any) -> Any:
        live.append(await _readable(org_, ns_, identities))
        return await purge(org_, ns_, identities, **kw)

    monkeypatch.setattr(store, "unfinished_mutations", holding)
    monkeypatch.setattr(decision_purge, "purge_derived", checked)

    async def cascade() -> Counter[str]:
        await lineage.projected(org, ns)
        counts: Counter[str] = Counter()
        await decision_cascade.cascade_namespace(org, ns, [ns], counts)
        return counts

    first = await cascade()
    assert first["derived_deleted"] == 3
    assert {e["state"] for e in await lineage.edges(org, memory_key=decision)} != {"deleted"}
    heads = await _count(
        "loom.memory",
        "org = {org:String} AND namespace = {ns:String} AND memory_key IN {keys:Array(String)}",
        {"org": org, "ns": ns, "keys": ["note:p", "note:x"]},
    )
    assert heads == 0
    again = await decision_purge.derived_identities(org, ns, DERIVED_KEYS)
    assert {i[5] for i in again} >= {"note:p", "note:x"}

    held = False
    purged = first["derived_deleted"]
    for _ in range(60):
        purged += (await cascade())["derived_deleted"]
        if {e["state"] for e in await lineage.edges(org, memory_key=decision)} == {"deleted"}:
            break
        await asyncio.sleep(0.5)
    assert {e["state"] for e in await lineage.edges(org, memory_key=decision)} == {"deleted"}
    assert purged == 3
    assert live and all(rows == [] for rows in live)
    assert await _derived_left(org, ns, DERIVED_KEYS) == {"loom.memory_chunks": 1}
    assert await _chunk_left(org, chunk) == 1
    assert await _prints_left(org, [derived_print]) == {}
    assert await _prints_left(org, [kept_print]) == {"loom.memory_suggestions": 1}
    assert await _ids_left(org, ns, decision, [decision_id]) == {}
    # The other row itself: a suggestion about it is counted at its key too.
    assert "loom.memory" in await _derived_left(org, ns, ["note:kept"])
    return ns


@pytest.mark.skipif(pg.enabled(), reason="the Postgres authority's case checks this too")
async def test_a_terms_removal_purges_what_was_derived_from_its_decision_first(
    org: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _terms_removal(org, monkeypatch)


@pytest.mark.skipif(not pg.enabled(), reason="the Postgres authority's heads")
async def test_a_terms_removal_leaves_no_postgres_head_of_what_was_derived(
    org: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under the Postgres authority the cascade leaves no memory or shared head at a
    derived key, and the namespace's other row keeps its head."""
    ns = await _terms_removal(org, monkeypatch)
    assert await _pg_heads_left(org, ns, DERIVED_KEYS) == {}
    assert await _pg_heads_left(org, ns, ["note:kept"]) == {"pg:loom.memory_current": 1}
