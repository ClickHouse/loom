"""The document purge under the Postgres authority, against a server run with
LOOM_STORAGE_AUTHORITY=postgres: a purged document has no head or delivery left in
Postgres, the removed `doc_id` and every older one ClickHouse still holds are kept as
evidence, and a write built from a version read before the purge is refused
(`DocumentErased`), so nothing republishes it. On a database of the test's own, a head
the purge's floors did not account for keeps its rows (`pg_documents.locked_floors`), an
ingestion job created since the removal stays, and the reconcile after a Postgres restore
deletes the head, the deliveries and the published copies below each floor it is given
(`pg_documents.drop_purged`).

The first case is skipped against a server of the ClickHouse authority; the others need
LOOM_PG_DSN only.
"""

from __future__ import annotations

import json
import os
import time
import uuid
from collections import Counter
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from tests.integration._pg_database import own_database
from tests.integration._resources import unique_org
from tests.unit.document_admission import admitting

pytestmark = pytest.mark.asyncio


@pytest.fixture
async def pg_conn(control_plane_url: str) -> AsyncIterator[Any]:
    """A connection to the Postgres authority the server under test runs on; skips
    otherwise."""
    import asyncpg

    from server.core import pg
    from server.core.ch import get_client

    dsn = os.environ.get("LOOM_PG_DSN") or pytest.skip("LOOM_PG_DSN not set")
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=10) as c:
        health = (await c.get("/v1/health")).json()
    if health.get("storage_authority") != "postgres":
        pytest.skip("the server under test is not of the Postgres authority")
    assert pg.enabled(), "the pytest process needs LOOM_STORAGE_AUTHORITY=postgres too"
    conn = await asyncpg.connect(dsn)
    await pg.init_connection(conn)
    ch = get_client()
    await ch.connect()
    try:
        yield conn
    finally:
        await ch.disconnect()
        await pg.close_pool()
        await conn.close()


async def _add(org: str, ns: str, uri: str, content: str) -> None:
    from server.knowledge.api.models_knowledge import KnowledgeUpsertInput
    from server.knowledge.app.writes import handle_knowledge_upsert

    out = await handle_knowledge_upsert(
        KnowledgeUpsertInput(org=org, namespace=ns, source_uri=uri, content=content)
    )
    assert out.written, out


async def _doc_ids(org: str, ns: str, uri: str) -> set[str]:
    """The doc_ids of every version of the address ClickHouse holds, no FINAL."""
    from server.core.ch import get_client

    rows = await get_client().query_all(
        "SELECT toString(doc_id) AS doc_id FROM loom.documents WHERE org = {o:String}"
        " AND namespace = {n:String} AND source_uri = {u:String}",
        {"o": org, "n": ns, "u": uri},
    )
    return {str(r["doc_id"]) for r in rows}


async def test_a_purge_leaves_no_head_and_fences_the_ids_it_finds(pg_conn: Any) -> None:
    from server.knowledge.app import document_removals
    from server.knowledge.domain.removals import Decided, NoHolds
    from server.knowledge.store import documents as documents_repo
    from server.knowledge.store import pg_documents
    from server.knowledge.workers import document_purge as worker

    org, ns, uri = unique_org("pgpurge"), f"kb-{uuid.uuid4().hex[:8]}", "notes/plan.md"
    await _add(org, ns, uri, "The first plan names a customer.")
    first = await documents_repo.get_one(org, ns, uri)
    await _add(org, ns, uri, "The second plan names a price.")
    read = await documents_repo.get_one(org, ns, uri)
    assert first is not None and read is not None and first.doc_id != read.doc_id

    removed = await document_removals.privacy_remove(
        org,
        ns,
        [uri],
        cause="optout",
        source=None,
        pass_id="p1",
        actor="worker:t",
        held=NoHolds(),
        decided=Decided("opt_out"),
    )
    assert removed.removed == [uri]
    records = await document_removals.removals_where(org, ns, state="removed", limit=10)
    # A merge may already have collapsed the first revision: the purge fences the ids
    # ClickHouse holds, every version read, and the one the removal recorded.
    held = await _doc_ids(org, ns, uri)
    batch = await document_removals.purge_batch(org, ns, records, "p2")
    assert await worker._record(batch, "p2") == Counter(purged=1)

    for table in ("knowledge_heads", "knowledge_deliveries"):
        left = await pg_conn.fetchval(
            f"SELECT count(*) FROM loom.{table} WHERE org = $1 AND namespace = $2"
            " AND source_uri = $3",
            org,
            ns,
            uri,
        )
        assert left == 0, table
    kept = {
        str(r["doc_id"])
        for r in await pg_conn.fetch(
            "SELECT doc_id FROM loom.erased_documents WHERE org = $1 AND namespace = $2",
            org,
            ns,
        )
    }
    assert {read.doc_id, *held} <= kept

    late = documents_repo.build_document_row(read, version=time.time_ns(), title="edited")
    with pytest.raises(pg_documents.DocumentErased):
        await documents_repo.insert_one(late, admission=admitting(late), over=read.version)
    assert await documents_repo.get_one(org, ns, uri) is None
    (record,) = await document_removals.removals_where(org, ns, state="purged", limit=10)
    assert record.cause == "optout"


@pytest.fixture
async def own_pg(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Any]:
    """A connection to a migrated database of the test's own, the process's pool on it."""
    import asyncpg

    from server.core import pg
    from server.settings import settings

    async with own_database() as target:
        monkeypatch.setattr(settings, "pg_dsn", target)
        monkeypatch.setattr(settings, "storage_authority", "postgres")
        conn = await asyncpg.connect(target)
        try:
            yield conn
        finally:
            await conn.close()
            await pg.close_pool()


async def _seed(conn: Any, uri: str, revision: int, *, deleted: bool, owed: list[int]) -> None:
    """A head at `revision` and a delivery of each revision of `owed`, its lease ended."""
    row = json.dumps({"source_uri": uri, "revision": revision, "doc_id": f"d-{uri}-{revision}"})
    await conn.execute(
        "INSERT INTO loom.knowledge_heads (org, namespace, source_uri, version, revision,"
        " deleted, user_id, row) VALUES ('o', 'ns', $1, $2, $3, $4, '-', $5::text::jsonb)",
        uri,
        100 + revision,
        revision,
        deleted,
        row,
    )
    for rev in owed:
        await conn.execute(
            "INSERT INTO loom.knowledge_deliveries (org, namespace, source_uri, version,"
            " user_id, row, targets, lease_until) VALUES ('o', 'ns', $1, $2, '-',"
            " $3::text::jsonb, 1, now() - interval '1 hour')",
            uri,
            100 + rev,
            json.dumps({"revision": rev, "doc_id": f"d-{uri}-{rev}"}),
        )


async def _job(
    conn: Any,
    uri: str,
    name: str,
    state: str,
    created_at: datetime,
    row: str = "{}",
    namespace: str = "ns",
) -> None:
    """A job of `uri` in `namespace` of org `o`, its stored row the JSON text `row`."""
    await conn.execute(
        "INSERT INTO loom.knowledge_jobs (org, namespace, ingestion_id, source_uri, state,"
        " next_attempt_at, created_at, updated_at, user_id, version, row) VALUES ('o', $5,"
        " $1, $2, $3, now(), $4, now(), '-', 1, $6::text::jsonb)",
        name,
        uri,
        state,
        created_at,
        namespace,
        row,
    )


async def test_a_head_written_since_step_zero_keeps_its_rows(own_pg: Any) -> None:
    """Step 0 read `gone.md` deleted at revision 3, `back.md` deleted at revision 4 and
    found nothing of `new.md`. By the purge's lock `back.md` was written again at 5 and
    `new.md` written at 1: their heads and deliveries stay, `gone.md`'s go, and the purge
    answers the two written since. Of `gone.md`'s jobs, those created before the removal
    go, open or finished; a re-upload created since the removal is a new write's. An
    open job of `back.md`, written again, stays. The per-item labels' references to
    `gone.md` go from every set that holds one, each such set retired by its marker row,
    and those to `back.md` and to another mirror's `gone.md` stay."""
    from server.knowledge.store import pg_documents

    await _seed(own_pg, "gone.md", 3, deleted=True, owed=[2, 3])
    await _seed(own_pg, "back.md", 5, deleted=False, owed=[4, 5])
    await _seed(own_pg, "new.md", 1, deleted=False, owed=[1])
    removed = datetime.now(UTC) - timedelta(hours=1)
    await _job(own_pg, "gone.md", "of-the-removed", "failed", removed - timedelta(hours=1))
    await _job(own_pg, "gone.md", "still-open", "pending", removed - timedelta(minutes=5))
    await _job(own_pg, "gone.md", "re-upload", "failed", removed + timedelta(minutes=5))
    await _job(own_pg, "back.md", "of-the-rewritten", "pending", removed - timedelta(minutes=5))
    await own_pg.executemany(
        "INSERT INTO loom.label_item_sets (org, item_set_id, mirror, source_uri)"
        " VALUES ('o', $1, $2, $3)",
        [(1, "ns", "gone.md"), (1, "ns", "back.md"), (2, "ns", "gone.md"), (3, "other", "gone.md")],
    )
    whole = pg_documents.WHOLE
    since = await pg_documents.delete_pg_knowledge_by_uris(
        "o",
        "ns",
        ["gone.md", "back.md", "new.md"],
        doc_ids=["d-gone.md-3"],
        floors=[4, 5, whole],
        floor_versions=[104, 105, whole],
        whole=[True, True, True],
        removed_at=[removed.replace(tzinfo=None)] * 3,
    )
    assert since == {"back.md", "new.md"}
    jobs = {
        r["ingestion_id"]
        for r in await own_pg.fetch("SELECT ingestion_id FROM loom.knowledge_jobs")
    }
    assert jobs == {"re-upload", "of-the-rewritten"}
    heads = {
        r["source_uri"] for r in await own_pg.fetch("SELECT source_uri FROM loom.knowledge_heads")
    }
    owed = {
        (r["source_uri"], r["version"])
        for r in await own_pg.fetch("SELECT source_uri, version FROM loom.knowledge_deliveries")
    }
    assert heads == {"back.md", "new.md"}
    assert owed == {("back.md", 105), ("new.md", 101)}
    items = {
        (r["item_set_id"], r["mirror"], r["source_uri"])
        for r in await own_pg.fetch(
            "SELECT item_set_id, mirror, source_uri FROM loom.label_item_sets"
        )
    }
    assert items == {(1, "ns", "back.md"), (3, "other", "gone.md"), (1, "", ""), (2, "", "")}
    left = await pg_documents.purge_residue(
        "o", "ns", ["gone.md", "back.md"], [4, 5], [True, False], [removed, removed]
    )
    assert left == []


async def test_a_whole_purge_leaves_no_job_of_its_address_naming_an_original(own_pg: Any) -> None:
    """A purge of every version of `gone.md` deletes the open job of the address created
    before the removal, so the three originals that job names are no longer owed. A job of
    the address created since the removal, an open job of another address and a job of
    the address in another namespace stay, each with what it names. Before the purge the
    residue read counts the job the purge deletes. `headless.md` has no head: the purge
    deletes its job created before the removal and keeps the one created since."""
    from server.knowledge.store import pg_documents, pg_jobs

    def naming(**shas: str) -> str:
        return json.dumps(shas)

    await _seed(own_pg, "gone.md", 3, deleted=True, owed=[])
    removed = datetime.now(UTC) - timedelta(hours=1)
    before, after = removed - timedelta(minutes=5), removed + timedelta(minutes=5)
    named = naming(sha256="b" * 64, transcript_sha256="c" * 64, artifact_sha256="d" * 64)
    await _job(own_pg, "gone.md", "open", "pending", before, named)
    await _job(own_pg, "gone.md", "since", "pending", after, naming(sha256="e" * 64))
    await _job(own_pg, "kept.md", "elsewhere", "pending", before, naming(sha256="f" * 64))
    await _job(
        own_pg, "gone.md", "other-namespace", "pending", before, naming(sha256="b" * 64), "other"
    )
    await _job(own_pg, "headless.md", "headless-open", "pending", before)
    await _job(own_pg, "headless.md", "headless-since", "pending", after)
    owed = await pg_documents.owed_originals("o", "ns")
    assert owed == {c * 64 for c in "bcdef"}
    # The residue read counts the job created before the removal, once, beside the
    # deleted head.
    assert ("gone.md", "pg:loom.knowledge_jobs", 1) in await pg_documents.purge_residue(
        "o", "ns", ["gone.md"], [4], [True], [removed]
    )

    whole = pg_documents.WHOLE
    since = await pg_documents.delete_pg_knowledge_by_uris(
        "o",
        "ns",
        ["gone.md", "headless.md"],
        doc_ids=["d-gone.md-3"],
        floors=[4, whole],
        floor_versions=[104, whole],
        whole=[True, True],
        removed_at=[removed.replace(tzinfo=None)] * 2,
    )
    assert since == set()
    assert await pg_documents.owed_originals("o", "ns") == {"e" * 64, "f" * 64}
    assert await pg_documents.owed_originals("o", "other") == {"b" * 64}
    assert await pg_jobs.read("o", "ns", "open", 1) == "gone"
    assert await pg_documents.purge_residue("o", "ns", ["gone.md"], [4], [True], [removed]) == []
    of_headless = await own_pg.fetch(
        "SELECT ingestion_id FROM loom.knowledge_jobs WHERE source_uri = 'headless.md'"
    )
    assert {r["ingestion_id"] for r in of_headless} == {"headless-since"}
    assert (
        await pg_documents.purge_residue("o", "ns", ["headless.md"], [whole], [True], [removed])
        == []
    )
    # Asked with a later removal time, the residue counts the job created since, in this
    # namespace alone.
    later = removed + timedelta(minutes=10)
    assert await pg_documents.purge_residue("o", "ns", ["gone.md"], [4], [True], [later]) == [
        ("gone.md", "pg:loom.knowledge_jobs", 1)
    ]


# The namespace the reconcile's delete is given, as (org, namespace), and the address of
# its purged document, which two other namespaces hold a document at too.
_HERE = ("org-a", "a")
_ONE = "doc://made-up/one"


def _text(uri: str, version: int, doc_id: str, at: tuple[str, str] = _HERE) -> dict[str, Any]:
    """A live row of `uri` at `version` in the namespace `at` that carries the document id
    `doc_id`."""
    return {
        "org": at[0],
        "namespace": at[1],
        "source_uri": uri,
        "version": version,
        "revision": version,
        "doc_id": doc_id,
        "content": f"The text of {uri} at version {version}.",
        "user_id": "-",
        "superseded_at": None,
    }


async def _held(conn: Any, at: tuple[str, str] = _HERE) -> dict[str, Any]:
    """What Postgres holds of the namespace `at`: its heads, its deliveries and its
    published copies as (address, version), the ids of its content keys and the document
    ids kept as deletion evidence, with its org's document count."""
    from server.core import org_quota

    async def versions(table: str) -> set[tuple[str, int]]:
        rows = await conn.fetch(
            f"SELECT source_uri, version FROM loom.{table} WHERE org = $1 AND namespace = $2",
            *at,
        )
        return {(r["source_uri"], r["version"]) for r in rows}

    scope = "WHERE org = $1 AND namespace = $2"
    keys = await conn.fetch(f"SELECT key_id FROM loom.content_keys {scope}", *at)
    evidence = await conn.fetch(f"SELECT doc_id FROM loom.erased_documents {scope}", *at)
    return {
        "heads": await versions("knowledge_heads"),
        "deliveries": await versions("knowledge_deliveries"),
        "copies": await versions("knowledge_published"),
        "keys": {r["key_id"] for r in keys},
        "evidence": {r["doc_id"] for r in evidence},
        "documents": int(await conn.fetchval(org_quota.COUNT_SQL, at[0], org_quota.DOCUMENTS)),
    }


async def _commit(rows: list[dict[str, Any]], over: dict[str, int]) -> None:
    """Commit `rows` as one commit over the versions `over` its writer read."""
    from server.knowledge.store import pg_documents

    targets = {r["source_uri"]: pg_documents.DOCUMENT_ROW for r in rows}
    await pg_documents.commit(rows, over=over, targets=targets)


async def _published(rows: list[dict[str, Any]]) -> None:
    """The delivery of each of `rows` published under the token its commit holds it with,
    as `pg_documents.complete` leaves it: the delivery stays, settled, and the version its
    head is at keeps a published copy."""
    from server.knowledge.store import pg_documents

    for r in rows:
        await pg_documents.complete(
            r["org"], r["namespace"], r["source_uri"], r["version"], token=pg_documents.COMMIT_TOKEN
        )


async def _owed(conn: Any) -> dict[str, bool]:
    """Each org with a retirement row, and whether it is owed a retirement of its wrap."""
    rows = await conn.fetch(
        "SELECT org, owed_since IS NOT NULL AS owed FROM loom.content_key_retirements"
    )
    return {r["org"]: r["owed"] for r in rows}


async def test_the_reconcile_deletes_what_is_below_each_floor_and_fences_no_head_it_keeps(
    own_pg: Any,
) -> None:
    """`doc://made-up/one` and `kept.md` of org-a's namespace a each hold a head at version
    2 and the deliveries and published copies of versions 1 and 2, as two commits and
    their publications leave them. The first text of `doc://made-up/one` carries another
    document id than its head; `kept.md` carries one id at both versions. Namespace b of
    org-a and namespace a of org-b each hold a document at `doc://made-up/one` too, with
    its delivery, its copy and its key.
    `pg_documents.drop_purged` takes, for org-a's namespace a, the floor of
    `doc://made-up/one` one past its head's version and the floor of `kept.md` at its
    head's. `doc://made-up/one` keeps no head, delivery, copy or content key there, both
    its ids are deletion evidence and it leaves the org's document count. `kept.md` keeps
    its head, its delivery and its copy of version 2 and its key and loses its delivery
    and its copy of version 1, and its id is no deletion evidence: a write built from it
    commits. The other two namespaces keep their head, delivery, copy and key, and no id
    of theirs is deletion evidence. The delete of the key marks org-a owed a retirement
    of its wrap, and org-b is not marked. Fails when the delivery delete or the copy
    delete compares a version with its floor another way or is not made, when the id of
    a head that stays is kept as evidence, when a delete reaches the address in another
    namespace or another org, or when the transaction that deletes a key leaves its org
    unmarked."""
    from server.knowledge.domain.sealed_documents import name_key_id
    from server.knowledge.store import pg_documents

    for version, id_of_one, over in ((1, "p-1", {}), (2, "p-2", {_ONE: 1, "kept.md": 1})):
        rows = [_text(_ONE, version, id_of_one), _text("kept.md", version, "k")]
        await _commit(rows, over)
        await _published(rows)
    beside = [("org-a", "b"), ("org-b", "a")]
    for at in beside:
        rows = [_text(_ONE, 1, f"n-{at[0]}-{at[1]}", at)]
        await _commit(rows, {})
        await _published(rows)
    other = {
        "heads": {(_ONE, 1)},
        "deliveries": {(_ONE, 1)},
        "copies": {(_ONE, 1)},
        "keys": {name_key_id(_ONE)},
        "evidence": set(),
    }
    assert await _held(own_pg) == {
        "heads": {(_ONE, 2), ("kept.md", 2)},
        "deliveries": {(_ONE, 1), (_ONE, 2), ("kept.md", 1), ("kept.md", 2)},
        "copies": {(_ONE, 1), (_ONE, 2), ("kept.md", 1), ("kept.md", 2)},
        "keys": {name_key_id(_ONE), name_key_id("kept.md")},
        "evidence": set(),
        "documents": 3,
    }
    assert await _held(own_pg, beside[0]) == other | {"documents": 3}
    assert await _held(own_pg, beside[1]) == other | {"documents": 1}
    assert await _owed(own_pg) == {"org-a": False, "org-b": False}

    assert await pg_documents.drop_purged(*_HERE, [(_ONE, 3), ("kept.md", 2)]) == 1
    assert await _owed(own_pg) == {"org-a": True, "org-b": False}
    assert await _held(own_pg) == {
        "heads": {("kept.md", 2)},
        "deliveries": {("kept.md", 2)},
        "copies": {("kept.md", 2)},
        "keys": {name_key_id("kept.md")},
        "evidence": {"p-1", "p-2"},
        "documents": 2,
    }
    assert await _held(own_pg, beside[0]) == other | {"documents": 2}
    assert await _held(own_pg, beside[1]) == other | {"documents": 1}
    await _commit([_text("kept.md", 3, "k")], {"kept.md": 2})
    assert (await _held(own_pg))["heads"] == {("kept.md", 3)}


async def test_a_floor_under_a_kept_head_makes_its_sources_key_again(own_pg: Any) -> None:
    """`kept.md` of org-a's namespace a holds a head at version 2 and the deliveries of
    versions 1 and 2. `pg_documents.drop_purged` with the floor at its head's version
    deletes the delivery of version 1 and no head, and makes the source's key again under
    the same id: the delivery of version 2 opens under the new key, and org-a is marked
    owed the retirement that deletes the old key's wrap. Fails when the delete keeps the
    key, which opens the restored rows of the version it deleted for as long as the source
    lives."""
    from server.core import content_keys
    from server.knowledge.domain.sealed_documents import name_key_id, source_key_ref
    from server.knowledge.store import document_text, pg_documents

    ref = source_key_ref(*_HERE, "kept.md")
    await _commit([_text("kept.md", 1, "k")], {})
    await _commit([_text("kept.md", 2, "k")], {"kept.md": 1})
    old = await content_keys.stored_keys(own_pg, [ref])
    assert await _owed(own_pg) == {"org-a": False}

    assert await pg_documents.drop_purged(*_HERE, [("kept.md", 2)]) == 0
    assert await _owed(own_pg) == {"org-a": True}
    new = await content_keys.stored_keys(own_pg, [ref])
    assert new[ref] != old[ref]
    got = await document_text.text_at(*_HERE, {"kept.md": (2, True)}, columns=("content",))
    assert got == {"kept.md": {"content": "The text of kept.md at version 2."}}
    assert await _held(own_pg) == {
        "heads": {("kept.md", 2)},
        "deliveries": {("kept.md", 2)},
        "copies": set(),
        "keys": {name_key_id("kept.md")},
        "evidence": set(),
        "documents": 1,
    }


_ADDRESSES = tuple(f"doc://made-up/{n}" for n in ("one", "two", "three", "four", "five", "six"))


async def test_a_head_is_a_purged_documents_by_its_id_or_by_its_commit_time_and_the_version_a_record_holds(
    own_pg: Any,
) -> None:
    """Six heads of org-a's namespace a, each at the address of a `purged` record, as
    `pg_documents.purged_heads` answers them (version, named, timed). `one`, at version 7
    under another id, was committed before its record entered the state and stands above
    the version 5 the record holds: answered, neither named nor timed. `two`, at version
    3, stands below it: named. `two` has a second record that holds no version, so it is
    named by the first and timed by the second. `three` carries the id its record names,
    a record that entered the state before the commit: named. `four` was committed
    before a record that holds no version entered the state: timed. `five` and `six`, at
    versions 7 and 3, were committed after their records entered the state under another
    id: not answered, whatever the version. Namespace b of org-a and namespace a of
    org-b hold a head at each address that carries the id its record names: none is
    answered. Fails when a head above the version a record holds is named or timed, when
    a version at or below it names a head committed since the record entered the state,
    or when the read reaches the address in another namespace or another org."""
    from server.knowledge.store import pg_documents

    async def commit(rows: list[dict[str, Any]]) -> None:
        targets = {r["source_uri"]: pg_documents.DOCUMENT_ROW for r in rows}
        await pg_documents.commit(rows, over={}, targets=targets)

    one, two, three, four, five, six = _ADDRESSES
    await commit(
        [
            _text(one, 7, "h-one"),
            _text(two, 3, "h-two"),
            _text(three, 5, "r-three"),
            _text(four, 7, "h-four"),
            _text(five, 7, "h-five"),
            _text(six, 3, "h-six"),
        ]
    )
    for at in (("org-a", "b"), ("org-b", "a")):
        await commit([_text(uri, 2, f"r-{uri.rsplit('/', 1)[1]}", at) for uri in _ADDRESSES])
    now = datetime.now(UTC)
    ahead, past = now + timedelta(days=1), now - timedelta(days=1)
    records = [
        (one, "r-one", 5, ahead),
        (two, "r-two", 5, ahead),
        (two, "r-two-2", 0, ahead),
        (three, "r-three", 0, past),
        (four, "r-four", 0, ahead),
        (five, "r-five", 5, past),
        (six, "r-six", 5, past),
    ]
    assert await pg_documents.purged_heads(*_HERE, records) == {
        one: (7, False, False),
        two: (3, True, True),
        three: (5, True, False),
        four: (7, False, True),
    }
    # The other two namespaces' heads are their own namespaces' answers: each named by
    # its id, and those at `two` and `four` committed before a record that holds no
    # version too.
    named = {uri: (2, True, uri in (two, four)) for uri in _ADDRESSES}
    assert await pg_documents.purged_heads("org-a", "b", records) == named
    assert await pg_documents.purged_heads("org-b", "a", records) == named
