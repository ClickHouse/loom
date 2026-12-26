"""The document catalog under the Postgres authority, against Postgres on a database of the
test's own (LOOM_PG_DSN) and the ClickHouse the run names: a write lands its bytes in
ClickHouse and its catalog row and upload record in Postgres, and every read answers from
them; a switch lands only on the version its walk read; the sweep deletes catalog rows
with their bytes and frees the bytes rows no catalog row holds; the first boot's steps copy
each original's newest row and each upload record's newest time, in pages from a cursor,
leaving what Postgres cannot store and every ClickHouse row in place; a user's erasure
deletes the catalog row of each original it erases, and keeps the catalog row and the
bytes of one that an open ingestion job of another writer names as its transcript or its
artifact; the Postgres delete of the rows naming
an object the user step deleted deletes only those; the erasure's Postgres step deletes
the rows but those another user's write needs or a hold keeps, and with no hold filter
nothing in ClickHouse; beside a hold a user's step erases whole the user's originals no
held document names, keeps the upload records of those the held documents name, and no
other; each page of a replay's step under the filter by address and the count of the
census are planned with the bound list of held originals; and the read of the held heads
not yet published answers every writer's, the user's told
apart (server/knowledge/store/pg_blobs.py, server/knowledge/app/blobs_boot.py,
server/erasure/store/steps_pg.py)."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.core import mode_steps, pg, pg_cursors
from server.core import object_store as objects
from server.erasure.domain.scopes import Unfinished
from server.erasure.store import steps_pg
from server.knowledge.app import blobs_boot
from server.knowledge.domain.sweep_cursors import SWEEP_POSITIONS
from server.knowledge.store import blobs, pg_blobs
from server.knowledge.workers import blob_gc
from server.settings import settings
from tests.integration._pg_database import own_database
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

NS = "team"
T0 = datetime(2026, 1, 1, tzinfo=UTC)


@pytest.fixture
async def dsn(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[str]:
    async with own_database() as target:
        # A pool an earlier test opened is on the shared database, where a pooled write
        # would land while a dedicated session reads this one.
        await pg.close_pool()
        monkeypatch.setattr(settings, "pg_dsn", target)
        monkeypatch.setattr(settings, "storage_authority", "postgres")
        monkeypatch.setattr(settings, "document_s3_bucket", "")
        try:
            yield target
        finally:
            await pg.close_pool()


@pytest.fixture
async def ch(dsn: str) -> AsyncIterator[Any]:
    from server.core.ch import get_client

    client = get_client()
    await client.connect()
    try:
        yield client
    finally:
        await client.disconnect()


async def _bytes_rows(ch: Any, org: str) -> list[dict[str, Any]]:
    return await ch.query_all(
        "SELECT namespace, toString(sha256) AS sha, size, location FROM loom.document_blobs "
        "WHERE org = {org:String} ORDER BY namespace, sha, created_at",
        params={"org": org},
    )


async def _catalog(org: str) -> list[tuple[str, str, int, str]]:
    rows = await pg.fetch(
        "SELECT namespace, sha256, size, location FROM loom.document_catalog WHERE org = $1 "
        "ORDER BY namespace, sha256",
        org,
    )
    return [(r["namespace"], r["sha256"], r["size"], r["location"]) for r in rows]


async def _uploaders(org: str) -> list[tuple[str, str, str, str]]:
    rows = await pg.fetch(
        "SELECT user_id, namespace, sha256, location FROM loom.document_uploaders "
        "WHERE org = $1 ORDER BY user_id, namespace, sha256, location",
        org,
    )
    return [(r["user_id"], r["namespace"], r["sha256"], r["location"]) for r in rows]


async def test_a_write_lands_its_bytes_in_clickhouse_and_its_rows_in_postgres(ch: Any) -> None:
    org = unique_org("catalog-pg")
    data = b"\x00\xffbytes"
    sha = await blobs.put(org, NS, data, uploader="ana", ch=ch)

    assert await _catalog(org) == [(NS, sha, len(data), "")]
    assert await _uploaders(org) == [("ana", NS, sha, "")]
    assert await _bytes_rows(ch, org) == [
        {"namespace": NS, "sha": sha, "size": len(data), "location": ""}
    ]
    uploads = await ch.query_all(
        "SELECT 1 FROM loom.blob_uploads WHERE org = {org:String}", params={"org": org}
    )
    assert uploads == []

    stored = await blobs.locate(org, NS, sha, ch=ch)
    assert stored == blobs.Stored(len(data), "")
    assert await blobs.read(org, NS, sha, stored=stored, ch=ch) == data
    page = await blobs.held_in_clickhouse(org, NS, "", 10, ch=ch)
    assert [h.sha for h in page.held] == [sha] and page.after == ""
    written = await pg.fetchval(
        "SELECT written_at FROM loom.document_catalog WHERE org = $1 AND sha256 = $2", org, sha
    )
    assert pg_blobs.at_ms(page.held[0].version_ms) == written
    assert await blobs.latest(page.held[0], ch=ch) == blobs.Latest("", page.held[0].version_ms)

    assert await blobs.copy_held(org, NS, sha, "other", size=len(data), uploader="bo", ch=ch)
    assert await blobs.locate(org, "other", sha, ch=ch) == blobs.Stored(len(data), "")
    assert await blobs.namespaces(("", ""), 10, org=org, ch=ch) == [(org, "other"), (org, NS)]
    assert await blobs.namespaces((org, "other"), 10, org=org, ch=ch) == [(org, NS)]
    assert await _uploaders(org) == [("ana", NS, sha, ""), ("bo", "other", sha, "")]


async def test_a_switch_lands_only_on_the_version_its_walk_read(ch: Any) -> None:
    org = unique_org("catalog-pg")
    sha = await blobs.put(org, NS, b"abc", ch=ch)
    (read,) = (await blobs.held_in_clickhouse(org, NS, "", 10, ch=ch)).held
    await asyncio.sleep(0.01)
    await blobs.put(org, NS, b"abc", ch=ch)  # a re-upload restamps the row
    loc = objects.Location("b", "k1")

    assert not await pg_blobs.switch_to((org, NS, sha), read.version_ms, loc.uri())
    (again,) = (await blobs.held_in_clickhouse(org, NS, "", 10, ch=ch)).held
    assert again.version_ms > read.version_ms
    await blobs.switch_to(again, loc, ch=ch)

    assert await blobs.locate(org, NS, sha, ch=ch) == blobs.Stored(3, loc.uri())
    assert await blobs.locate_many(org, NS, [sha, "c" * 64, "\x00"], ch=ch) == {
        sha: blobs.Stored(3, loc.uri())
    }
    assert await blobs.row_names(again, loc, ch=ch)
    assert (await blobs.held_in_clickhouse(org, NS, "", 10, ch=ch)).held == []
    # ClickHouse was sent no switching row: its bytes rows stay for the sweep. Both puts
    # wrote one, which a merge may fold into one.
    assert {r["location"] for r in await _bytes_rows(ch, org)} == {""}
    await blobs.unwrite(again, objects.Location("b", "k2"), ch=ch)
    assert await blobs.locate(org, NS, sha, ch=ch) is not None
    await blobs.unwrite(again, loc, ch=ch)
    assert await blobs.locate(org, NS, sha, ch=ch) is None


async def test_the_sweep_deletes_rows_with_their_bytes_and_frees_the_bytes_no_row_holds(
    ch: Any,
) -> None:
    """A delete takes the catalog row, its bytes row and its upload records; the bytes walk
    frees the bytes of a switched original and of a write whose catalog row never landed,
    and keeps those of an original still held in ClickHouse."""
    org = unique_org("catalog-pg")
    moved = await blobs.put(org, NS, b"moved", uploader="ana", ch=ch)
    gone = await blobs.put(org, NS, b"gone", uploader="ana", ch=ch)
    still = await blobs.put(org, NS, b"still", ch=ch)

    result = await blobs.delete(org, NS, [gone], min_age_s=0, ch=ch)
    assert (result.gone, result.kept, result.error) == (1, 0, None)
    assert {sha for _, sha, _, _ in await _catalog(org)} == {moved, still}
    assert {r["sha"] for r in await _bytes_rows(ch, org)} == {moved, still}
    assert await _uploaders(org) == [("ana", NS, moved, "")]

    held = {h.sha: h for h in (await blobs.held_in_clickhouse(org, NS, "", 10, ch=ch)).held}
    assert await pg_blobs.switch_to((org, NS, moved), held[moved].version_ms, "s3://b/k")
    stray = hashlib.sha256(b"stray").hexdigest()
    row = {"org": org, "namespace": NS, "sha256": stray, "size": 5, "data": b"stray"}
    await ch.insert("loom.document_blobs", [{**row, "location": ""}], settings={"async_insert": 0})
    await asyncio.sleep(0.01)

    assert set((await blobs.unreferenced(org, NS, 0, 10, ch=ch)).shas) == {moved, still}
    page = await blobs.unnamed_bytes((org, "", ""), 1000, 0, ch=ch)
    mine = sorted(k for k in page.unnamed if k[0] == org)
    assert mine == sorted([(org, NS, moved), (org, NS, stray)])
    young = await blobs.unnamed_bytes((org, "", ""), 1000, 3600, ch=ch)
    assert [k for k in young.unnamed if k[0] == org] == []
    await blobs.free_bytes(mine, 0, ch=ch)
    assert [r["sha"] for r in await _bytes_rows(ch, org)] == [still]
    assert await blobs.locate(org, NS, moved, ch=ch) == blobs.Stored(5, "s3://b/k")


async def test_a_namespace_walk_stops_at_its_page_cap_and_the_next_goes_on_from_there(
    ch: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The sha a walk stopped after is the namespace's position in loom.cursors, and the
    walk that reaches the namespace's end clears it."""
    org = unique_org("catalog-pg")
    shas = sorted([await blobs.put(org, NS, bytes([i]), ch=ch) for i in range(3)])
    await asyncio.sleep(0.01)
    monkeypatch.setattr(blob_gc, "_BATCH", 1)
    monkeypatch.setattr(blob_gc, "_MAX_BATCHES", 2)

    async def position() -> str:
        heads = await pg_cursors.get_many(SWEEP_POSITIONS, [(org, NS, "", "")])
        return heads[0].value

    assert await blob_gc.sweep_namespace(org, NS, 0) == 2
    assert await position() == shas[1]
    assert await blob_gc.sweep_namespace(org, NS, 0, after=shas[1]) == 1
    assert await position() == "" and await _catalog(org) == []


def _blob(org: str, ns: str, sha: str, second: int, location: str = "") -> dict[str, Any]:
    return {
        "org": org,
        "namespace": ns,
        "sha256": sha,
        "size": 1,
        "data": b"" if location else b"x",
        "location": location,
        "created_at": T0 + timedelta(seconds=second),
    }


def _upload(org: str, user: str, sha: str, second: int, location: str = "") -> dict[str, Any]:
    return {
        "org": org,
        "user_id": user,
        "namespace": NS,
        "sha256": sha,
        "location": location,
        "created_at": T0 + timedelta(seconds=second),
    }


async def test_the_first_boot_copies_each_original_s_newest_row_and_upload_record(
    ch: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In pages of two from the org's start: a moved original whose switch no merge
    folded yet, a re-uploaded one, and a namespace and a user id Postgres cannot store,
    which stay in ClickHouse alone with every copied key."""
    org = unique_org("catalog-pg")
    a, b, c = "a" * 64, "b" * 64, "c" * 64
    blob_rows = [
        _blob(org, NS, a, 0),
        _blob(org, NS, a, 5, "s3://b/documents/a"),
        _blob(org, NS, b, 0),
        _blob(org, NS, b, 9),
        _blob(org, NS, c, 1),
        _blob(org, "t\x00", a, 0),
    ]
    upload_rows = [
        _upload(org, "ana", a, 0),
        _upload(org, "ana", a, 3),
        _upload(org, "ana", a, 4, "s3://b/documents/a"),
        _upload(org, "bo", b, 2),
        _upload(org, "bo\x00", c, 1),
    ]
    for row in blob_rows:  # one insert each, so no insert folds two versions of a key
        await ch.insert("loom.document_blobs", [row], settings={"async_insert": 0})
    await ch.insert("loom.blob_uploads", upload_rows, settings={"async_insert": 0})
    monkeypatch.setattr(blobs_boot, "_PAGE", 2)

    async def walk(step: mode_steps.Step, width: int) -> None:
        after: Any = json.dumps([org, *[""] * (width - 1)])
        while after is not None and json.loads(after)[0] == org:
            page = await step.page(after)
            async with pg.transaction() as conn:
                await page.insert(conn)
            after = page.last

    await walk(blobs_boot.catalog_step(ch, Unfinished()), 3)
    await walk(blobs_boot.uploaders_step(ch, Unfinished()), 4)

    catalog = await pg.fetch(
        "SELECT namespace, sha256, size, location, written_at FROM loom.document_catalog "
        "WHERE org = $1 ORDER BY namespace, sha256",
        org,
    )
    assert [tuple(r.values()) for r in catalog] == [
        (NS, a, 1, "s3://b/documents/a", T0 + timedelta(seconds=5)),
        (NS, b, 1, "", T0 + timedelta(seconds=9)),
        (NS, c, 1, "", T0 + timedelta(seconds=1)),
    ]
    uploaders = await pg.fetch(
        "SELECT user_id, namespace, sha256, location, created_at FROM loom.document_uploaders "
        "WHERE org = $1 ORDER BY user_id, namespace, sha256, location",
        org,
    )
    assert [tuple(r.values()) for r in uploaders] == [
        ("ana", NS, a, "", T0 + timedelta(seconds=3)),
        ("ana", NS, a, "s3://b/documents/a", T0 + timedelta(seconds=4)),
        ("bo", NS, b, "", T0 + timedelta(seconds=2)),
    ]
    left = await ch.query_one(
        "SELECT (SELECT uniqExact(namespace, sha256) FROM loom.document_blobs "
        "WHERE org = {org:String}) AS blobs, "
        "(SELECT count() FROM loom.blob_uploads WHERE org = {org:String}) AS uploads",
        params={"org": org},
    )
    assert left == {"blobs": 4, "uploads": len(upload_rows)}

    # The whole step, as a boot runs it: rows already copied are kept, and it passes once.
    monkeypatch.setattr(blobs_boot, "_PAGE", 1000)
    for name, make in (
        ("heads_copied:document_catalog", blobs_boot.catalog_step),
        ("heads_copied:document_uploaders", blobs_boot.uploaders_step),
    ):
        await mode_steps.run_once(name, make(ch, Unfinished()))
        assert await mode_steps.open_steps([name]) == []
    assert len(await _catalog(org)) == 3 and len(await _uploaders(org)) == 3


async def test_the_erasure_step_deletes_the_rows_but_another_user_s_write_or_a_hold(
    ch: Any,
) -> None:
    """The user step finds the user's own originals from their Postgres upload records,
    less one another writer's live document names, and deletes their catalog rows but one
    naming an object another user's upload record locates, then the user's upload records;
    the residue counts what each scope holds, less a held namespace's; the namespace step
    deletes the rest."""
    from server.erasure.app.saga_steps import USER_STEPS

    org = unique_org("catalog-pg")
    own = await blobs.put(org, NS, b"own", uploader="ana", ch=ch)
    shared = await blobs.put(org, NS, b"shared", uploader="ana", ch=ch)
    named = await blobs.put(org, NS, b"named", uploader="ana", ch=ch)
    loc = f"s3://b/documents/{org}/{NS}/{shared}/w"
    await pg.execute(
        "UPDATE loom.document_catalog SET location = $3 WHERE org = $1 AND sha256 = $2",
        org,
        shared,
        loc,
    )
    await pg_blobs.record_upload(org, NS, shared, "ana", loc)
    await pg_blobs.record_upload(org, NS, shared, "bo", loc)
    document = {
        "org": org,
        "namespace": NS,
        "source_uri": "repo://named",
        "doc_id": "0" * 32,
        "user_id": "bo",
        "blob_path": named,
        "version": 1,
        "ingested_at": datetime.now(UTC),
    }
    await ch.insert("loom.documents", [document], settings={"async_insert": 0})
    pairs = [(NS, own), (NS, shared)]

    assert await steps_pg.uploaded_by(org, "ana") == sorted([*pairs, (NS, named)])
    assert await steps_pg.others_uploads(org, "ana", pairs, 3600) == [((NS, shared), loc, True)]
    assert await steps_pg.catalog_named(org, pairs) == {((NS, shared), loc)}
    assert await steps_pg.catalog_scope_counts(org, "s3://b/documents/", namespaces=[NS]) == (1, 0)
    assert await steps_pg.catalog_scope_counts(org, "s3://other/", pairs=pairs) == (1, 1)

    await dict(USER_STEPS)["pg_document_catalog.delete"](org, "ana")
    assert {sha for _, sha, _, _ in await _catalog(org)} == {shared, named}
    assert await _uploaders(org) == [("bo", NS, shared, loc)]
    user = await steps_pg.pg_residue(org, "user_id", "ana")
    assert user["pg:loom.document_uploaders"] == 0 and "pg:loom.document_catalog" not in user
    namespace = await steps_pg.pg_residue(org, "namespace", NS)
    assert namespace["pg:loom.document_catalog"] == 2
    assert namespace["pg:loom.document_uploaders"] == 1
    held = await steps_pg.pg_residue(org, "namespace", NS, held_namespaces=[NS])
    assert held["pg:loom.document_catalog"] == held["pg:loom.document_uploaders"] == 0

    await pg_cursors.put(org, SWEEP_POSITIONS, NS, "", pg_cursors.Row(value=shared))
    await steps_pg.delete_pg_document_catalog_by_namespace(org, NS)
    assert await _catalog(org) == [] and await _uploaders(org) == []
    assert await pg_cursors.get_many(SWEEP_POSITIONS, [(org, NS, "", "")]) == []


async def test_with_no_hold_the_users_step_deletes_postgres_rows_alone(ch: Any) -> None:
    """Run with no legal-hold filter, the user step deletes the user's upload records in
    Postgres and nothing in ClickHouse: a Postgres restore's replay runs this step alone on
    the restored copy, and ClickHouse holds what the user wrote after the erasure. The
    bytes of the user's document stay, and the document is not stamped as erased."""
    from server.erasure.app.saga_steps import USER_STEPS

    org = unique_org("catalog-pg")
    sha = await blobs.put(org, NS, b"written since", uploader="ana", ch=ch)
    document = {
        "org": org,
        "namespace": NS,
        "source_uri": "repo://since",
        "doc_id": "0" * 32,
        "user_id": "ana",
        "blob_path": sha,
        "version": 1,
        "ingested_at": datetime.now(UTC),
    }
    await ch.insert("loom.documents", [document], settings={"async_insert": 0})
    assert await _uploaders(org) == [("ana", NS, sha, "")]

    await dict(USER_STEPS)["pg_document_catalog.delete"](org, "ana")

    assert await _uploaders(org) == []
    assert [str(r["sha"]) for r in await _bytes_rows(ch, org)] == [sha]
    stamped = await ch.query_all(
        "SELECT source_uri FROM loom.documents FINAL "
        "WHERE org = {org:String} AND blob_erased_at IS NOT NULL",
        params={"org": org},
    )
    assert stamped == []


@pytest.mark.parametrize("paged", [False, True], ids=["one filter", "pages"])
async def test_a_users_step_beside_a_hold_erases_an_unheld_original_whole(
    ch: Any, paged: bool
) -> None:
    """Of a user's two originals in a namespace, a held document names one: beside the hold
    the user's step, run alone, erases the other whole, its bytes, its catalog row and its
    upload record, and keeps all three of the held one's; the user's census counts a record
    of the other original in the held namespace, and none once the step ran. So it is under
    the filter that leaves the held documents out, and past one filter, where the run
    outside the held namespaces deletes nothing of them and a page of the erasable
    originals erases its own."""
    from server.core import ch_params
    from server.erasure.app.saga_steps import USER_STEPS
    from server.erasure.domain.held_scope import HeldScope, include
    from server.erasure.store import mutations

    org = unique_org("catalog-pg")
    held = await blobs.put(org, NS, b"held", uploader="ana", ch=ch)
    free = await blobs.put(org, NS, b"free", uploader="ana", ch=ch)
    # What a user's step reads: the original a held document names, which the user's
    # upload record names too, and the user's other.
    scope = HeldScope(namespaces=(NS,), held_uploads=((NS, held),), erasable_blobs=((NS, free),))
    one_filter = scope.exclusion(ch_params.chunks)
    page = include(ch_params.chunks, (), (), (), scope.erasable_blobs)
    assert one_filter is not None and page is not None

    async def stored() -> tuple[set[str], set[str], list[tuple[str, str, str, str]]]:
        """The originals with bytes, those with a catalog row, and the upload records."""
        return (
            {str(r["sha"]) for r in await _bytes_rows(ch, org)},
            {sha for _, sha, _, _ in await _catalog(org)},
            await _uploaders(org),
        )

    async def step() -> None:
        if paged:
            before = await stored()
            with mutations.doc_filter_scope(scope.outside()):
                await dict(USER_STEPS)["pg_document_catalog.delete"](org, "ana")
            assert await stored() == before
        with mutations.doc_filter_scope(page if paged else one_filter):
            await dict(USER_STEPS)["pg_document_catalog.delete"](org, "ana")

    async def counted() -> int:
        census = await steps_pg.pg_residue(
            org, "user_id", "ana", held_namespaces=[NS], held_originals=[(NS, held)]
        )
        return census["pg:loom.document_uploaders"]

    assert await stored() == (
        {held, free},
        {held, free},
        sorted([("ana", NS, held, ""), ("ana", NS, free, "")]),
    )
    assert await counted() == 1
    await step()
    assert await stored() == ({held}, {held}, [("ana", NS, held, "")])
    assert await counted() == 0

    # A record of the other original counts in the held namespace, and the step run again
    # deletes it.
    await pg_blobs.record_upload(org, NS, free, "ana", "")
    assert await counted() == 1
    await step()
    assert await stored() == ({held}, {held}, [("ana", NS, held, "")])
    assert await counted() == 0


async def test_a_users_step_beside_a_hold_on_none_of_their_originals_deletes_each_record(
    ch: Any,
) -> None:
    """A namespace is held, and its held document names an original another user
    uploaded and none the user did: the user's census counts each of their upload records
    there, and their step deletes them all and no other user's. The lists are cut from
    the user's stored records by the functions the step and the census use."""
    from server.core import ch_params
    from server.erasure.app.saga_steps import USER_STEPS
    from server.erasure.domain.held_scope import HeldScope
    from server.erasure.store import mutations, steps_held

    org = unique_org("catalog-pg")
    for data in (b"one", b"two"):
        await blobs.put(org, NS, data, uploader="ana", ch=ch)
    theirs = await blobs.put(org, NS, b"theirs", uploader="bo", ch=ch)
    kept = {(NS, theirs)}
    uploaded = await steps_pg.uploaded_by(org, "ana", namespaces=[NS])
    held_uploads = steps_held._held_uploads(kept, uploaded)
    scope = HeldScope(
        namespaces=(NS,),
        held_uploads=tuple(held_uploads),
        erasable_blobs=tuple(sorted(set(uploaded) - kept)),
    )
    assert held_uploads == [] and len(scope.erasable_blobs) == 2

    async def counted() -> int:
        census = await steps_pg.pg_residue(
            org, "user_id", "ana", held_namespaces=[NS], held_originals=held_uploads
        )
        return census["pg:loom.document_uploaders"]

    assert await counted() == 2
    with mutations.doc_filter_scope(scope.exclusion(ch_params.chunks)):
        await dict(USER_STEPS)["pg_document_catalog.delete"](org, "ana")
    assert await _uploaders(org) == [("bo", NS, theirs, "")]
    assert len(await _catalog(org)) == 1
    assert await counted() == 0


async def test_beside_a_hold_a_replays_step_and_a_census_plan_each_execution_with_the_list(
    ch: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under a replay's filter by address the session of the user's step is set to plan
    each execution with its bound values: seven pages of one step are seven plans made
    with the list of held originals and none made without it. The user's census sends
    the count once, on a session left in the mode a pooled session has, and that
    execution is planned with the list too. A pooled session keeps the mode it had."""
    from server.erasure.domain.held_scope import HeldScope
    from server.erasure.store import mutations

    org = unique_org("catalog-pg")
    shas = [hashlib.sha256(f"original-{i}".encode()).hexdigest() for i in range(7)]
    for sha in shas:
        await pg_blobs.record_upload(org, NS, sha, "ana", "")
    held = [(NS, shas[0])]
    pooled = await pg.fetchval("SHOW plan_cache_mode")
    real = pg.dedicated
    seen: list[tuple[str, list[tuple[int, int]]]] = []

    @contextlib.asynccontextmanager
    async def watched(**kwargs: Any) -> AsyncIterator[Any]:
        async with real(**kwargs) as conn:
            yield conn
            # Read on the session itself, once its statements ran: the mode it was left
            # in, and how the statements that carry the condition were planned.
            plans = await conn.fetch(
                "SELECT generic_plans, custom_plans FROM pg_prepared_statements "
                "WHERE statement LIKE $1",
                "%FROM loom.document_uploaders%NOT EXISTS%",
            )
            mode = await conn.fetchval("SHOW plan_cache_mode")
            seen.append((mode, [(p["generic_plans"], p["custom_plans"]) for p in plans]))

    monkeypatch.setattr(pg, "dedicated", watched)
    monkeypatch.setattr(settings, "pg_erasure_page_rows", 1)
    scope = HeldScope(namespaces=(NS,), held_uploads=tuple(held))
    with mutations.doc_filter_scope(scope.by_address(set())):
        assert await steps_pg.delete_pg_document_catalog_by_user(org, "ana", []) == 6
    # Six pages of one record each, and the page that finds none.
    assert seen == [("force_custom_plan", [(0, 7)])]

    census = await steps_pg.pg_residue(
        org, "user_id", "ana", held_namespaces=[NS], held_originals=held
    )
    assert census["pg:loom.document_uploaders"] == 0
    assert seen[-1] == (pooled, [(0, 1)])
    assert await pg.fetchval("SHOW plan_cache_mode") == pooled != "force_custom_plan"


async def test_a_users_read_of_the_held_heads_not_yet_published_answers_every_writers(
    dsn: str,
) -> None:
    """The read of the held heads a delivery still owes answers, for a user, each such head
    of any writer with its original, and says which are the user's: those they wrote and
    those that name them. With no user every head is the scope's. A head whose delivery
    settled is published, and is not among them. It also says which are another writer's
    that name nobody of the user's: the third and the fourth head for the user, and none
    with no user. And at which a delivery not yet settled is the user's, one the user
    wrote or that names the user: the head the user wrote, the head that names the user,
    whose own delivery carries the name, and the fourth, where an older delivery names
    the user and the head's commit set that name to another person; none with no user."""
    org = unique_org("catalog-pg")
    heads = {
        "doc://written.md": ("ana", {}, False),
        "doc://named.md": ("bo", {"protected_by": "human:Ana"}, False),
        "doc://theirs.md": ("bo", {}, False),
        "doc://renamed.md": ("bo", {"protected_by": "human:Cy"}, False),
        "doc://settled.md": ("bo", {}, True),
    }
    delivery = (
        "INSERT INTO loom.knowledge_deliveries (org, namespace, source_uri, version, "
        "user_id, row, targets, lease_until, settled) "
        "VALUES ($1, $2, $3, $4, $5, $6::jsonb, 1, now(), $7)"
    )
    for uri, (writer, people, settled) in heads.items():
        row = {"tags": [], "blob_path": hashlib.sha256(uri.encode()).hexdigest(), **people}
        await pg.execute(
            "INSERT INTO loom.knowledge_heads (org, namespace, source_uri, version, revision, "
            "deleted, user_id, row) VALUES ($1, $2, $3, 2, 2, false, $4, $5::jsonb)",
            org,
            NS,
            uri,
            writer,
            row,
        )
        await pg.execute(delivery, org, NS, uri, 2, writer, row, settled)
    named_before = {"tags": [], "blob_path": "", "protected_by": "human:Ana"}
    await pg.execute(delivery, org, NS, "doc://renamed.md", 1, "bo", named_before, False)
    owed = sorted(uri for uri, (_, _, settled) in heads.items() if not settled)

    of_user = await steps_pg.held_unpublished_heads(
        org, [NS], [], sorted(heads), [], spellings=["ana"]
    )
    assert {r["source_uri"]: r.get("mine") for r in of_user} == {
        "doc://written.md": True,
        "doc://named.md": True,
        "doc://theirs.md": False,
        "doc://renamed.md": False,
    }
    assert {r["source_uri"]: r["blob_path"] for r in of_user} == {
        uri: hashlib.sha256(uri.encode()).hexdigest() for uri in owed
    }
    assert {r["source_uri"]: r["theirs"] for r in of_user} == {
        "doc://written.md": False,
        "doc://named.md": False,
        "doc://theirs.md": True,
        "doc://renamed.md": True,
    }
    assert {r["source_uri"]: r["users_delivery"] for r in of_user} == {
        "doc://written.md": True,
        "doc://named.md": True,
        "doc://theirs.md": False,
        "doc://renamed.md": True,
    }
    of_scope = await steps_pg.held_unpublished_heads(org, [NS], [], sorted(heads), [])
    assert {r["source_uri"]: r.get("mine") for r in of_scope} == dict.fromkeys(owed, True)
    assert {r["source_uri"]: r["theirs"] for r in of_scope} == dict.fromkeys(owed, False)
    assert {r["source_uri"]: r["users_delivery"] for r in of_scope} == dict.fromkeys(owed, False)


async def test_a_users_delivery_not_yet_settled_at_another_writers_held_head_holds_the_document(
    ch: Any,
) -> None:
    """Two commits at one address with no publication between them: a user's, then
    another writer's under a held source, which names nobody. ClickHouse stores no row
    at the address and Postgres holds both deliveries, not yet settled. The read of the
    held heads not yet published says a delivery there is the user's, and not a third
    user's; the head is a held document of the user's scope and of no third user's; the
    original the user's delivery names, which the user's upload record names too, is
    kept, among the held uploads and not among the erasable originals; and the user's
    Postgres step, under the filter that leaves the held documents out, keeps both
    deliveries and the head."""
    from server.erasure.store import mutations, steps_held
    from server.knowledge.store import pg_documents

    org, uri = unique_org("catalog-pg"), "doc://made-up/one"
    original = await blobs.put(org, NS, b"the first version", uploader="u1", ch=ch)

    def version(number: int, writer: str, tags: list[str]) -> dict[str, Any]:
        row = {"org": org, "namespace": NS, "source_uri": uri, "doc_id": f"{number:032d}"}
        return {**row, "version": number, "revision": number, "user_id": writer, "tags": tags}

    first = {**version(1, "u1", []), "blob_path": original}
    await pg_documents.commit([first], over={}, targets={uri: 1})
    await pg_documents.commit([version(2, "u2", ["source:plans"])], over={uri: 1}, targets={uri: 1})
    now, by = datetime.now(UTC).replace(tzinfo=None), "human:u2@example.com"
    hold = {"org": org, "namespace": NS, "hold_no": 1, "state": "active", "reason": "M"}
    hold |= {"targets": [("source", "plans", "")], "placed_by": by, "placed_at": now}
    hold |= {"updated_by": by, "updated_at": now, "version": 1}
    await ch.insert("loom.legal_holds", [hold], settings={"async_insert": 0})

    async def stored(table: str) -> list[tuple[int, str]]:
        rows = await pg.fetch(
            f"SELECT version, user_id FROM loom.{table} WHERE org = $1 ORDER BY version", org
        )
        return [(r["version"], r["user_id"]) for r in rows]

    async def held_for(user: str) -> tuple[list[dict[str, Any]], Any]:
        heads = await steps_pg.held_unpublished_heads(
            org, [NS], ["source:plans"], [], [], spellings=[user]
        )
        scope = await steps_held.held_scope(
            org, "user_id", user, user_id=user, spellings=[user], ch=ch
        )
        return [
            {k: r[k] for k in ("source_uri", "mine", "theirs", "users_delivery")} for r in heads
        ], scope

    assert await stored("knowledge_deliveries") == [(1, "u1"), (2, "u2")]
    head = {"source_uri": uri, "mine": False, "theirs": True}
    heads, held = await held_for("u1")
    assert heads == [{**head, "users_delivery": True}]
    assert held.docs == ((NS, uri, "plans"),)
    assert (held.held_uploads, held.erasable_blobs) == (((NS, original),), ())
    heads, of_another = await held_for("u3")
    assert heads == [{**head, "users_delivery": False}]
    assert of_another.docs == ()

    with mutations.doc_filter_scope(steps_held.exclusion(held)):
        await steps_pg.delete_pg_knowledge_by_user(org, "u1")
    assert await stored("knowledge_deliveries") == [(1, "u1"), (2, "u2")]
    assert await stored("knowledge_heads") == [(2, "u2")]


async def test_the_postgres_delete_of_rows_naming_a_deleted_object_deletes_only_those(
    ch: Any,
) -> None:
    """`steps_pg.delete_catalog_rows_naming` deletes the catalog rows of the given originals
    that name one of the given locations; a row of theirs naming another location stays, as
    does another original's row naming that location, and a location Postgres cannot store
    is left out of the statement."""
    org = unique_org("catalog-pg")
    late, kept, other = [
        await blobs.put(org, NS, data, uploader="ana", ch=ch) for data in (b"l", b"k", b"o")
    ]
    gone = f"s3://b/documents/{org}/{NS}/{late}/w1"
    for sha, location in ((late, gone), (kept, gone + "-kept"), (other, gone)):
        await pg.execute(
            "UPDATE loom.document_catalog SET location = $3 WHERE org = $1 AND sha256 = $2",
            org,
            sha,
            location,
        )
    pairs = [(NS, late), (NS, kept)]

    # A location Postgres cannot store is left out of the statement.
    assert await steps_pg.delete_catalog_rows_naming(org, pairs, [gone, "s3://b/\x00"]) == 1
    assert {sha for _, sha, _, _ in await _catalog(org)} == {kept, other}


async def test_a_user_erasure_deletes_the_catalog_row_of_each_original_it_erases(
    ch: Any,
) -> None:
    """`documents.tombstone`'s blob step deletes each batch's catalog rows where it deletes
    the bytes rows, so an original it finds only through the user's documents (a service
    write records no upload; another uploader's record is not the user's) loses its catalog
    row too; and a loom.blob_uploads row (one from before the first boot's copy, or after a
    ClickHouse restore) still finds an original no Postgres record of the user's names."""
    from server.erasure.store import steps_memory

    org = unique_org("catalog-pg")
    service = await blobs.put(org, NS, b"service", ch=ch)
    theirs = await blobs.put(org, NS, b"theirs", uploader="bo", ch=ch)
    restored = await blobs.put(org, NS, b"restored", ch=ch)
    now = datetime.now(UTC)
    documents = [
        {
            "org": org,
            "namespace": NS,
            "source_uri": f"repo://{sha[:8]}",
            "doc_id": f"{i:032x}",
            "user_id": "ana",
            "blob_path": sha,
            "version": 1,
            "ingested_at": now,
        }
        for i, sha in enumerate((service, theirs))
    ]
    await ch.insert("loom.documents", documents, settings={"async_insert": 0})
    upload = {"org": org, "namespace": NS, "sha256": restored, "user_id": "ana", "location": ""}
    await ch.insert("loom.blob_uploads", [upload], settings={"async_insert": 0})

    await steps_memory.erase_blobs_by_user(org, "ana", ch=ch)

    assert await _catalog(org) == []
    assert await _bytes_rows(ch, org) == []
    for sha in (service, theirs, restored):
        assert await blobs.locate(org, NS, sha, ch=ch) is None
    assert await _uploaders(org) == [("bo", NS, theirs, "")], "the step after it deletes ana's"


@pytest.mark.parametrize("names", ["transcript_sha256", "artifact_sha256"])
async def test_a_user_erasure_keeps_the_original_another_writers_open_job_names(
    ch: Any, names: str
) -> None:
    """Two users of one namespace stored the same bytes, and an ingestion job of the
    second names them as the transcript it reads or the artifact it stored. While the job
    is open, the first user's erasure keeps the catalog row and the bytes row, and the
    bytes read back; in a second org, where the job ended first, both rows go. The job
    rows are as they were."""
    from server.erasure.store import steps_memory
    from server.knowledge.store import ingestions, pg_jobs

    data = b"the bytes both users stored"
    open_org, ended_org = unique_org("catalog-pg"), unique_org("catalog-pg")
    later = datetime.now(UTC).replace(tzinfo=None) + timedelta(hours=6)  # no worker takes it
    jobs: dict[str, dict[str, Any]] = {}
    for org in (open_org, ended_org):
        for user in ("u1", "u2"):
            sha = await blobs.put(org, NS, data, uploader=user, ch=ch)
        jobs[org] = ingestions.ingestion_row(
            org=org,
            namespace=NS,
            ingestion_id=str(uuid.uuid4()),
            source_uri="doc://made-up/one",
            upload_id=str(uuid.uuid4()),
            sha256=hashlib.sha256(b"the file the job was uploaded with").hexdigest(),
            state="pending",
            user_id="u2",
            next_attempt_at=later,
            **{names: sha},
        )
        await pg_jobs.insert(jobs[org])

    async def save(org: str, state: str) -> None:
        job = jobs[org]
        taken = await pg_jobs.take(org, NS, job["ingestion_id"], ttl_s=60)
        assert taken is not None
        jobs[org] = ingestions.ingestion_row(job, state=state)
        assert await pg_jobs.save(jobs[org], taken.token) == "saved"
        await taken.release()

    await save(ended_org, "ready")
    for org in (open_org, ended_org):
        await steps_memory.erase_blobs_by_user(org, "u1", ch=ch)

    stored = await blobs.locate(open_org, NS, sha, ch=ch)
    assert stored == blobs.Stored(len(data), "")
    assert await blobs.read(open_org, NS, sha, stored=stored, ch=ch) == data
    assert await _catalog(open_org) == [(NS, sha, len(data), "")]
    # Each put wrote a bytes row, which a merge may fold into one.
    assert {row["sha"] for row in await _bytes_rows(ch, open_org)} == {sha}
    assert await _catalog(ended_org) == []
    assert await _bytes_rows(ch, ended_org) == []
    assert await blobs.locate(ended_org, NS, sha, ch=ch) is None
    for org in (open_org, ended_org):
        assert await pg_jobs.get(org, NS, jobs[org]["ingestion_id"]) == jobs[org]
    await save(open_org, "cancelled")  # its projection, which no worker then runs


async def test_a_restore_reads_the_rows_holding_bytes_and_the_bytes_still_held(ch: Any) -> None:
    """`loom reconcile --restored postgres` pages the catalog rows holding their bytes in
    ClickHouse across namespaces, and asks ClickHouse which of them still hold bytes."""
    org = unique_org("catalog-pg")
    kept = await blobs.put(org, NS, b"kept", ch=ch)
    freed = await blobs.put(org, "other", b"freed", ch=ch)
    moved = await blobs.put(org, NS, b"moved", ch=ch)
    await pg.execute(
        "UPDATE loom.document_catalog SET location = 's3://b/k' WHERE org = $1 AND sha256 = $2",
        org,
        moved,
    )
    await ch.execute(
        "DELETE FROM loom.document_blobs WHERE org = {org:String} AND namespace = 'other'",
        params={"org": org},
    )

    first = await pg_blobs.held_page((org, "", ""), 1)
    assert [(o, ns, e.sha) for o, ns, e in first] == [(org, "other", freed)]
    rest = await pg_blobs.held_page((org, "other", freed), 10)
    assert [(o, ns, e.sha) for o, ns, e in rest if o == org] == [(org, NS, kept)]
    keys = [(org, "other", freed), (org, NS, kept)]
    assert await blobs.bytes_held(keys, ch=ch) == {(org, NS, kept)}


async def test_a_namespaces_step_beside_a_hold_deletes_the_rows_of_originals_whose_bytes_are_gone(
    ch: Any,
) -> None:
    """A held namespace holds an original whose bytes row stands, two whose bytes rows
    are deleted, one whose catalog row names an object while no bucket is configured,
    and two upload records with no catalog row, one of them older than the sweep's age
    bound; a second namespace of the scope has no hold. The census counts, in the held
    namespace, each catalog row whose bytes are gone with its upload record and the old
    record with no catalog row. A page is deleted as it was read: an original whose
    bytes are uploaded again after the read keeps its row and its upload records, and
    so does a row that names an object since. Beside the hold the namespace's step
    deletes what the census counts and every row of the other namespace, keeps the rows
    of the other originals and the young record, and the census then counts nothing."""
    from server.core import ch_params
    from server.erasure.app.saga_steps import NAMESPACE_STEPS
    from server.erasure.domain.held_scope import HeldScope
    from server.erasure.store import census, mutations, steps_memory

    org, scope = unique_org("catalog-pg"), [NS, "open"]
    kept = await blobs.put(org, NS, b"kept", uploader="ana", ch=ch)
    gone = await blobs.put(org, NS, b"gone", uploader="ana", ch=ch)
    again = await blobs.put(org, NS, b"again", uploader="ana", ch=ch)
    moved = await blobs.put(org, NS, b"moved", uploader="ana", ch=ch)
    free = await blobs.put(org, "open", b"free", uploader="ana", ch=ch)
    await ch.execute(
        "DELETE FROM loom.document_blobs WHERE org = {org:String} AND namespace = {ns:String} "
        "AND sha256 IN {shas:Array(String)}",
        params={"org": org, "ns": NS, "shas": [gone, again, moved]},
    )
    loc = f"s3://b/documents/{org}/{NS}/{moved}/w"
    await pg.execute(
        "UPDATE loom.document_catalog SET location = $3 WHERE org = $1 AND sha256 = $2",
        org,
        moved,
        loc,
    )
    young, old = "e" * 64, "f" * 64
    for sha in (young, old):
        await pg_blobs.record_upload(org, NS, sha, "bo", "")
    await pg.execute(
        "UPDATE loom.document_uploaders SET created_at = now() - make_interval(secs => $3) "
        "WHERE org = $1 AND sha256 = $2",
        org,
        old,
        float(settings.document_blob_min_age_seconds + 60),
    )
    written = {
        r["sha256"]: r["written_at"]
        for r in await pg.fetch(
            "SELECT sha256, written_at FROM loom.document_catalog WHERE org = $1 "
            "AND namespace = $2",
            org,
            NS,
        )
    }

    # The page read: hash order, past a hash, the time each row was written and whether
    # a location lies under a root.
    first = await steps_pg.catalog_page(org, NS, "", 2, "s3://b/documents/")
    assert [row.sha for row in first] == sorted(written)[:2]
    rest = await steps_pg.catalog_page(org, NS, first[-1].sha, 10, "s3://b/documents/")
    page = {row.sha: row for row in [*first, *rest]}
    assert sorted(page) == sorted([kept, gone, again, moved])
    assert page[moved] == steps_pg.CatalogRow(moved, loc, True, written[moved])
    assert page[kept] == steps_pg.CatalogRow(kept, "", False, written[kept])
    elsewhere = await steps_pg.catalog_page(org, NS, "", 10, "s3://b/former/")
    assert not any(row.under_root for row in elsewhere)

    async def counted() -> tuple[int, int]:
        found = await census._gone_rows(org, "namespace", [NS], ch=ch)
        residue = await steps_pg.pg_residue(
            org, "namespace", scope, held_namespaces=[NS], gone=found
        )
        return residue["pg:loom.document_catalog"], residue["pg:loom.document_uploaders"]

    # Outside the hold a row of each table; inside, the two rows of `gone`, the two of
    # `again` and the old record with no catalog row.
    assert await counted() == (3, 4)
    walked = [rows async for _, rows in steps_memory.catalog_rows_without_bytes(org, [NS], ch=ch)]
    assert [[row.sha for row in rows] for rows in walked] == [sorted([gone, again])]
    read = [row for row in walked[0] if row.sha == again]

    # The same bytes are uploaded between the read of the page and its delete.
    assert await blobs.put(org, NS, b"again", uploader="cy", ch=ch) == again
    assert await steps_pg.delete_catalog_rows_as_read(org, NS, read) == 0
    as_read = page[moved]._replace(location="", under_root=False)
    assert await steps_pg.delete_catalog_rows_as_read(org, NS, [as_read]) == 0
    assert (NS, again, 5, "") in await _catalog(org)
    both = [("ana", NS, again, ""), ("cy", NS, again, "")]
    assert [record for record in await _uploaders(org) if record[2] == again] == both
    assert await counted() == (2, 3)

    beside = HeldScope(namespaces=(NS,)).exclusion(ch_params.chunks)
    with mutations.doc_filter_scope(beside):
        await dict(NAMESPACE_STEPS)["pg_document_catalog.delete"](org, scope)

    assert await _catalog(org) == sorted(
        [(NS, kept, 4, ""), (NS, again, 5, ""), (NS, moved, 5, loc)]
    )
    assert await _uploaders(org) == sorted(
        [("ana", NS, kept, ""), *both, ("ana", NS, moved, ""), ("bo", NS, young, "")]
    )
    assert await counted() == (0, 0)
    # The step erases no bytes: the rows `documents.tombstone` did not delete stand.
    stored = [(r["namespace"], str(r["sha"])) for r in await _bytes_rows(ch, org)]
    assert stored == sorted([(NS, kept), (NS, again), ("open", free)])
