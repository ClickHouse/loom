"""The rolling leg on the real schema: a Drive copy that reached its expire age without
being derived again is removed with cause `rolling_expired`, and one purge-worker batch
leaves no row of it in any table of `PURGED_TABLES`; `knowledge.restore` answers
`purged` with that cause in the copy's namespace and as for a missing document in
another. The same holds for a copy a removed source kept. The leg stamps the decisions
mined from a source before its window, and the decision cascade then purges the unpinned
one from every table and keeps the pinned one with its edge's quotes emptied. Removing a
rolling source queues the purge of every copy it wrote: one pass of the revocation leg
leaves no row of them in any purged table and files one `knowledge.source.copies_purged`
receipt with cause `source_removed`, which `audit.list` answers its namespace's admin.

A defect these fail on: a statement of the leg the schema refuses (the stale read, the
state read and write, the removal), a removal under another cause or mechanism, a copy
left in a table, a restore that answers another cause or answers in another namespace,
a removed source's copy left, a decision stamp the cascade does not act on, and a removal
that leaves a rolling source's copy or files no receipt.

Each case sweeps its own source in-process (`rolling_sweep.sweep`) and runs the purge
worker's batch on its own records, not a pass, so another test's sources and records are
left alone; the removal is the server's, and the revocation leg runs in this process over
the case's entry alone. Skips without LOOM_CH_HOST.
"""

from __future__ import annotations

import dataclasses
import time
import uuid
from collections import Counter
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.code.app.index.pass_budget import PassBudget
from server.knowledge.api.models_knowledge import KnowledgeRestoreInput, KnowledgeUpsertInput
from server.knowledge.app import document_removals, rolling_sweep, writes
from server.knowledge.app.restore import handle_knowledge_restore
from server.knowledge.domain import rolling
from server.knowledge.domain.removals import COPIES_PURGED, SOURCE_REMOVED
from server.knowledge.domain.sources import (
    SYNC_WORKER_ACTOR,
    KnowledgeSource,
    json_object,
    source_tag,
)
from server.knowledge.store import documents
from server.knowledge.store import sources as sources_store
from server.knowledge.workers import document_purge as purge_worker
from server.memory.app import decision_cascade
from server.memory.domain.provenance import pipeline_actor
from tests.integration import _lineage as lineage
from tests.integration._in_process import stores
from tests.integration._payloads import _post
from tests.integration._resources import unique_org
from tests.integration.test_decision_purge import _ids_left
from tests.integration.test_document_purge import _gone, _left
from tests.integration.test_revocation_purge import (
    _entry,
    _nothing_left,
    _purged,
    _receipts_filed,
)

NAME = "drive"
EXPIRE = rolling.Rolling(rolling.DEFAULT_DAYS, True).expire_age  # 27 days


@pytest.fixture(autouse=True)
async def _stores() -> AsyncIterator[None]:
    """Each case's in-process store calls, on the loop the tests share."""
    async with stores():
        yield


def _now() -> datetime:
    return datetime.now(UTC).replace(microsecond=0)


async def _source(org: str, ns: str, *, since: datetime) -> KnowledgeSource:
    """A shared Drive source registered in `ns` whose window began at `since`, as the
    registry reads it back."""
    src = KnowledgeSource(
        org=org, namespace=ns, name=NAME, kind="gdrive", source_id=str(uuid.uuid4())
    )
    await sources_store.insert_source(src)
    await sources_store.write_state(
        org,
        ns,
        NAME,
        source_id=src.source_id,
        state_value="",
        detail={rolling.SINCE_KEY: since.isoformat()},
    )
    return await _latest(org, ns)


async def _latest(org: str, ns: str) -> KnowledgeSource:
    stored = await sources_store.latest_source(org, ns, NAME)
    assert stored is not None
    return stored


async def _copy(org: str, ns: str, uri: str, *, derived: datetime) -> None:
    """The source's copy at `uri`, derived at `derived`, as the sync worker writes it."""
    with pipeline_actor(SYNC_WORKER_ACTOR):
        out = await writes.handle_knowledge_upsert(
            KnowledgeUpsertInput(
                org=org,
                namespace=ns,
                source_uri=uri,
                content="The launch moves to the second week of the quarter.",
                title="Launch plan",
                tags=["source-kind:design_doc", source_tag(NAME)],
                metadata={
                    "source_kind": "gdrive",
                    "source_name": NAME,
                    "source_revision": "2026-01-01T00:00:00.000Z",
                    "ingested_from": f"file-{uuid.uuid4().hex[:8]}",
                    "source_terms": rolling.TERMS,
                    "derived_at": derived.isoformat(),
                },
                source_class="imported",
            ),
            review_route="internal:source-sync",
        )
    assert out.written, out


async def _sweep(src: KnowledgeSource) -> rolling_sweep.Tally:
    now = time.monotonic()
    with pipeline_actor(SYNC_WORKER_ACTOR):
        return await rolling_sweep.sweep(src, budget=PassBudget(now, now + 120))


async def _purge(org: str, ns: str) -> tuple[int, int, int]:
    """The purge worker's batch over the namespace's removed records, purged and
    recorded: (purged, left, deferred)."""
    removed = await document_removals.removals_where(org, ns, state="removed", limit=100)
    batch = await document_removals.purge_batch(org, ns, removed, "p_rl")
    counts = await purge_worker._record(batch, "p_rl")
    return counts["purged"], counts["left"], counts["deferred"]


async def _restore(org: str, ns: str, uri: str) -> tuple[bool, str, str]:
    out = await handle_knowledge_restore(
        KnowledgeRestoreInput(org=org, namespace=ns, source_uri=uri)
    )
    return out.restored, out.reason, out.purge_cause


async def _expired_and_purged(ch_client: Any, src: KnowledgeSource, uri: str) -> None:
    """One sweep removes the copy, one purge batch leaves no row of it, and a restore
    answers the cause in its namespace alone."""
    org, ns = src.org, src.namespace
    tally = await _sweep(src)
    assert tally.purged_unrederived == 1 and tally.deferred == 0
    assert await documents.get_one(org, ns, uri) is None
    (record,) = await document_removals.removals_where(org, ns, state="removed", limit=10)
    assert (record.cause, record.mechanism, record.source_name) == (
        "rolling_expired",
        "retention",
        NAME,
    )
    assert {"documents", "chunks"} <= set(_left(ch_client, org, ns, uri))
    assert await _purge(org, ns) == (1, 0, 0)
    await _gone(ch_client, org, ns, uri)
    assert await _restore(org, ns, uri) == (False, "purged", "rolling_expired")
    # A caller of another namespace learns nothing of the address.
    assert await _restore(org, f"{ns}-other", uri) == (False, "not_found", "")


async def test_a_copy_not_derived_again_leaves_every_table_by_its_window(ch_client: Any) -> None:
    org, ns = unique_org("rolling"), f"rl-{uuid.uuid4().hex[:6]}"
    src = await _source(org, ns, since=_now() - timedelta(days=60))
    uri = "https://docs.example.com/document/d/launch-plan/edit"
    await _copy(org, ns, uri, derived=_now() - EXPIRE)
    fresh = "https://docs.example.com/document/d/pricing/edit"
    await _copy(org, ns, fresh, derived=_now() - timedelta(days=2))
    await _expired_and_purged(ch_client, src, uri)
    # A copy within its window stays, and the sweep recorded what it found.
    assert await documents.get_one(org, ns, fresh) is not None
    states = await sources_store.read_states(org, ns, {NAME: src.source_id}, maps=True)
    detail = json_object(states[NAME]["detail"])
    assert detail[rolling.PURGED_KEY] == 1 and detail[rolling.EXPIRY_SWEPT_KEY]
    assert timedelta(days=2) <= timedelta(seconds=detail[rolling.MAX_AGE_KEY]) < EXPIRE


async def test_a_removed_sources_kept_copy_leaves_every_table_by_its_window(
    ch_client: Any,
) -> None:
    org, ns = unique_org("rolling"), f"rl-{uuid.uuid4().hex[:6]}"
    src = await _source(org, ns, since=_now() - timedelta(days=60))
    uri = "https://docs.example.com/document/d/roadmap/edit"
    await _copy(org, ns, uri, derived=_now() - EXPIRE)
    # Removed with its documents kept: no turn reaches the source again.
    await sources_store.insert_source(dataclasses.replace(src, active=False))
    removed = await _latest(org, ns)
    assert not removed.active
    await _expired_and_purged(ch_client, removed, uri)


async def test_the_decisions_mined_before_the_window_go_and_a_pinned_one_loses_its_quote(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.settings import settings

    monkeypatch.setattr(settings, "decision_cascade_enabled", True)
    org, ns = unique_org("rolling"), f"rl-{uuid.uuid4().hex[:6]}"
    src = await _source(org, ns, since=_now() - timedelta(hours=7))
    uri = "https://docs.example.com/document/d/launch/edit"
    await _copy(org, ns, uri, derived=_now() - timedelta(hours=1))
    keys = {}
    for section, outcome in (
        ("Launch", "We launch in the second week."),
        ("Price", "The price stays at the list price."),
    ):
        key = await lineage.record_as_extractor(
            org, ns, f"knowledge:{ns}/{uri}#{section}", f"launch {section.lower()}", outcome
        )
        tags = {"_tags": [source_tag(NAME)]}
        await lineage.record_mined(org, ns, key, ns, uri, section, outcome, tags)
        keys[section] = key
    gone, pinned = keys["Launch"], keys["Price"]
    await lineage.pin(org, ns, pinned)
    gone_id = (await lineage.rows(org, ns))[gone]["memory_id"]

    tally = await _sweep(src)
    assert tally.decisions_marked == 2
    stamped = {e["memory_key"]: e for e in await lineage.edges(org, namespace=ns)}
    assert {e["cause"] for e in stamped.values()} == {"rolling_expired"}
    for _ in range(30):
        await lineage.projected(org, ns)
        await decision_cascade.cascade_namespace(org, ns, [ns], Counter())
        states = {e["memory_key"]: e for e in await lineage.edges(org, namespace=ns)}
        if states[gone]["state"] == "deleted":
            break
    assert (states[gone]["state"], states[gone]["cause"], states[gone]["quotes"]) == (
        "deleted",
        "rolling_expired",
        "[]",
    )
    assert gone not in await lineage.rows(org, ns)
    assert await _ids_left(org, ns, gone, [gone_id]) == {}
    # The pinned decision stays, its edge kept (or released once its document stays
    # live) with no quote of the copy.
    kept = states[pinned]
    assert kept["state"] in ("kept", "live") and kept["quotes"] == "[]"
    assert pinned in await lineage.rows(org, ns)
    assert (await lineage.rows(org, ns))[pinned]["tombstoned_at"] is None


async def test_a_removal_purges_every_copy_of_a_rolling_source_with_one_receipt(
    control_plane_url: str, ch_client: Any, mint_test_token: Any
) -> None:
    """Fails when removing a rolling source queues no purge, leaves a copy or a row of one
    in a purged table past the revocation leg, records a removal under another cause or
    mechanism, or files no receipt, two, or one `audit.list` does not answer the
    namespace's admin under `copies_purged`."""
    org, ns = unique_org("rolling"), f"rl-{uuid.uuid4().hex[:6]}"
    src = await _source(org, ns, since=_now() - timedelta(days=3))
    uris = [f"https://docs.example.com/document/d/deck-{i}/edit" for i in range(3)]
    for uri in uris:
        await _copy(org, ns, uri, derived=_now() - timedelta(days=1))
    admin = mint_test_token(org=org, namespaces=[ns], roles=["admin"], subject="ada@acme.com")
    at = {"org": org, "namespace": ns}

    removed = _post(
        control_plane_url, admin, "knowledge.source.remove", {**at, "name": NAME, "confirm": NAME}
    )
    assert removed.status_code == 200, removed.text[:300]
    assert removed.json()["copies"] == "purging", removed.text[:300]
    entry = await _entry(src)
    assert entry is not None
    assert (entry.cause, entry.removal_cause, entry.homes) == (
        SOURCE_REMOVED,
        SOURCE_REMOVED,
        (ns,),
    )

    done = await _purged(src)
    assert (done.purged, done.deferred, done.hold_ids) == (3, 0, ())
    await _nothing_left(ch_client, org, ns, uris)
    records = await document_removals.removals_where(org, ns, state="purged", limit=100)
    assert sorted((r.source_uri, r.cause, r.mechanism) for r in records) == sorted(
        (uri, SOURCE_REMOVED, SOURCE_REMOVED) for uri in uris
    )
    (receipt,) = await _receipts_filed(ch_client, org, ns)
    assert (receipt["source"], receipt["source_id"], receipt["cause"], receipt["purged"]) == (
        NAME,
        src.source_id,
        SOURCE_REMOVED,
        3,
    )
    # The list Audit log → Erasures → Source purges reads.
    listed = _post(control_plane_url, admin, "audit.list", {**at, "event_type": COPIES_PURGED})
    assert listed.status_code == 200, listed.text[:300]
    (row,) = listed.json()["rows"]
    assert json_object(row["subject"])["source"] == NAME
