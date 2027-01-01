"""The purge of a rolling source's copies once its credential is revoked, against a running
server and a real ClickHouse, under either memory authority: a disconnect of the owner's
account queues the purge, the list answers it while the source is no longer listed, and
the revocation leg removes and purges every copy, leaves nothing of them in any purged
table, deletes the read receipts that name the source or a copy and files one receipt; a
source worker's report that its access was withdrawn purges an assigned source's copies
by their address prefix; a legal hold defers the copy it covers until its release; a
source that is not rolling keeps its copies; a pause after the revocation still purges,
and a source whose worker reads its upstream again after being assigned again cancels its
purge; and an older build's retirement page never reads the entry.

A Drive source read through a connected account computes `rolling(28)`, its default window
within its kind's terms, a Drive source whose terms an org admin attested with no window
keeps its copies as any source, and an assigned source whose stored report proves `listing` and `service_auth`
alone computes `rolling`. A connected source's copies are written in this process as the
sync worker writes them, an assigned source's by its worker's uploads, and the leg runs in
this process over this test's entry alone (`_leg`: the entry walked, the pass's records
written, the entry finished), so another test's entries are left to their own pass. Skips
without LOOM_CH_HOST."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import time
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from server.core import governance_journal
from server.knowledge.api.models_knowledge import KnowledgeUpsertInput
from server.knowledge.app import (
    connected_accounts,
    document_removals,
    hold_release,
    legal_holds,
    revocation_purge,
    writes,
)
from server.knowledge.domain.assigned_source import assigned_prefix
from server.knowledge.domain.removals import COPIES_PURGED
from server.knowledge.domain.source_contract import WORDS
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR, KnowledgeSource, source_tag
from server.knowledge.store import document_purge, source_retirements
from server.knowledge.store import revocation_queue as queue_store
from server.knowledge.store import sources as source_store
from server.knowledge.store.revocation_queue import Revocation
from server.knowledge.workers import document_purge as purge_worker
from server.memory.domain.provenance import pipeline_actor
from server.memory.store import read_receipts
from server.settings import settings
from tests.integration._eventually import eventually
from tests.integration._in_process import stores
from tests.integration._resources import unique_org
from tests.integration.test_document_purge import _gone
from tests.integration.test_source_worker_turn_ch import (
    DIGEST,
    HOME,
    HOST,
    WORKER,
    _assigned,
    _claimed,
    _post,
    _upload,
)

NAME = "drive-notes"
OWNER = "owner@acme.com"
_RECEIPT_COLUMNS = ["org", "namespace", "kind", "item_key", "operation", "source_id"]
_COMMIT = "knowledge.source.worker.commit"
# The words `rolling` needs of a team's source; with no word of `index` proven, the card
# computes `rolling`.
_ROLLING_WORDS = ("listing", "service_auth")
_PAGES = [{"id": "page-1"}, {"id": "page-2"}]
# A terms attestation with no `rolling_days`: the source has no window.
_ATTESTED = {"terms_attestation": {"at": "2026-01-01T00:00:00+00:00", "sha256": "0" * 64}}


@pytest.fixture(autouse=True)
async def _stores() -> AsyncIterator[None]:
    async with stores():
        yield


class _Api:
    """A namespace admin's calls to the server under test."""

    def __init__(self, url: str, mint: Any, org: str, ns: str) -> None:
        self.url, self.org, self.ns = url, org, ns
        self.token = mint(org=org, namespaces=[ns], roles=["admin"], subject="ada@acme.com")
        self.headers = {"Authorization": f"Bearer {self.token}"}

    def ok(self, op: str, **body: Any) -> dict[str, Any]:
        sent = {"org": self.org, "namespace": self.ns, **body}
        r = httpx.post(f"{self.url}/v1/{op}", json=sent, headers=self.headers, timeout=60.0)
        assert r.status_code == 200, r.text[:400]
        return dict(r.json())

    def live(self, uri: str) -> bool:
        got = self.ok("knowledge.get", source_uri=uri)
        return bool(got.get("found")) and not got.get("superseded")


def _scope(label: str) -> tuple[str, str]:
    return unique_org(label), f"rvp-{uuid.uuid4().hex[:6]}"


def _unlisted(url: str, token: str, org: str, ns: str) -> list[dict[str, Any]]:
    """The purges `knowledge.source.list` answers of the sources it no longer lists."""
    r = _post(url, token, "knowledge.source.list", {"org": org, "namespace": ns})
    assert r.status_code == 200, r.text[:400]
    return list(r.json()["revoked_sources"])


def _rolling_report() -> dict[str, Any]:
    """A live report of the assigned profile that proves `_ROLLING_WORDS` alone."""
    return {
        "spec_digest": DIGEST,
        "stage": "live",
        "results": [
            {"word": word, "outcome": "proven" if word in _ROLLING_WORDS else "not_claimed"}
            for word in WORDS
        ],
        "ran_at": "2026-03-10T11:58:00+00:00",
    }


async def _rolling_assigned(
    url: str, mint: Any, ch_client: Any, worker_source_org: Any, label: str
) -> tuple[str, str, KnowledgeSource, list[str]]:
    """An assigned source whose first turn uploaded its two pages and stored a report its
    card computes `rolling` from: the org, the worker's token, the source's row and the
    addresses of its copies."""
    org, worker = _assigned(url, mint, ch_client, worker_source_org, label)
    turn = _claimed(url, worker, org)
    mine = {"org": org, "namespace": HOME, "name": "notes", "claim": turn["claim"]}
    uris = []
    for page in _PAGES:
        text = f"# Launch notes\n\nThe launch date of {page['id']} is fixed."
        put = _post(
            url, worker, "knowledge.source.worker.put", {**mine, **_upload(page["id"], text)}
        )
        assert put.status_code == 200 and put.json()["status"] == "stored", put.text[:300]
        uris.append(str(put.json()["source_uri"]))
    ended = _post(
        url,
        worker,
        _COMMIT,
        {**mine, "seq": 1, "done": True, "listing": "complete", "qualification": _rolling_report()},
    )
    assert ended.status_code == 200 and ended.json()["qualification"] == "stored", ended.text[:300]
    src = await source_store.latest_source(org, HOME, "notes")
    assert src is not None and await revocation_purge.is_rolling(src) is True
    return org, worker, src, uris


def _access_revoked(url: str, mint: Any, worker: str, org: str) -> None:
    """A turn a writer of the namespace asked for, which the worker ends reporting its
    access to the upstream withdrawn."""
    at = {"org": org, "namespace": HOME, "name": "notes"}
    writer = mint(org=org, namespaces=[HOME], roles=["writer"], subject="wes@acme.com")
    assert _post(url, writer, "knowledge.source.sync_now", at).status_code == 200
    turn = _claimed(url, worker, org)
    ended = _post(
        url,
        worker,
        _COMMIT,
        {**at, "claim": turn["claim"], "seq": 1, "done": True, "error": "access_revoked"},
    )
    assert ended.status_code == 200, ended.text[:300]


async def _rolling_source(
    org: str, ns: str, *, attested: bool = False, shared: bool = False
) -> KnowledgeSource:
    """A Drive source of `ns` read through OWNER's connected account, or under a shared
    credential (`shared`), as stored: its card computes `rolling(28)`; `attested`, it
    holds a terms attestation with no window, and is not rolling."""
    read_by: dict[str, Any] = {
        "credential_mode": "connected",
        "owner_subject": OWNER,
        "connection_id": connected_accounts._next_connection(),
    }
    await source_store.insert_source(
        KnowledgeSource(
            org=org,
            namespace=ns,
            name=NAME,
            kind="gdrive",
            source_id=str(uuid.uuid4()),
            created_by=OWNER,
            kind_options=_ATTESTED if attested else {},
            **({} if shared else read_by),
        )
    )
    src = await source_store.latest_source(org, ns, NAME)
    assert src is not None
    assert await revocation_purge.is_rolling(src) is not attested
    return src


async def _copies(org: str, ns: str, n: int) -> list[str]:
    """`n` copies as the source's sync writes them: imported, tagged with its name."""
    uris = [f"doc://drive-{i}-{uuid.uuid4().hex[:6]}.md" for i in range(n)]
    with pipeline_actor(SYNC_WORKER_ACTOR):
        for uri in uris:
            out = await writes.handle_knowledge_upsert(
                KnowledgeUpsertInput(
                    org=org,
                    namespace=ns,
                    source_uri=uri,
                    content=f"Launch notes of {uri}.\n\nThey name the launch date.",
                    title=uri,
                    tags=[source_tag(NAME)],
                    source_class="imported",
                )
            )
            assert out.written, out
    return uris


def _seed_receipts(ch_client: Any, org: str, ns: str, reads: list[tuple[str, str, str]]) -> None:
    """One read of each (document address, op, source id) in both receipt tables."""
    for table in (read_receipts.TABLE, read_receipts.PRIVATE_TABLE):
        ch_client.insert(
            table,
            [[org, ns, "document", key, op, sid] for key, op, sid in reads],
            column_names=_RECEIPT_COLUMNS,
        )


def _receipt_keys(ch_client: Any, org: str, ns: str) -> list[tuple[str, str]]:
    """(table, item key) of every read receipt of the namespace."""
    return sorted(
        (table, str(row[0]))
        for table in (read_receipts.TABLE, read_receipts.PRIVATE_TABLE)
        for row in ch_client.query(
            f"SELECT item_key FROM {table} WHERE org = {{o:String}} AND namespace = {{n:String}}",
            parameters={"o": org, "n": ns},
        ).result_rows
    )


async def _entry(src: KnowledgeSource) -> Revocation | None:
    return (await queue_store.of_sources(src.org, src.namespace, [src.source_id])).get(
        src.source_id
    )


async def _leg(src: KnowledgeSource) -> revocation_purge.Tally:
    """One pass of the revocation leg over the source's entry alone."""
    tally = revocation_purge.Tally()
    entry = await _entry(src)
    if entry is None or entry.state != "pending":
        return tally
    stop_at = time.monotonic() + 300
    purges = revocation_purge._PassPurges(uuid.uuid4().hex)
    walked = await revocation_purge._walk(entry, stop_at, purges, tally)
    unwritten = await purges.record(tally)
    if walked is not None:
        await revocation_purge._finish(
            walked, tally, stop_at=stop_at, written=walked.org not in unwritten
        )
    return tally


async def _purged(src: KnowledgeSource) -> Revocation:
    """The source's entry once passes of the leg finished it; a residue that does not read
    clean at once (a delete a replica has yet to apply) is purged again by the next."""

    async def finished() -> Revocation | None:
        await _leg(src)
        entry = await _entry(src)
        return entry if entry is not None and entry.state == "done" else None

    return await eventually(finished, max_wait=60.0, interval=1.0, description="entry done")


async def _receipts_filed(ch_client: Any, org: str, ns: str) -> list[dict[str, Any]]:
    """The subjects of the namespace's `copies_purged` audit rows, once there is one."""

    async def filed() -> list[dict[str, Any]]:
        rows = ch_client.query(
            "SELECT subject FROM loom.audit_log WHERE org = {o:String} AND namespace = {n:String}"
            " AND event_type = {e:String}",
            parameters={"o": org, "n": ns, "e": COPIES_PURGED},
        ).result_rows
        return [json.loads(str(r[0])) for r in rows]

    return await eventually(filed, description="the receipt filed")


async def _nothing_left(ch_client: Any, org: str, ns: str, uris: list[str]) -> None:
    """Each address recorded `purged`, and no row of it in a purged table: the purge's own
    census over what its records removed, then every ClickHouse version of each."""
    records = await document_removals.removals_where(org, ns, state="purged", limit=100)
    assert sorted(r.source_uri for r in records) == sorted(uris)

    async def clean() -> bool:
        census = await document_purge.residue(
            org,
            ns,
            uris,
            removed_doc_ids={r.source_uri: {r.doc_id} for r in records},
            removed_at={r.source_uri: r.changed_at for r in records if r.changed_at},
        )
        return not any(census.values())

    await eventually(clean, description="a zero census of the purged copies")
    for uri in uris:
        await _gone(ch_client, org, ns, uri)


async def test_a_disconnect_purges_every_copy_of_a_rolling_source_and_files_one_receipt(
    control_plane_url: str, ch_client: Any, mint_test_token: Any
) -> None:
    """Fails when a disconnect leaves a rolling source's copy readable or a row of it in
    a purged table past the purge, keeps a read receipt that names the source or one of
    its copies, deletes another document's, records a removal under another mechanism, or
    files no receipt or two."""
    org, ns = _scope("revpurge")
    api = _Api(control_plane_url, mint_test_token, org, ns)
    src = await _rolling_source(org, ns)
    uris = await _copies(org, ns, 3)
    other = str(uuid.uuid4())
    # A fetch's receipt names the source; a search hit's names only the copy's address.
    _seed_receipts(
        ch_client,
        org,
        ns,
        [
            (f"doc://{src.source_id}", "knowledge.get", src.source_id),
            (f"doc://{other}", "knowledge.get", other),
            (uris[0], "knowledge.search", ""),
            ("doc://handbook.md", "knowledge.search", ""),
        ],
    )
    before = datetime.now(UTC).replace(microsecond=0)

    await connected_accounts.disconnect(org, OWNER, "gdrive")
    entry = await _entry(src)
    assert entry is not None
    assert (entry.cause, entry.homes, entry.tag) == ("credential_revoked", (ns,), source_tag(NAME))
    assert entry.learned_at >= before - timedelta(seconds=1)
    assert entry.due_by == entry.learned_at + timedelta(seconds=settings.rolling_revocation_purge_s)
    # The stopped source is no longer listed: the list answers its purge to an admin of
    # the namespace, and to none of its readers.
    reader = mint_test_token(org=org, namespaces=[ns], roles=["viewer"], subject="vera@acme.com")
    (shown,) = _unlisted(control_plane_url, api.token, org, ns)
    assert (shown["name"], shown["revocation"]["state"]) == (NAME, "pending")
    assert shown["revocation"]["due_by"] == entry.due_by.isoformat()
    assert _unlisted(control_plane_url, reader, org, ns) == []

    done = await _purged(src)
    assert (done.purged, done.deferred, done.hold_ids) == (3, 0, ())
    assert done.done_at is not None and done.done_at <= done.due_by
    assert not any(api.live(u) for u in uris)
    await _nothing_left(ch_client, org, ns, uris)
    assert _receipt_keys(ch_client, org, ns) == [
        (table, key)
        for table in sorted((read_receipts.TABLE, read_receipts.PRIVATE_TABLE))
        for key in sorted((f"doc://{other}", "doc://handbook.md"))
    ]
    records = await document_removals.removals_where(org, ns, state="purged", limit=100)
    assert sorted((r.source_uri, r.cause, r.mechanism) for r in records) == sorted(
        (u, "credential_revoked", "revocation") for u in uris
    )
    (receipt,) = await _receipts_filed(ch_client, org, ns)
    assert (receipt["source"], receipt["source_id"], receipt["mechanism"]) == (
        NAME,
        src.source_id,
        "revocation",
    )
    assert (receipt["purged"], receipt["deferred"], receipt["late"]) == (3, 0, False)
    # Another pass finds nothing pending and files no second receipt; the finished purge
    # leaves the list, its receipt filed.
    assert not (await _leg(src)).any()
    assert len(await _receipts_filed(ch_client, org, ns)) == 1
    assert _unlisted(control_plane_url, api.token, org, ns) == []


async def test_a_worker_report_of_withdrawn_access_purges_an_assigned_sources_copies(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a source worker's commit that reports its access withdrawn queues no
    purge of a rolling assigned source, or when the leg leaves a copy its address prefix
    finds, a row of one in a purged table, or files no receipt or two."""
    org, worker, src, uris = await _rolling_assigned(
        control_plane_url, mint_test_token, ch_client, worker_source_org, "revaccess"
    )
    _access_revoked(control_plane_url, mint_test_token, worker, org)
    entry = await _entry(src)
    assert entry is not None
    assert (entry.cause, entry.prefix, entry.tag) == (
        "access_revoked",
        assigned_prefix(src.source_id),
        "",
    )
    assert all(u.startswith(entry.prefix) for u in uris)

    done = await _purged(src)
    assert (done.purged, done.deferred) == (len(uris), 0)
    await _nothing_left(ch_client, org, HOME, uris)
    (receipt,) = await _receipts_filed(ch_client, org, HOME)
    assert (receipt["source_id"], receipt["cause"], receipt["mechanism"]) == (
        src.source_id,
        "credential_revoked",
        "revocation",
    )
    assert not (await _leg(src)).any()
    assert len(await _receipts_filed(ch_client, org, HOME)) == 1


async def test_a_hold_defers_the_purge_of_its_copy_until_its_release(
    control_plane_url: str, ch_client: Any, mint_test_token: Any
) -> None:
    """Fails when a held copy is purged, when the hold answer does not count the deferral
    or a placement naming the source does not warn, or when the release leaves the copy."""
    org, ns = _scope("revhold")
    api = _Api(control_plane_url, mint_test_token, org, ns)
    src = await _rolling_source(org, ns, shared=True)
    held, free = await _copies(org, ns, 2)
    draft = api.ok(
        "knowledge.legal_hold.place",
        reason="Matter 2026-14",
        targets=[{"kind": "source", "value": NAME}],
        dry_run=True,
    )
    (warning,) = draft["warnings"]
    assert "rolling source" in warning and NAME in warning and "revocation" in warning
    placed = api.ok(
        "knowledge.legal_hold.place",
        reason="Matter 2026-14",
        targets=[{"kind": "document", "value": held}],
    )
    hold_id = str(placed["hold"]["hold_id"])

    assert await revocation_purge.queue(
        src, cause="credential_revoked", learned_at=datetime.now(UTC)
    )
    done = await _purged(src)
    assert (done.purged, done.deferred) == (1, 1)
    assert done.hold_ids == (int(hold_id.removeprefix("H-")),)
    assert api.live(held) and not api.live(free)
    got = api.ok("knowledge.legal_hold.get", hold_id=hold_id)
    assert got["hold"]["conflicts"]["revocation_purge"] == 1

    preview = api.ok("knowledge.legal_hold.release", hold_id=hold_id, dry_run=True)
    digest = preview["would_run"]["preview_sha256"]
    api.ok("knowledge.legal_hold.release", hold_id=hold_id, confirm=hold_id, preview_sha256=digest)
    leg = hold_release.LegResult()
    found = await legal_holds.held_set(org, ns)
    await hold_release.run_namespace(org, ns, found, start="", pass_id="p_leg", result=leg)
    removed = await document_removals.removals_where(
        org, ns, state="removed", cause="credential_revoked", limit=10
    )
    assert [r.source_uri for r in removed] == [held]
    with governance_journal.not_journalled("knowledge.document_purge"):
        batch = await document_removals.purge_batch(org, ns, removed, "p_release")
        counts = await purge_worker._record(batch, "p_release")
    assert counts["purged"] == 1
    assert not api.live(held)
    await _nothing_left(ch_client, org, ns, [held, free])


async def test_a_source_that_is_not_rolling_keeps_its_copies(
    control_plane_url: str, mint_test_token: Any
) -> None:
    """Fails when a source that is not rolling is queued, or when an entry whose source no
    longer reads rolling by the pass removes a copy rather than ending `not_rolling`."""
    org, ns = _scope("revnotroll")
    other = f"{ns}-b"
    api = _Api(control_plane_url, mint_test_token, org, other)
    attested = await _rolling_source(org, ns, attested=True)
    learned = datetime.now(UTC)
    assert not await revocation_purge.queue(
        attested, cause="credential_revoked", learned_at=learned
    )
    assert await _entry(attested) is None

    src = await _rolling_source(org, other)
    (uri,) = await _copies(org, other, 1)
    assert await revocation_purge.queue(src, cause="credential_revoked", learned_at=learned)
    # Attested with no window and stopped by the time the pass reads it: not rolling.
    await source_store.insert_source(dataclasses.replace(src, kind_options=_ATTESTED, active=False))
    await _leg(src)
    entry = await _entry(src)
    assert entry is not None and entry.state == "not_rolling"
    assert await document_removals.removals_where(org, other, state="removed", limit=10) == []
    assert api.live(uri)


async def test_a_pause_after_the_revocation_still_purges(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when the newer registry row a pause writes after the revocation cancels the
    purge: no turn read the upstream since, and a paused source takes none."""
    base = control_plane_url
    org, worker, src, uris = await _rolling_assigned(
        base, mint_test_token, ch_client, worker_source_org, "revpause"
    )
    _access_revoked(base, mint_test_token, worker, org)
    host = mint_test_token(
        org=org, namespaces=[HOME], roles=["admin"], subject=HOST, is_service_account=False
    )
    paused = _post(
        base,
        host,
        "knowledge.source.update",
        {"org": org, "namespace": HOME, "name": "notes", "paused": True},
    )
    assert paused.status_code == 200, paused.text[:300]
    row = await source_store.latest_source(org, HOME, "notes")
    assert row is not None and row.version > src.version

    done = await _purged(src)
    assert (done.purged, done.deferred) == (len(uris), 0)
    await _nothing_left(ch_client, org, HOME, uris)


async def test_a_source_read_again_cancels_its_purge(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when the copies of a source whose worker read its upstream again after the
    revocation, once assigned again, are walked: its turns write them as its own again."""
    base = control_plane_url
    org, worker, src, _ = await _rolling_assigned(
        base, mint_test_token, ch_client, worker_source_org, "revagain"
    )
    _access_revoked(base, mint_test_token, worker, org)
    entry = await _entry(src)
    assert entry is not None
    host = mint_test_token(
        org=org, namespaces=[HOME], roles=["admin"], subject=HOST, is_service_account=False
    )
    at = {"org": org, "namespace": HOME, "name": "notes"}
    moved = _post(
        base,
        host,
        "knowledge.source.worker_assign",
        {
            **at,
            "worker_subject": WORKER,
            "upstream_rights": "none",
            "reader": "pages",
            "ref": "notes-1",
            "generation": 1,
            "profile_digest": DIGEST,
            "selection": "selected",
            "items": [*_PAGES, {"id": "page-3"}],
        },
    )
    assert moved.status_code == 200 and moved.json()["changed"], moved.text[:300]
    # The report queued the retirement of the copies, which starts no turn until the
    # retirement worker clears it, once no upload of the ended turn can still land.
    queued = source_retirements.Retirement(
        org,
        HOME,
        "notes",
        src.source_id,
        src.kind,
        HOME,
        queued_at=datetime.now(UTC).isoformat(),
    )
    assert await source_retirements.pending(queued)
    await source_retirements.write(queued, pending=False)
    # A turn's stamp is to the second: the turn that reads again ends in a later one.
    await asyncio.sleep(max(0.0, (entry.learned_at - datetime.now(UTC)).total_seconds() + 1.0))
    turn = _claimed(base, worker, org)
    ended = _post(
        base,
        worker,
        _COMMIT,
        {**at, "claim": turn["claim"], "seq": 1, "done": True, "listing": "complete"},
    )
    assert ended.status_code == 200, ended.text[:300]
    await _leg(src)
    entry = await _entry(src)
    assert entry is not None and entry.state == "cancelled"
    for state in ("removed", "deferred", "purged"):
        assert (
            await document_removals.removals_where(
                org, HOME, state=state, cause="credential_revoked", limit=10
            )
            == []
        )
    api = _Api(base, mint_test_token, org, HOME)
    (listed,) = api.ok("knowledge.source.list")["sources"]
    assert listed["sync"]["revocation"]["state"] == "cancelled"


async def test_an_older_builds_retirement_page_never_reads_an_entry(ch_client: Any) -> None:
    """Fails when the rows an older build's retirement worker pages (its own prefix in the
    state table) take in a revocation entry, on which it would run a restorable
    retirement."""
    org, ns = _scope("revmixed")
    src = await _rolling_source(org, ns)
    await connected_accounts.disconnect(org, OWNER, "gdrive")
    entry = await _entry(src)
    assert entry is not None

    def keys(prefix: str) -> set[str]:
        rows = ch_client.query(
            "SELECT state_key FROM loom.code_index_state FINAL WHERE org = {o:String}"
            " AND startsWith(state_key, {p:String})",
            parameters={"o": org, "p": prefix},
        ).result_rows
        return {str(r[0]) for r in rows}

    assert keys(queue_store.PREFIX) == {entry.key}
    assert entry.key not in keys(source_retirements.PREFIX)
