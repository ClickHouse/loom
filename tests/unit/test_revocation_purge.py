"""The revocation purge of a rolling source, on fakes of its stores: what queues an entry,
what one leg removes and purges, the receipt it files, and what keeps an entry pending."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
from collections import Counter
from collections.abc import AsyncIterator, Sequence
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import context as auth_context
from server.auth import reach
from server.auth.jwt import AuthInfo
from server.core import ch, pg
from server.core.datetimes import UNIX_EPOCH
from server.core.principals import actor_for
from server.erasure.app import handlers as erasure_handlers
from server.erasure.app import receipt_markers
from server.insights.app import audit as audit_app
from server.insights.store.audit import AuditRow
from server.knowledge.app import catalog, document_removals, mirrors
from server.knowledge.app import revocation_purge as rp
from server.knowledge.app.removal_audit import address_sha256
from server.knowledge.domain import modes, removals
from server.knowledge.domain.assigned_source import assigned_prefix
from server.knowledge.domain.legal_holds import HeldSet, HoldsUnreadable
from server.knowledge.domain.removals import Removal
from server.knowledge.domain.sources import (
    MIRRORED_ACCESS,
    KnowledgeSource,
    source_id_tag,
    source_tag,
)
from server.knowledge.store import revocation_queue
from server.knowledge.store.document_purge import PurgeResult
from server.knowledge.store.revocation_queue import PendingPage, Revocation
from server.knowledge.workers import source_governance as governance
from server.observability import metrics_gauges
from server.operations.base import Role
from server.settings import settings

ORG, NS, MIRROR = "acme", "eng", "eng-mirror"
LEARNED = datetime(2026, 4, 1, 9, 0, tzinfo=UTC)
HOLD = 3


def _src(**changed: Any) -> KnowledgeSource:
    fields: dict[str, Any] = {
        "org": ORG,
        "namespace": NS,
        "name": "notes",
        "kind": "gdrive",
        "source_id": "s-1",
        "credential_mode": "connected",
        "owner_subject": "u-1",
    }
    return KnowledgeSource(**(fields | changed))


def _assigned(**changed: Any) -> KnowledgeSource:
    """The source as a worker source assigned in its namespace."""
    return _src(credential_mode="worker", worker_subject="agent:w", **changed)


def _turn(status: str, verified: datetime) -> dict[str, Any]:
    """The sync state a worker source's last turn left: its status, and when a turn last
    ended without an error."""
    return {"status": status, "verified_at": verified.isoformat()}


class World:
    """The stores the purge reads and writes: the queue, the source's copies at each home
    and their removal records, the holds, the source's sync state, the audit log and the
    read receipts; `order` the purges and record writes in the order they ran, and
    `lease` the namespace's sources lease."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.src: KnowledgeSource | None = _src()
        self.rolling: bool | None = True
        self.mode_reads = 0
        self.homes: tuple[str, ...] = (NS,)
        self.tag = source_id_tag("s-1")
        self.queue: dict[str, Revocation] = {}
        self.writes: list[Revocation] = []
        self.fail_done_write = False
        self.copies: dict[str, list[str]] = {}
        self.held: set[str] = set()
        self.residue: set[str] = set()  # addresses whose purge does not read clean
        self.records: dict[tuple[str, str], Removal] = {}  # (home, address) -> its record
        self.holds_unreadable = False
        self.audits: list[tuple[str, str, str, dict[str, Any]]] = []
        self.removed_calls: list[dict[str, Any]] = []
        self.purge_dues: list[datetime | None] = []
        self.windows: list[tuple[str, datetime]] = []  # (home, due_by) of each window pulled in
        self.order: list[str] = []
        self.pg = False
        self.fail_record = False
        self.pages = 0
        self.receipts_deleted: list[tuple[str, str, str]] = []
        # (namespace, addresses, recalled only) of each delete of receipts by address
        self.receipts_at: list[tuple[str, list[str], bool]] = []
        # the removal id of the audit chain's markers each receipt delete writes first
        self.marked: list[str] = []
        self.walk_bounds: list[datetime] = []  # each copy walk's deletion bound
        self.own_docs: set[str] = set()  # addresses where the source's namespace holds a document
        self.now = LEARNED + timedelta(minutes=20)
        self.clock = 0.0
        self.slice_cost = 0.0  # seconds each removed slice takes on the pass clock
        self.mutations = 0  # unfinished mutations of the purged tables
        self.mutation_reads: list[bool] = []  # each read's `postings`
        self.purge_holds_unread = False
        self.state: dict[str, Any] = {}  # the source's sync state
        self.state_unread = False
        self.lease = asyncio.Lock()
        self.journals: list[tuple[str, dict[str, Any]]] = []  # (namespace, body) of each record
        self.count_reads = 0  # reads of the records' state counts
        monkeypatch.setattr(settings, "rolling_revocation_purge_s", 3600)
        monkeypatch.setattr(rp, "is_rolling", self.is_rolling)
        monkeypatch.setattr(rp, "_copies_of", self.copies_of)
        monkeypatch.setattr(rp, "utc_now", lambda: self.now)
        monkeypatch.setattr(rp, "time", SimpleNamespace(monotonic=lambda: self.clock))
        q = rp.queue_store
        monkeypatch.setattr(q, "of_sources", self.of_sources)
        monkeypatch.setattr(q, "write", self.write)
        monkeypatch.setattr(q, "pending_page", self.pending_page)
        monkeypatch.setattr(q, "pending_count", self.pending_count)
        monkeypatch.setattr(q, "held_page", self.held_page)
        monkeypatch.setattr(q, "receipt_filed", self.receipt_filed)
        monkeypatch.setattr(rp.audit, "emit", self.emit)
        monkeypatch.setattr(rp.audit, "emit_strict", self.emit)
        monkeypatch.setattr(rp.sources_store, "latest_source", self.latest_source)
        monkeypatch.setattr(rp.sources_store, "read_states", self.read_states)
        monkeypatch.setattr(rp.source_ops, "sources_lease", self.sources_lease)
        monkeypatch.setattr(rp.legal_holds, "held_set", self.held_set)
        monkeypatch.setattr(rp.sources_store, "sync_copies", self.sync_copies)
        monkeypatch.setattr(rp.purge_store, "unfinished_mutations", self.unfinished_mutations)
        monkeypatch.setattr(rp.purge_store, "close_vector_window_by", self.close_window)
        monkeypatch.setattr(document_removals, "privacy_remove", self.privacy_remove)
        monkeypatch.setattr(document_removals, "purge_batch", self.purge_batch)
        monkeypatch.setattr(document_removals, "record_purged", self.record_purged)
        monkeypatch.setattr(pg, "enabled", lambda: self.pg)
        s = rp.removals_store
        monkeypatch.setattr(s, "records_of_cause", self.records_of_cause)
        monkeypatch.setattr(s, "removals_where", self.removals_where)
        monkeypatch.setattr(s, "state_counts", self.state_counts)
        monkeypatch.setattr(s, "changed_since", self.changed_since)
        monkeypatch.setattr(s, "deferring_holds", self.deferring_holds)
        monkeypatch.setattr(s, "source_addresses", self.source_addresses)
        monkeypatch.setattr(rp.receipts, "delete_for_source", self.delete_receipts)
        monkeypatch.setattr(rp.document_state, "head_facts", self.head_facts)
        monkeypatch.setattr(rp.receipts, "delete_for_addresses", self.delete_receipts_at)
        monkeypatch.setattr(rp.governance_journal, "removal", self.journal)

    async def is_rolling(self, src: KnowledgeSource) -> bool | None:
        self.mode_reads += 1
        return self.rolling

    async def copies_of(self, src: KnowledgeSource) -> tuple[tuple[str, ...], str, str]:
        return self.homes, self.tag, ""

    async def of_sources(self, org: str, ns: str, ids: list[str]) -> dict[str, Revocation]:
        return {i: self.queue[i] for i in ids if i in self.queue}

    async def write(self, item: Revocation) -> None:
        if item.state == "done" and self.fail_done_write:
            self.fail_done_write = False
            raise RuntimeError("queue write lost")
        self.queue[item.source_id] = item
        self.writes.append(item)

    def _pending(self, after: tuple[str, str, str]) -> list[Revocation]:
        found = [e for e in self.queue.values() if e.state == "pending"]
        found = [e for e in found if (e.org, e.namespace, e.key) > after]
        return sorted(found, key=lambda e: (e.org, e.namespace, e.key))

    async def pending_page(self, after: tuple[str, str, str]) -> PendingPage:
        self.pages += 1
        page = self._pending(after)[: rp.queue_store.PAGE_SIZE]
        last = (page[-1].org, page[-1].namespace, page[-1].key) if page else after
        return PendingPage(page, len(page), last)

    async def pending_count(self, after: tuple[str, str, str]) -> int:
        return len(self._pending(after))

    async def held_page(self, after: tuple[str, str, str]) -> PendingPage:
        held = [e for e in self.queue.values() if e.state == "done" and e.deferred > 0]
        page = sorted(
            (e for e in held if (e.org, e.namespace, e.key) > after),
            key=lambda e: (e.org, e.namespace, e.key),
        )[: rp.queue_store.PAGE_SIZE]
        last = (page[-1].org, page[-1].namespace, page[-1].key) if page else after
        return PendingPage(page, len(page), last)

    async def receipt_filed(self, item: Revocation) -> bool:
        return any(
            s["source_id"] == item.source_id and s["learned_at"] == item.learned_at.isoformat()
            for s in self.receipts()
        )

    async def emit(
        self, event: str, *, namespace: str, actor: str, subject: dict[str, Any], **_: Any
    ) -> None:
        self.audits.append((event, namespace, actor, subject))

    async def latest_source(self, org: str, ns: str, name: str) -> KnowledgeSource | None:
        return self.src

    async def read_states(
        self, org: str, ns: str, sources: dict[str, str]
    ) -> dict[str, dict[str, str]]:
        if self.state_unread:
            raise RuntimeError("state unread")
        return {n: {"state_value": "", "detail": json.dumps(self.state)} for n in sources}

    @contextlib.asynccontextmanager
    async def sources_lease(self, org: str, ns: str) -> AsyncIterator[None]:
        async with self.lease:
            yield

    async def held_set(self, org: str, ns: str) -> HeldSet:
        if self.holds_unreadable:
            raise HoldsUnreadable("unread")
        return HeldSet(sources={}, docs={u: (HOLD,) for u in self.held})

    async def sync_copies(
        self, org: str, ns: str, *, since: datetime, live: bool, after: str, limit: int, **_: Any
    ) -> list[tuple[str, str]]:
        assert live
        self.walk_bounds.append(since)
        return [(u, "") for u in sorted(self.copies.get(ns, ())) if u > after][:limit]

    async def unfinished_mutations(self, *, postings: bool) -> int:
        self.mutation_reads.append(postings)
        return self.mutations

    async def close_window(self, org: str, ns: str, due_by: datetime, *, actor: str) -> None:
        assert actor == rp.REVOCATION_ACTOR
        self.windows.append((ns, due_by))

    async def privacy_remove(
        self, org: str, ns: str, uris: Sequence[str], **kw: Any
    ) -> SimpleNamespace:
        self.removed_calls.append({"home": ns, "uris": list(uris), **kw})
        self.clock += self.slice_cost
        removed, deferred = [], []
        for u in uris:
            open_ = self.records.get((ns, u))
            if open_ is not None and open_.state in ("purged", "deferred"):
                continue
            held = u in self.held
            self.records[ns, u] = self._record(u, kw["cause"], held, kw["pass_id"], self.now)
            self.records[ns, u] = dataclasses.replace(
                self.records[ns, u], mechanism=kw["decided"].mechanism
            )
            (deferred if held else removed).append(u)
        return SimpleNamespace(removed=removed, deferred=deferred)

    @staticmethod
    def _record(u: str, cause: str, held: bool, pass_id: str, at: datetime) -> Removal:
        return Removal(
            removal_id=f"r-{u}",
            kind="privacy",
            cause=cause,
            state="deferred" if held else "removed",
            source_name="notes",
            item_type="other_document",
            item_time=None,
            hold_ids=(HOLD,) if held else (),
            pass_id=pass_id,
            source_uri=u,
            address_sha256=address_sha256(u),
            changed_at=at,
        )

    def _of(self, ns: str, cause: str = "") -> list[Removal]:
        return [
            r for (h, _), r in self.records.items() if h == ns and r.cause in (cause or r.cause)
        ]

    async def records_of_cause(
        self, org: str, ns: str, hashes: Sequence[str], cause: str
    ) -> dict[str, Removal]:
        return {r.address_sha256: r for r in self._of(ns, cause) if r.address_sha256 in hashes}

    async def purge_batch(
        self, org: str, ns: str, records: list[Removal], pass_id: str, *, due_by: datetime
    ) -> document_removals.Purged:
        self.purge_dues.append(due_by)
        self.order.append("purge")
        if self.purge_holds_unread:
            return document_removals.Purged(org, ns, deferred=len(records), holds_unread=True)
        done = PurgeResult([r.source_uri for r in records], [], 0)
        return document_removals.Purged(org, ns, list(records), done)

    async def record_purged(
        self, batch: document_removals.Purged, pass_id: str
    ) -> tuple[int, int, int]:
        if self.fail_record:
            raise RuntimeError("records unwritten")
        self.order.append("record")
        purged = 0
        for r in batch.group:
            if r.source_uri not in self.residue:
                self.records[batch.namespace, r.source_uri] = dataclasses.replace(r, state="purged")
                purged += 1
        return purged, len(batch.group) - purged, 0

    async def removals_where(
        self,
        org: str,
        ns: str,
        *,
        state: str,
        cause: str,
        after: tuple[str, str],
        limit: int,
        **_: Any,
    ) -> list[Removal]:
        found = sorted(
            (r for r in self._of(ns, cause) if r.state == state),
            key=lambda r: (r.address_sha256, r.removal_id),
        )
        return [r for r in found if (r.address_sha256, r.removal_id) > after][:limit]

    def _since(self, ns: str, cause: str, since: datetime) -> list[Removal]:
        return [r for r in self._of(ns, cause) if r.changed_at and r.changed_at >= since]

    async def state_counts(
        self, org: str, ns: str, *, cause: str, since: datetime, **_: Any
    ) -> dict[str, int]:
        self.count_reads += 1
        return dict(Counter(r.state for r in self._since(ns, cause, since)))

    async def changed_since(
        self, org: str, namespaces: Sequence[str], *, cause: str, since: datetime, **_: Any
    ) -> bool:
        return any(self._since(ns, cause, since) for ns in namespaces)

    async def deferring_holds(
        self, org: str, ns: str, *, cause: str, since: datetime, **_: Any
    ) -> tuple[int, ...]:
        found = {
            h for r in self._since(ns, cause, since) if r.state == "deferred" for h in r.hold_ids
        }
        return tuple(sorted(found))

    async def source_addresses(
        self,
        org: str,
        ns: str,
        *,
        cause: str,
        since: datetime,
        after: str,
        limit: int,
        states: Sequence[str] = (),
        **_: Any,
    ) -> list[tuple[str, str]]:
        found = sorted(
            {
                (r.address_sha256, r.source_uri)
                for r in self._since(ns, cause, since)
                if not states or r.state in states
            }
        )
        return [a for a in found if a[0] > after][:limit]

    async def head_facts(self, org: str, ns: str, uris: Sequence[str]) -> dict[str, Any]:
        assert ns == NS and ch.decision_reads_var.get()
        return {u: SimpleNamespace(deleted=False) for u in uris if u in self.own_docs}

    async def delete_receipts(
        self, org: str, ns: str, source_id: str, *, mark: receipt_markers.Revoked
    ) -> None:
        self.marked.append(mark.removal_id)
        self.receipts_deleted.append((org, ns, source_id))

    async def delete_receipts_at(
        self,
        org: str,
        ns: str,
        uris: Sequence[str],
        *,
        mark: receipt_markers.Revoked,
        recalled_only: bool = False,
    ) -> None:
        self.marked.append(mark.removal_id)
        self.receipts_at.append((ns, list(uris), recalled_only))

    @contextlib.asynccontextmanager
    async def journal(
        self, path: str, *, namespace: str, body: Any, **_: Any
    ) -> AsyncIterator[list[str]]:
        bodies = [body] if isinstance(body, dict) else body
        self.journals += [(namespace, b) for b in bodies]
        yield []

    def entry(self) -> Revocation:
        return self.queue["s-1"]

    def receipts(self) -> list[dict[str, Any]]:
        return [s for e, _, _, s in self.audits if e == removals.COPIES_PURGED]


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    return World(monkeypatch)


async def _queued(world: World, *copies: str, cause: Any = "credential_revoked") -> None:
    world.copies = {NS: list(copies)}
    assert await rp.queue(_src(), cause=cause, learned_at=LEARNED)


def _finish_after_purge(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """Move the clock a second past each write of purged records: a finish reads the time
    after the purge it follows, so its records changed before the finish began."""
    record = world.record_purged

    async def recorded(batch: Any, pass_id: str) -> tuple[int, int, int]:
        answer = await record(batch, pass_id)
        world.now += timedelta(seconds=1)
        return answer

    monkeypatch.setattr(document_removals, "record_purged", recorded)


def _receipt(**changed: Any) -> dict[str, Any]:
    fields: dict[str, Any] = {
        "source": "notes",
        "source_id": "s-1",
        "kind": "gdrive",
        "cause": "credential_revoked",
        "mechanism": "revocation",
        "removed": 1,
        "deferred": 0,
        "done_at": "2026-04-01T09:20:00+00:00",
        "learned_at": "2026-04-01T09:00:00+00:00",
        "due_by": "2026-04-01T10:00:00+00:00",
        "late": False,
        "purged": 1,
    }
    return removals.receipt_subject(**(fields | changed))


async def test_queue_writes_an_entry_due_by_the_setting_once(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the due time is not the learned time plus the setting, when a second
    trigger moves an entry still pending, or when the learned row is not written by the
    trigger's principal, with times to the second as every answer gives them."""
    caller = SimpleNamespace(
        subject="ada", org=ORG, wields_platform_admin=False, is_service_account=False, act=None
    )
    monkeypatch.setattr(auth_context, "current_auth", lambda: caller)
    world.copies = {NS: ["drive/a"]}
    assert await rp.queue(
        _src(), cause="credential_revoked", learned_at=LEARNED.replace(microsecond=123456)
    )
    entry = world.entry()
    assert (entry.state, entry.learned_at, entry.mode_read) == ("pending", LEARNED, True)
    assert entry.due_by == LEARNED + timedelta(seconds=3600)
    assert (entry.tag, entry.prefix, entry.homes) == (source_id_tag("s-1"), "", (NS,))
    later = LEARNED + timedelta(hours=1)
    assert not await rp.queue(_src(), cause="access_revoked", learned_at=later)
    assert world.entry().learned_at == LEARNED and len(world.writes) == 1
    ((event, ns, actor, subject),) = world.audits
    assert (event, ns, actor) == (rp.LEARNED, NS, actor_for("ada", is_service_account=False))
    assert subject == {
        "source": "notes",
        "source_id": "s-1",
        "cause": "credential_revoked",
        "due_by": "2026-04-01T10:00:00+00:00",
    }


async def test_a_revocation_from_a_newer_row_moves_the_pending_entry_to_it(
    world: World,
) -> None:
    """Fails when a revocation from a newer row, the source assigned again and revoked
    again before the pass reads its entry, is not taken by the entry, moves the entry's
    time or its walk, files a second learned row, or cancels the purge."""
    world.copies = {NS: ["drive/a"]}
    assert await rp.queue(_src(version=1), cause="access_revoked", learned_at=LEARNED)
    world.queue["s-1"] = dataclasses.replace(world.entry(), after_uri="drive/0")
    later = LEARNED + timedelta(minutes=10)
    assert await rp.queue(_src(version=2), cause="access_revoked", learned_at=later)
    entry = world.entry()
    assert (entry.row_version, entry.learned_at, entry.after_uri) == (2, LEARNED, "drive/0")
    assert entry.due_by == LEARNED + timedelta(seconds=3600)
    assert [a for a in world.audits if a[0] == rp.LEARNED] == world.audits[:1]
    world.src = _src(version=2)
    tally = await rp.run_leg(stop_at=1000.0)
    assert (tally.cancelled, tally.done) == (0, 1)
    assert [c["uris"] for c in world.removed_calls] == [["drive/a"]]


async def test_a_move_to_a_newer_row_adds_the_homes_it_reaches(world: World) -> None:
    """Fails when a source revoked, assigned again with access that syncs to its
    namespace's mirror and revoked again before the pass keeps only its first homes, so
    the mirror's copies are never walked and the entry ends `done` while they remain."""
    world.copies = {NS: ["drive/a"]}
    assert await rp.queue(_src(version=1), cause="access_revoked", learned_at=LEARNED)
    world.homes = (MIRROR, NS)  # the newer row's, in its own order
    world.copies[MIRROR] = ["drive/b#s-1"]
    assert await rp.queue(_src(version=2), cause="access_revoked", learned_at=LEARNED)
    assert world.entry().homes == (NS, MIRROR)
    world.src = _src(version=2)
    tally = await rp.run_leg(stop_at=1000.0)
    assert (tally.done, world.entry().state) == (1, "done")
    assert [(c["home"], c["uris"]) for c in world.removed_calls] == [
        (NS, ["drive/a"]),
        (MIRROR, ["drive/b#s-1"]),
    ]


def _revoked_again_during(world: World, step: Any) -> Any:
    """`step` of the world that first moves the entry to a newer row whose homes add the
    mirror, as a revocation of the source assigned again with mirrored access does."""

    async def moved(*args: Any, **kw: Any) -> Any:
        if world.src is not None and world.src.version == 1:
            world.src, world.homes = _src(version=2), (NS, MIRROR)
            assert await rp.queue(world.src, cause="access_revoked", learned_at=LEARNED)
        return await step(*args, **kw)

    return moved


async def test_a_home_added_while_the_leg_walks_the_entry_is_walked_too(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a home a revocation from a newer row adds while the leg walks the entry
    is left unwalked by an entry written `done`."""
    world.copies = {NS: ["drive/a"], MIRROR: ["drive/b#s-1"]}
    world.src = _src(version=1)
    assert await rp.queue(world.src, cause="access_revoked", learned_at=LEARNED)
    remove = _revoked_again_during(world, world.privacy_remove)
    monkeypatch.setattr(document_removals, "privacy_remove", remove)
    tally = await rp.run_leg(stop_at=1000.0)
    assert (tally.done, world.entry().homes) == (1, (NS, MIRROR))
    assert [c["home"] for c in world.removed_calls] == [NS, MIRROR]


async def test_a_home_added_after_the_walk_keeps_the_entry_pending_and_behind(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a home a revocation from a newer row adds after the entry's walk ended,
    while the pass writes its records, is left unwalked by an entry written `done`, or
    when the finish that finds it does not mark the pass behind."""
    world.copies = {NS: ["drive/a"], MIRROR: ["drive/b#s-1"]}
    world.src = _src(version=1)
    assert await rp.queue(world.src, cause="access_revoked", learned_at=LEARNED)
    record = _revoked_again_during(world, world.record_purged)
    monkeypatch.setattr(document_removals, "record_purged", record)
    tally = await rp.run_leg(stop_at=1000.0)
    assert (tally.done, tally.pending, tally.behind) == (0, 1, True)
    assert world.entry().state == "pending" and world.receipts() == []
    tally = await rp.run_leg(stop_at=1000.0)
    assert (tally.done, world.entry().state) == (1, "done")
    # The next pass goes on from the stored walk: the mirror alone is left.
    assert [c["home"] for c in world.removed_calls] == [NS, MIRROR]


async def test_the_walk_keeps_a_move_to_a_newer_row_made_while_it_ran(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the leg writes its walk position from the entry it read before a
    revocation from a newer row moved the stored entry (`queue`), undoing the move, or
    when the next pass does not finish the purge from that position."""
    world.copies = {NS: [f"drive/{n:03}" for n in range(rp.PURGE_SLICE + 1)]}
    world.src = _src(version=1)
    assert await rp.queue(world.src, cause="access_revoked", learned_at=LEARNED)
    remove = world.privacy_remove

    async def revoked_again(org: str, ns: str, uris: Sequence[str], **kw: Any) -> Any:
        if world.src is not None and world.src.version == 1:
            world.src = _src(version=2)
            later = LEARNED + timedelta(minutes=5)
            assert await rp.queue(world.src, cause="access_revoked", learned_at=later)
        return await remove(org, ns, uris, **kw)

    monkeypatch.setattr(document_removals, "privacy_remove", revoked_again)
    world.slice_cost = 10.0
    tally = await rp.run_leg(stop_at=10.0)
    entry = world.entry()
    walked = f"drive/{rp.PURGE_SLICE - 1:03}"
    assert tally.pending == 1 and (entry.row_version, entry.after_uri) == (2, walked)
    world.slice_cost = 0.0
    tally = await rp.run_leg(stop_at=1000.0)
    assert (tally.cancelled, world.entry().state) == (0, "done")


async def test_a_trigger_without_a_principal_names_the_purge_actor(world: World) -> None:
    await _queued(world, "drive/a")
    ((_, _, actor, _),) = world.audits
    assert actor == rp.REVOCATION_ACTOR


async def test_a_source_that_is_not_rolling_is_not_queued(world: World) -> None:
    world.rolling = False
    assert not await rp.queue(_src(), cause="credential_revoked", learned_at=LEARNED)
    assert world.writes == [] and world.audits == []


async def test_a_source_whose_mode_is_unread_is_queued(world: World) -> None:
    """Fails when a mode that cannot be read lets a revoked source keep its copies, or
    when the entry does not say its mode was unread when it was queued."""
    world.rolling = None
    assert await rp.queue(_src(), cause="credential_revoked", learned_at=LEARNED)
    assert world.entry().mode_read is False


@pytest.mark.parametrize("cause", ["credential_revoked", "access_revoked"])
async def test_the_leg_removes_then_purges_every_copy_and_files_the_receipt(
    world: World, cause: str
) -> None:
    """Fails when a slice is not removed for privacy with the revocation's removal cause
    and mechanism, when the mode is not read again, when its purge does not close by the
    entry's due time, when the read receipts are kept, or when the receipt is not
    `receipt_subject` of the counts and times."""
    await _queued(world, *(f"drive/{n:03}" for n in range(rp.PURGE_SLICE + 5)), cause=cause)
    tally = await rp.run_leg(stop_at=1000.0)
    assert (tally.done, tally.pending, tally.behind) == (1, 0, False)
    assert world.mode_reads == 2  # the queue's read, then the leg's
    first = world.removed_calls[0]
    assert (first["cause"], first["actor"]) == ("credential_revoked", rp.REVOCATION_ACTOR)
    assert first["decided"] == document_removals.decided_for(world.src, "revocation")
    assert [len(c["uris"]) for c in world.removed_calls] == [rp.PURGE_SLICE, 5]
    assert set(world.purge_dues) == {LEARNED + timedelta(seconds=3600)}
    # Every copy's read receipts in one delete by address, then those naming the source.
    walked = [u for c in world.removed_calls for u in c["uris"]]
    assert world.receipts_at == [(NS, sorted(walked, key=address_sha256), False)]
    assert world.receipts_deleted == [(ORG, NS, "s-1")]
    # each writes the audit chain's `revoked` markers first, under the revocation's id
    assert world.marked == [f"s-1@{LEARNED.isoformat()}"] * 2
    entry = world.entry()
    assert (entry.state, entry.purged, entry.deferred) == ("done", rp.PURGE_SLICE + 5, 0)
    n = rp.PURGE_SLICE + 5
    assert world.receipts() == [_receipt(removed=n, purged=n)]
    # Run again: nothing is pending, nothing is removed twice.
    again = await rp.run_leg(stop_at=1000.0)
    assert not again.any() and len(world.receipts()) == 1


@pytest.mark.parametrize("row", ["gone", "reused"])
async def test_an_entry_without_its_row_runs_from_its_own_fields(world: World, row: str) -> None:
    """Fails when an entry whose registry row is gone, or whose name a new registration
    holds, stays pending for ever, or reads the new registration's mode."""
    await _queued(world, "drive/a")
    world.src = None if row == "gone" else _src(source_id="s-2")
    tally = await rp.run_leg(stop_at=1000.0)
    assert (tally.done, tally.pending, tally.behind) == (1, 0, False)
    assert world.mode_reads == 1  # the queue's alone
    (call,) = world.removed_calls
    assert call["source"] is None
    assert call["decided"] == document_removals.decided_for(None, "revocation")
    assert world.entry().state == "done" and world.receipts() == [_receipt()]


async def test_an_entry_without_its_row_whose_mode_was_unread_keeps_its_copies(
    world: World,
) -> None:
    """Fails when a source whose mode was never read is purged on a guess once its row is
    gone, or when its entry is left pending for ever."""
    world.rolling = None
    await _queued(world, "drive/a")
    world.src = None
    tally = await rp.run_leg(stop_at=1000.0)
    assert (tally.not_rolling, tally.pending, tally.behind) == (1, 0, False)
    assert world.removed_calls == [] and world.entry().state == "not_rolling"


@pytest.mark.parametrize("by_name", [True, False])
async def test_a_name_tag_walk_is_bounded_by_the_registration(world: World, by_name: bool) -> None:
    """Fails when a walk by the name's tag reaches what an earlier registration of the
    name retired before this one was registered, which no revocation of this one asked to
    purge, or when a walk by the source's id is bounded so."""
    registered = LEARNED - timedelta(days=30)
    world.src = _src(created_at=registered)
    world.tag = source_tag("notes") if by_name else source_id_tag("s-1")
    await _queued(world, "drive/a")
    await rp.run_leg(stop_at=1000.0)
    assert set(world.walk_bounds) == {registered if by_name else UNIX_EPOCH}
    assert world.entry().state == "done"


async def test_a_reused_name_keeps_the_copies_a_name_tag_finds(world: World) -> None:
    """Fails when an entry whose copies carry the name's tag walks them once the name is a
    new registration's, whose copies carry the same tag."""
    world.tag = source_tag("notes")
    await _queued(world, "drive/a")
    world.src = _src(source_id="s-2")
    tally = await rp.run_leg(stop_at=1000.0)
    assert tally.not_rolling == 1 and world.removed_calls == []


async def test_every_home_is_walked_and_a_cut_resumes_at_the_next(world: World) -> None:
    """Fails when the copies an access switch left at a worker source's previous home are
    not purged, or when a walk cut between homes walks the first again."""
    world.homes = (NS, MIRROR)
    world.slice_cost = 10.0
    await _queued(world, "drive/a")
    world.copies[MIRROR] = ["drive/b"]
    tally = await rp.run_leg(stop_at=10.0)
    assert tally.pending == 1 and world.entry().after_uri == "drive/a"
    world.slice_cost = 0.0
    await rp.run_leg(stop_at=1000.0)
    assert [(c["home"], c["uris"]) for c in world.removed_calls] == [
        (NS, ["drive/a"]),
        (MIRROR, ["drive/b"]),
    ]
    entry = world.entry()
    assert (entry.state, entry.walked, entry.purged) == ("done", 2, 2)
    assert world.receipts_deleted == [(ORG, NS, "s-1"), (ORG, MIRROR, "s-1")]


async def test_the_read_receipts_of_the_copies_reached_go_by_address_and_as_answered(
    world: World,
) -> None:
    """Fails when the finish keeps the receipts of a copy the walk reached that name no
    source (a recalled document's), when a mirror's copy keeps the recalled receipts filed
    under the source's namespace at the address a search answers it under, without the
    mirror's suffix, or takes those at an address where the namespace holds a document of
    its own, which may be that document's; or when a record of the delete names neither
    the addresses' hashes nor whether it took recalled documents' receipts alone."""
    world.homes = (NS, MIRROR)
    await _queued(world, "drive/a")
    mirrored = sorted(["drive/b#s-1", "drive/c#s-1"], key=address_sha256)
    world.copies[MIRROR] = mirrored
    world.own_docs = {"drive/c"}  # a member's document at the copy's address
    await rp.run_leg(stop_at=1000.0)
    assert world.receipts_at == [
        (NS, ["drive/a"], False),
        (MIRROR, mirrored, False),
        (NS, ["drive/b"], True),
    ]
    assert world.receipts_deleted == [(ORG, NS, "s-1"), (ORG, MIRROR, "s-1")]
    by_address = {"source_id": "s-1", "recalled_only": False}
    assert world.journals == [
        (NS, by_address | {"addresses": [address_sha256("drive/a")]}),
        (NS, {"source_id": "s-1"}),
        (MIRROR, by_address | {"addresses": [address_sha256(u) for u in mirrored]}),
        (NS, by_address | {"addresses": [address_sha256("drive/b")], "recalled_only": True}),
        (MIRROR, {"source_id": "s-1"}),
    ]
    assert world.entry().state == "done"


async def test_the_read_receipts_go_a_page_of_addresses_a_statement_once_an_entry(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the receipts of the copies reached are deleted a slice at a time, each a
    lightweight delete on every replica, rather than once the entry is finished, a page of
    `MAX_ADDRESSES` a statement, or when a page is left out."""
    monkeypatch.setattr(document_removals, "MAX_ADDRESSES", 2)
    copies = [f"drive/{n:03}" for n in range(rp.PURGE_SLICE + 1)]
    await _queued(world, *copies)
    await rp.run_leg(stop_at=1000.0)
    pages = [uris for _, uris, _ in world.receipts_at]
    assert [len(p) for p in pages] == [2] * (len(copies) // 2) + [1]
    assert [u for p in pages for u in p] == sorted(copies, key=address_sha256)
    assert world.entry().state == "done"


async def test_a_receipts_delete_past_the_share_resumes_where_it_stopped(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the finish deletes every page of an entry's read receipts past the
    leg's share, on the next legs' time, when the entry it cuts is not left pending and
    the pass behind, or when a later pass, or a retry after the write of the finished
    entry failed, deletes a page again."""
    monkeypatch.setattr(document_removals, "MAX_ADDRESSES", 2)
    _finish_after_purge(world, monkeypatch)
    copies = ["drive/a", "drive/b", "drive/c", "drive/d", "drive/e"]
    await _queued(world, *copies)
    delete = world.delete_receipts_at

    async def slow(*args: Any, **kw: Any) -> None:
        world.clock += 10.0
        await delete(*args, **kw)

    monkeypatch.setattr(rp.receipts, "delete_for_addresses", slow)
    tally = await rp.run_leg(stop_at=10.0)
    assert (tally.done, tally.pending, tally.behind) == (0, 1, True)
    first = sorted(copies, key=address_sha256)[:2]
    assert [uris for _, uris, _ in world.receipts_at] == [first]
    assert world.entry().receipts_after == address_sha256(first[-1])
    world.fail_done_write = True
    tally = await rp.run_leg(stop_at=1000.0)
    assert (tally.failed, world.entry().state) == (1, "pending")
    assert world.entry().receipts_walked == 1
    await rp.run_leg(stop_at=1000.0)
    pages = [uris for _, uris, _ in world.receipts_at]
    assert [u for p in pages for u in p] == sorted(copies, key=address_sha256)
    assert world.receipts_deleted == [(ORG, NS, "s-1")]
    assert world.entry().state == "done" and len(world.receipts()) == 1


async def test_a_release_has_the_receipts_of_the_copies_it_removed_deleted_once(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a held copy that a hold's release removes after the purge finished keeps
    the read receipts filed while the hold kept it, when one the release kept or returned
    to its source has them deleted, when a failed delete is not retried by the next pass,
    or when a pass deletes them again once the entry has caught up with the release."""
    _finish_after_purge(world, monkeypatch)
    await _queued(world, "drive/a", "drive/b", "drive/c", "drive/d")
    world.held = {"drive/b", "drive/c", "drive/d"}
    await rp.run_leg(stop_at=1000.0)
    entry = world.entry()
    assert (entry.state, entry.deferred, entry.released_since) == ("done", 3, world.now)
    world.receipts_at.clear()
    # Nothing released: a pass probes the records, reads no count and deletes nothing.
    reads = world.count_reads
    await rp.run_leg(stop_at=1000.0)
    assert world.receipts_at == [] and world.entry() == entry
    assert world.count_reads == reads
    released = world.now + timedelta(hours=2)
    for uri, state in (("drive/b", "removed"), ("drive/c", "cancelled")):
        world.records[NS, uri] = dataclasses.replace(
            world.records[NS, uri], state=state, changed_at=released
        )
    world.now = released + timedelta(minutes=5)
    noted: list[str] = []
    monkeypatch.setattr(rp.pass_context, "note_failure", lambda e, where: noted.append(where))
    delete = world.delete_receipts_at

    async def fails_once(org: str, ns: str, uris: Sequence[str], **kw: Any) -> None:
        if not noted:
            raise RuntimeError("receipts store down")
        await delete(org, ns, uris, **kw)

    monkeypatch.setattr(rp.receipts, "delete_for_addresses", fails_once)
    tally = await rp.run_leg(stop_at=1000.0)
    assert noted == ["revocation purge"] and tally.released == 0
    assert world.entry() == entry and world.receipts_at == []
    tally = await rp.run_leg(stop_at=1000.0)
    assert tally.released == 1
    assert world.receipts_at == [(NS, ["drive/b"], False)]
    after = world.entry()
    assert (after.state, after.deferred, after.hold_ids) == ("done", 1, (HOLD,))
    assert (after.purged, after.released_since) == (1, world.now)
    assert len(world.receipts()) == 1  # the purge's own, filed once
    await rp.run_leg(stop_at=1000.0)
    assert world.receipts_at == [(NS, ["drive/b"], False)]


async def test_a_copy_released_while_its_finish_waits_has_its_receipts_deleted(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a held copy whose receipts a finish cut by the share deleted keeps the
    receipts filed between that delete and its release, once a later pass finishes the
    entry from the delete's saved position: the finished entry no longer counts the copy
    deferred, so no later pass follows its release."""
    monkeypatch.setattr(document_removals, "MAX_ADDRESSES", 2)
    _finish_after_purge(world, monkeypatch)
    copies = ["drive/a", "drive/b", "drive/c", "drive/d", "drive/e"]
    await _queued(world, *copies)
    held = sorted(copies, key=address_sha256)[0]  # in the first page the finish deletes
    world.held = {held}
    delete = world.delete_receipts_at

    async def slow(*args: Any, **kw: Any) -> None:
        world.clock += 10.0
        await delete(*args, **kw)

    monkeypatch.setattr(rp.receipts, "delete_for_addresses", slow)
    tally = await rp.run_leg(stop_at=10.0)
    assert (tally.done, tally.pending, world.entry().deferred) == (0, 1, 0)
    assert [held] == world.receipts_at[0][1][:1]
    released = world.now + timedelta(hours=1)
    world.records[NS, held] = dataclasses.replace(
        world.records[NS, held], state="purged", changed_at=released
    )
    world.now = released + timedelta(minutes=5)
    before = len(world.receipts_at)
    await rp.run_leg(stop_at=1000.0)
    entry = world.entry()
    assert (entry.state, entry.deferred, entry.released_since) == ("done", 0, world.now)
    # The pages the cut delete left, then the released copy's again.
    later = [u for _, uris, _ in world.receipts_at[before:] for u in uris]
    assert later == [*sorted(copies, key=address_sha256)[2:], held]


async def test_a_revocation_over_a_done_entry_takes_over_its_held_copies(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a revocation queued over a done entry whose copies a hold defers loses
    their release: a copy released before the new entry keeps the receipts filed while the
    hold kept it, or one released after the new entry is done is not followed, as the new
    entry counts no record from before its own learned time."""
    _finish_after_purge(world, monkeypatch)
    await _queued(world, "drive/a", "drive/b", "drive/c")
    world.held = {"drive/b", "drive/c"}
    await rp.run_leg(stop_at=1000.0)
    done = world.entry()
    assert (done.state, done.deferred) == ("done", 2)
    world.records[NS, "drive/b"] = dataclasses.replace(
        world.records[NS, "drive/b"], state="purged", changed_at=world.now + timedelta(hours=1)
    )
    later = world.now + timedelta(hours=2)
    world.now = later
    world.copies[NS].append("drive/d")  # synced after the source's access came back
    assert await rp.queue(_src(), cause="access_revoked", learned_at=later)
    entry = world.entry()
    assert (entry.state, entry.learned_at, entry.homes) == ("pending", later, (NS,))
    assert (entry.deferred_since, entry.released_since) == (LEARNED, done.released_since)
    world.receipts_at.clear()
    await rp.run_leg(stop_at=1000.0)
    entry = world.entry()
    assert (entry.state, entry.purged, entry.deferred, entry.hold_ids) == ("done", 1, 1, (HOLD,))
    assert "drive/b" in [u for _, uris, _ in world.receipts_at for u in uris]
    world.records[NS, "drive/c"] = dataclasses.replace(
        world.records[NS, "drive/c"], state="purged", changed_at=world.now + timedelta(hours=1)
    )
    world.now += timedelta(hours=2)
    world.receipts_at.clear()
    await rp.run_leg(stop_at=1000.0)
    assert world.receipts_at == [(NS, ["drive/c"], False)]
    assert (world.entry().state, world.entry().deferred) == ("done", 0)


async def test_a_release_cleanup_leaves_an_entry_a_newer_revocation_wrote(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the cleanup of a done entry writes it back over the pending entry a
    revocation of the source queued while the cleanup ran, which loses that purge."""
    await _queued(world, "drive/a", "drive/b")
    world.held = {"drive/b"}
    await rp.run_leg(stop_at=1000.0)
    world.records[NS, "drive/b"] = dataclasses.replace(
        world.records[NS, "drive/b"], state="removed", changed_at=world.now + timedelta(hours=1)
    )
    later = world.now + timedelta(hours=2)
    delete = world.delete_receipts_at

    async def revoked_again(org: str, ns: str, uris: Sequence[str], **kw: Any) -> None:
        world.queue["s-1"] = dataclasses.replace(
            world.entry(), state="pending", learned_at=later, due_by=later, done_at=None
        )
        await delete(org, ns, uris, **kw)

    monkeypatch.setattr(rp.receipts, "delete_for_addresses", revoked_again)
    await rp._clean_released(1000.0, rp.Tally())
    assert (world.entry().state, world.entry().learned_at) == ("pending", later)


async def test_a_held_copy_is_deferred_and_the_receipt_names_its_hold(world: World) -> None:
    """Fails when the receipt names a hold that keeps only an earlier revocation's
    deferral of the same source name, which this purge does not count."""
    world.records[NS, "drive/old"] = dataclasses.replace(
        World._record("drive/old", "credential_revoked", True, "p-0", LEARNED - timedelta(days=9)),
        hold_ids=(HOLD + 4,),
    )
    await _queued(world, "drive/a", "drive/b")
    world.held = {"drive/b"}
    tally = await rp.run_leg(stop_at=1000.0)
    entry = world.entry()
    assert (entry.state, entry.purged, entry.deferred, entry.hold_ids) == ("done", 1, 1, (HOLD,))
    (receipt,) = world.receipts()
    assert (receipt["deferred"], receipt["hold_ids"]) == (1, [HOLD])
    assert tally.deferred == 1


async def test_a_purge_whose_holds_were_unread_defers_nothing(world: World) -> None:
    """Fails when the pass's deferred count takes in the addresses of a purge whose holds
    could not be read, which no hold deferred and which stay `removed`."""
    await _queued(world, "drive/a", "drive/b")
    world.held = {"drive/b"}
    world.purge_holds_unread = True
    tally = await rp.run_leg(stop_at=1000.0)
    assert (tally.deferred, tally.pending, tally.done) == (1, 1, 0)
    assert world.entry().state == "pending"


async def test_a_receipt_is_filed_once_when_the_finished_write_fails(world: World) -> None:
    """Fails when a pass whose write of the finished entry failed after the receipt files a
    second receipt for the same purge."""
    await _queued(world, "drive/a")
    world.fail_done_write = True
    tally = await rp.run_leg(stop_at=1000.0)
    assert tally.pending == 1 and world.entry().state == "pending"
    await rp.run_leg(stop_at=1000.0)
    assert world.entry().state == "done" and world.receipts() == [_receipt()]


async def test_a_late_purge_says_so(world: World) -> None:
    world.now = LEARNED + timedelta(hours=2, microseconds=5)
    await _queued(world, "drive/a")
    await rp.run_leg(stop_at=1000.0)
    (receipt,) = world.receipts()
    assert (receipt["late"], receipt["done_at"]) == (True, "2026-04-01T11:00:00+00:00")


@pytest.mark.parametrize("unread", ["mode", "holds"])
async def test_an_unread_mode_or_hold_purges_nothing_and_keeps_the_entry(
    world: World, unread: str
) -> None:
    """Fails when a source whose mode or holds cannot be read has a copy removed, or when
    its entry leaves the queue."""
    await _queued(world, "drive/a")
    if unread == "mode":
        world.rolling = None
    else:
        world.holds_unreadable = True
    tally = await rp.run_leg(stop_at=1000.0)
    # Not behind: an entry stuck on a read would hold every leg at the shorter interval.
    assert (tally.pending, tally.behind, tally.done) == (1, False, 0)
    assert (tally.mode_unread, tally.holds_unread) == ((1, 0) if unread == "mode" else (0, 1))
    assert world.removed_calls == [] and world.receipts() == []
    assert world.entry().state == "pending"


async def test_a_source_no_longer_rolling_ends_not_rolling(world: World) -> None:
    await _queued(world, "drive/a")
    world.rolling = False
    tally = await rp.run_leg(stop_at=1000.0)
    assert tally.not_rolling == 1 and world.entry().state == "not_rolling"
    assert world.removed_calls == [] and world.receipts() == []


async def test_residue_keeps_the_entry_pending_without_a_receipt(world: World) -> None:
    """Fails when an entry is done, or a receipt filed, while a record of the source is
    still `removed`; the next leg purges it again."""
    await _queued(world, "drive/a", "drive/b")
    world.residue = {"drive/b"}
    tally = await rp.run_leg(stop_at=1000.0)
    assert (tally.pending, tally.done) == (1, 0)
    assert world.entry().state == "pending" and world.receipts() == []
    assert world.receipts_deleted == []
    world.residue = set()
    await rp.run_leg(stop_at=1000.0)
    assert world.entry().state == "done" and len(world.receipts()) == 1


async def test_no_entry_starts_past_the_share_and_a_cut_walk_resumes(world: World) -> None:
    await _queued(world, *(f"drive/{n:03}" for n in range(rp.PURGE_SLICE + 1)))
    world.clock = 5.0
    tally = await rp.run_leg(stop_at=5.0)
    assert (tally.pending, tally.behind) == (1, True) and world.removed_calls == []
    # A slice that spends the share stops the walk at its last address.
    world.slice_cost = 10.0
    tally = await rp.run_leg(stop_at=10.0)
    assert tally.pending == 1 and world.entry().after_uri == f"drive/{rp.PURGE_SLICE - 1:03}"
    world.slice_cost = 0.0
    await rp.run_leg(stop_at=1000.0)
    assert world.removed_calls[-1]["uris"] == [f"drive/{rp.PURGE_SLICE:03}"]
    assert world.entry().state == "done"


async def test_no_walked_entry_is_finished_past_the_share(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the leg finishes an entry whose walk ended once its share is spent,
    each finish reading and deleting per home on the next legs' time, or when the entry
    left is not counted pending and the pass behind; the next pass finishes it."""
    await _queued(world, "drive/a")
    record = world.record_purged

    async def slow(batch: Any, pass_id: str) -> tuple[int, int, int]:
        world.clock += 10.0
        return await record(batch, pass_id)

    monkeypatch.setattr(document_removals, "record_purged", slow)
    tally = await rp.run_leg(stop_at=10.0)
    assert (tally.done, tally.pending, tally.behind) == (0, 1, True)
    assert world.entry().state == "pending" and world.receipts() == []
    assert world.receipts_deleted == []
    tally = await rp.run_leg(stop_at=1000.0)
    assert (tally.done, world.entry().state, len(world.receipts())) == (1, "done", 1)


async def test_a_failed_entry_is_noted_and_left_pending(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _queued(world, "drive/a")
    noted: list[str] = []
    monkeypatch.setattr(rp.pass_context, "note_failure", lambda e, where: noted.append(where))

    async def fails(*_: Any, **__: Any) -> list[str]:
        raise RuntimeError("store down")

    monkeypatch.setattr(rp.sources_store, "sync_copies", fails)
    tally = await rp.run_leg(stop_at=1000.0)
    # The noted failure, not a behind mark, brings the next pass sooner.
    assert (tally.pending, tally.failed, tally.behind) == (1, 1, False)
    assert noted == ["revocation purge"] and world.entry().state == "pending"


async def test_an_unfinished_mutation_stops_the_leg_before_its_purge(world: World) -> None:
    """Fails when a slice is purged while a purged table has an unfinished mutation, which
    its synchronous deletes would wait behind past the pass's share, when another entry
    starts after it, when the wait marks the pass behind, or when the pass's own postings
    delete is waited on once sent."""
    await _queued(world, *(f"drive/{n:03}" for n in range(rp.PURGE_SLICE + 5)))
    world.queue["s-2"] = dataclasses.replace(world.entry(), source_id="s-2")
    world.mutations = 1
    tally = await rp.run_leg(stop_at=1000.0)
    assert (tally.pending, tally.behind, tally.done) == (2, False, 0)
    assert "purge" not in world.order and len(world.removed_calls) == 1
    assert world.entry().after_uri == "" and world.mutation_reads == [True]
    world.mutations = 0
    world.mutation_reads.clear()
    tally = await rp.run_leg(stop_at=1000.0)
    assert (tally.pending, world.entry().state) == (0, "done")
    assert world.mutation_reads == [True, False]


async def test_records_another_purge_took_first_have_their_window_pulled_in(
    world: World,
) -> None:
    """Fails when the records the document purge worker purged while an unfinished
    mutation held the leg back, its vector window closing hours past the entry's bound,
    leave the entry done with that window, or when a home with nothing purged has its
    window asked for."""
    world.homes = (NS, MIRROR)
    await _queued(world, "drive/a", "drive/b")
    world.mutations = 1
    tally = await rp.run_leg(stop_at=1000.0)
    assert tally.pending == 1 and world.windows == []
    # The worker takes every `removed` record, of any cause, before the leg's next pass.
    for key, r in list(world.records.items()):
        world.records[key] = dataclasses.replace(r, state="purged")
    world.mutations = 0
    tally = await rp.run_leg(stop_at=1000.0)
    entry = world.entry()
    assert (tally.done, entry.state, entry.purged) == (1, "done", 2)
    assert world.purge_dues == [] and world.windows == [(NS, entry.due_by)]


@pytest.mark.parametrize(
    "changed",
    [{"version": 4}, {"version": 4, "discover_org_wide": True}],
    ids=["paused", "discovery switched"],
)
async def test_a_newer_row_with_no_turn_since_still_purges(
    world: World, changed: dict[str, Any]
) -> None:
    """Fails when a row a pause or a discovery switch writes after the revocation cancels
    the purge, though no turn has read the upstream since: a paused source takes no turn,
    so no later revocation would queue the purge again."""
    world.copies = {NS: ["drive/a"]}
    assert await rp.queue(_assigned(version=3), cause="access_revoked", learned_at=LEARNED)
    world.src = _assigned(**changed)
    world.state = _turn("revoked", LEARNED - timedelta(days=1))
    tally = await rp.run_leg(stop_at=1000.0)
    assert (tally.cancelled, tally.done, world.entry().state) == (0, 1, "done")
    assert [c["uris"] for c in world.removed_calls] == [["drive/a"]]


@pytest.mark.parametrize(
    ("src", "state", "cancelled"),
    [
        (_assigned(version=4), _turn("ok", LEARNED + timedelta(minutes=5)), True),
        (_assigned(version=4), _turn("failed", LEARNED + timedelta(minutes=5)), True),
        (_assigned(version=4, active=False), _turn("ok", LEARNED + timedelta(minutes=5)), True),
        (_assigned(version=4), _turn("ok", LEARNED), False),
        (_assigned(version=6), _turn("revoked", LEARNED + timedelta(minutes=5)), False),
        (_src(version=4), _turn("ok", LEARNED + timedelta(minutes=5)), False),
    ],
    ids=[
        "read-again",
        "failed-since",
        "stopped-since",
        "verified-before",
        "revoked-again",
        "connected",
    ],
)
async def test_only_a_turn_that_read_the_upstream_again_cancels_a_purge(
    world: World, src: KnowledgeSource, state: dict[str, Any], cancelled: bool
) -> None:
    """Fails when the copies of a worker source whose turn read its upstream again after
    the revocation are walked, which are its own again, or when a turn that verified
    before the revocation, a source revoked again since, or a connected source, which is
    never active again, cancels the purge."""
    world.copies = {NS: ["drive/a"]}
    assert await rp.queue(_assigned(version=3), cause="access_revoked", learned_at=LEARNED)
    world.src, world.state = src, state
    tally = await rp.run_leg(stop_at=1000.0)
    assert world.entry().state == ("cancelled" if cancelled else "done")
    assert (tally.cancelled, bool(world.removed_calls)) == (int(cancelled), not cancelled)


async def test_an_unread_sync_state_neither_cancels_nor_purges(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    noted: list[str] = []
    monkeypatch.setattr(rp.pass_context, "note_failure", lambda e, where: noted.append(where))
    world.copies = {NS: ["drive/a"]}
    assert await rp.queue(_assigned(version=3), cause="access_revoked", learned_at=LEARNED)
    world.src, world.state_unread = _assigned(version=4), True
    tally = await rp.run_leg(stop_at=1000.0)
    assert (tally.failed, tally.cancelled, world.removed_calls) == (1, 0, [])
    assert world.entry().state == "pending" and noted == ["revocation purge"]


async def test_a_revocation_queued_while_the_leg_writes_the_entry_is_kept(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the leg writes the entry it read again outside the sources lease that
    `queue`'s callers hold, so a revocation from a newer row written between its read and
    its write loses the home that row adds, and the entry ends `done` while that home's
    copies remain."""
    world.copies = {NS: ["drive/a"], MIRROR: ["drive/b#s-1"]}
    world.src = _src(version=1)
    assert await rp.queue(world.src, cause="access_revoked", learned_at=LEARNED)
    write = world.write
    moves: list[asyncio.Task[None]] = []

    async def revoked_again() -> None:
        async with world.lease:
            world.src, world.homes = _src(version=2), (NS, MIRROR)
            assert await rp.queue(world.src, cause="access_revoked", learned_at=LEARNED)

    async def written(item: Revocation) -> None:
        if not moves:
            moves.append(asyncio.create_task(revoked_again()))
            await asyncio.sleep(0)  # the revocation runs now, unless the leg holds the lease
        await write(item)

    monkeypatch.setattr(rp.queue_store, "write", written)
    tally = await rp.run_leg(stop_at=1000.0)
    await asyncio.gather(*moves)
    assert (tally.done, world.entry().homes) == (0, (NS, MIRROR))
    await rp.run_leg(stop_at=1000.0)
    assert world.entry().state == "done"
    assert [c["home"] for c in world.removed_calls] == [NS, MIRROR]


async def test_a_home_added_while_the_entry_is_finished_keeps_it_pending(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a revocation from a newer row that adds a home while the leg deletes
    the entry's read receipts is overwritten by the entry written `done`, so no later pass
    walks that home."""
    world.copies = {NS: ["drive/a"], MIRROR: ["drive/b#s-1"]}
    world.src = _src(version=1)
    assert await rp.queue(world.src, cause="access_revoked", learned_at=LEARNED)
    delete = _revoked_again_during(world, world.delete_receipts)
    monkeypatch.setattr(rp.receipts, "delete_for_source", delete)
    tally = await rp.run_leg(stop_at=1000.0)
    assert (tally.done, tally.pending, tally.behind) == (0, 1, True)
    assert world.entry().homes == (NS, MIRROR) and world.receipts() == []
    await rp.run_leg(stop_at=1000.0)
    assert world.entry().state == "done" and len(world.receipts()) == 1


async def test_the_records_are_written_once_the_pass_purged_every_slice(world: World) -> None:
    """Fails when a slice's records are written before the walk of every entry the pass
    reached is over."""
    world.pg = True
    await _queued(world, *(f"drive/{n:03}" for n in range(rp.PURGE_SLICE + 5)))
    tally = await rp.run_leg(stop_at=1000.0)
    assert world.order == ["purge", "purge", "record", "record"]
    assert (tally.done, tally.purged) == (1, rp.PURGE_SLICE + 5)


async def test_a_failed_record_write_is_purged_again_after_the_failures_wait(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the next pass does not purge the records left `removed` behind its walk,
    or when a failed write marks the pass behind, which would send the purge again every
    behind interval for as long as the write keeps failing rather than after the failure's
    retry wait."""
    noted: list[str] = []
    monkeypatch.setattr(rp.pass_context, "note_failure", lambda e, where: noted.append(where))
    world.pg = True
    world.fail_record = True
    await _queued(world, "drive/a")
    tally = await rp.run_leg(stop_at=1000.0)
    assert "record" not in world.order and noted == ["revocation purge"]
    assert (tally.pending, tally.behind, tally.done) == (1, False, 0)
    assert world.entry().state == "pending" and world.receipts() == []
    world.fail_record = False
    world.order.clear()
    await rp.run_leg(stop_at=1000.0)
    assert world.order == ["purge", "record"]
    assert world.entry().state == "done" and len(world.receipts()) == 1


async def test_unreadable_rows_neither_end_the_pass_nor_hide_later_entries(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a full page of rows this build cannot read, as a later build may write,
    ends the pass, so every entry past it waits for ever, or when the rows go uncounted."""
    monkeypatch.setattr(rp.queue_store, "PAGE_SIZE", 2)
    await _queued(world, "drive/a")
    read = world.pending_page

    async def page(after: tuple[str, str, str]) -> PendingPage:
        if after == ("", "", ""):
            return PendingPage([], 2, (ORG, NS, "knowledge_source_revocation:0"))
        return await read(after)

    monkeypatch.setattr(rp.queue_store, "pending_page", page)
    tally = await rp.run_leg(stop_at=1000.0)
    assert (tally.done, tally.unreadable) == (1, 2)
    assert world.entry().state == "done"


async def test_a_pass_past_its_share_counts_what_is_left_without_paging(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a pass past its share reads the rest of the queue a page at a time to
    count it, each page a scan of the state table, or counts it wrong."""
    monkeypatch.setattr(rp.queue_store, "PAGE_SIZE", 2)
    await _queued(world, "drive/a")
    for n in range(2, 6):
        world.queue[f"s-{n}"] = dataclasses.replace(world.entry(), source_id=f"s-{n}")
    world.clock = 5.0
    tally = await rp.run_leg(stop_at=5.0)
    assert (tally.pending, tally.behind, world.pages) == (5, True, 1)
    assert world.removed_calls == []


async def test_the_copies_are_found_at_every_home_a_worker_source_can_hold_them(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a worker source's copies are walked at its present home alone, or a
    native source's anywhere but its own home by its tag."""

    async def homes(src: KnowledgeSource) -> list[str]:
        return [NS, MIRROR]

    async def homed(src: KnowledgeSource) -> KnowledgeSource:
        return dataclasses.replace(src, mirror=MIRROR)

    monkeypatch.setattr(mirrors, "assigned_homes", homes)
    monkeypatch.setattr(mirrors, "homed", homed)
    worker = _src(credential_mode="worker", worker_subject="agent:w", access=MIRRORED_ACCESS)
    assert await rp._copies_of(worker) == ((NS, MIRROR), "", assigned_prefix("s-1"))
    native = _src(access=MIRRORED_ACCESS)
    assert await rp._copies_of(native) == ((MIRROR,), source_id_tag("s-1"), "")


async def test_is_rolling_reads_the_computed_rung(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a worker source's mode is not its card's computed rung, or when a source
    whose copies are kept under a window is not rolling, whatever its card computes, to
    the purge or to a legal hold's warning (`rolling_ids`): a shared Drive source's card
    computes a lower rung while its words lack a release's proof, and its copies are
    still kept only for the window, as a worker-fed source's are under terms that bound
    them."""
    rung = "rolling"
    reads = 0
    asked: list[str] = []
    card_terms: dict[str, str] = {}

    async def read_states_across(keys: Any, **_: Any) -> dict[Any, Any]:
        assert ch.decision_reads_var.get() and ch.sequential_reads_active()
        return {}

    async def read_cards(org: str, keys: Any, **_: Any) -> dict[Any, Any]:
        assert ch.decision_reads_var.get() and ch.sequential_reads_active()
        return {tuple(k): {"terms_override": card_terms[k[2]]} for k in keys if k[2] in card_terms}

    monkeypatch.setattr(rp.source_windows.store, "read_states_across", read_states_across)
    monkeypatch.setattr(rp.source_windows.catalog_store, "read_cards", read_cards)

    async def computed(org: str, ns: str, srcs: Sequence[KnowledgeSource]) -> dict[str, Any]:
        nonlocal reads
        reads += 1
        asked.extend(s.source_id for s in srcs)
        assert ch.decision_reads_var.get()
        if rung == "":
            raise RuntimeError("state unread")
        return {s.source_id: SimpleNamespace(name=rung) for s in srcs}

    monkeypatch.setattr(catalog, "computed_rungs", computed)
    assert await rp.is_rolling(_assigned()) is True
    rung = "versioned"
    assert await rp.is_rolling(_assigned()) is False
    shared = _src(credential_mode="shared", owner_subject="")
    assert await rp.is_rolling(shared) is True and reads == 2
    # A hold naming both reads the card of the source under no window alone.
    asked.clear()
    assert await rp.rolling_ids([shared, _assigned(source_id="s-2")]) == {"s-1"}
    assert asked == ["s-2"]
    # An attestation that sets no window: the card decides.
    attested = {"terms_attestation": {"at": "2026-01-01T00:00:00+00:00", "sha256": "0" * 64}}
    assert await rp.is_rolling(_src(kind_options=attested)) is False
    # A worker-fed source whose terms in force bound its copies: no computed rung read.
    asked.clear()
    card_terms["s-2"] = json.dumps({"storage": "bounded", "bounded_days": 7})
    assert await rp.rolling_ids([_assigned(source_id="s-2")]) == {"s-2"}
    assert asked == []
    rung = ""
    assert await rp.is_rolling(_assigned()) is None
    assert await rp.rolling_ids([]) == frozenset()


async def test_the_computed_rung_is_the_index_lines_over_the_cards_columns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the rung a deleting path decides by is not the one the source's index
    line shows: a connected Drive source's default window, a shared one's rung that keeps
    no copy, and the terms an admin stored on the card, read by the source's id; or when
    several sources' rungs take more than one read of the cards and one of the states."""
    cards: dict[tuple[str, str], dict[str, Any]] = {}
    asked: list[Sequence[tuple[str, str]]] = []
    states: list[Any] = []

    async def shown_cards(
        org: str, namespace: str, keys: Sequence[tuple[str, str]], **_: Any
    ) -> dict[tuple[str, str], dict[str, Any]]:
        asked.append(keys)
        return {k: cards[k] for k in keys if k in cards}

    async def states_of(org: str, keys: Any) -> dict[Any, Any]:
        states.append(dict(keys))
        return {}

    monkeypatch.setattr(catalog.catalog_store, "read_shown_cards", shown_cards)
    monkeypatch.setattr(catalog.source_store, "read_states_of", states_of)
    shared = _src(name="shared", source_id="s-2", credential_mode="shared", owner_subject="")
    rungs = await catalog.computed_rungs(ORG, NS, [_src(), shared])
    assert rungs == {"s-1": modes.Rung("rolling", days=28), "s-2": rungs["s-2"]}
    assert rungs["s-2"].name == "none"
    assert asked == [[("notes", "s-1"), ("shared", "s-2")]]
    assert states == [{(NS, "notes"): "s-1", (NS, "shared"): "s-2"}]
    cards[("notes", "s-1")] = {"terms_override": json.dumps({"storage": "forbidden"})}
    assert (await catalog.computed_rungs(ORG, NS, [_src()]))["s-1"].name == "none"


async def test_a_released_deferral_is_removed_unless_its_source_read_again(
    world: World,
) -> None:
    """Fails when a deferral of a source gone, still revoked, paused or switched since,
    connected, or registered again under its name is kept, or when one of the same
    registration whose turn read the upstream again after the record is removed, or when
    an unread sync state decides anything."""
    at = LEARNED + timedelta(minutes=5)
    created = LEARNED - timedelta(days=30)
    record = World._record("drive/a", "credential_revoked", True, "p", at)
    after = at + timedelta(hours=1)
    world.state = _turn("ok", after)
    assert await rp.revoked_verdicts(None, [record]) == {"r-drive/a": "remove"}
    connected = _src(created_at=created, updated_at=after)
    assert await rp.revoked_verdicts(connected, [record]) == {"r-drive/a": "remove"}
    readded = _assigned(source_id="s-2", created_at=at + timedelta(minutes=1))
    assert await rp.revoked_verdicts(readded, [record]) == {"r-drive/a": "remove"}
    again = _assigned(created_at=created, updated_at=after)
    assert await rp.revoked_verdicts(again, [record]) == {"r-drive/a": "cancel"}
    # A pause or a discovery switch writes a newer row; no turn has read the upstream.
    world.state = _turn("revoked", at - timedelta(hours=1))
    for changed in ({}, {"discover_org_wide": True}):
        paused = _assigned(created_at=created, updated_at=after, **changed)
        assert await rp.revoked_verdicts(paused, [record]) == {"r-drive/a": "remove"}
    world.state = _turn("ok", at - timedelta(hours=1))
    assert await rp.revoked_verdicts(again, [record]) == {"r-drive/a": "remove"}
    world.state_unread = True
    with pytest.raises(RuntimeError):
        await rp.revoked_verdicts(again, [record])


def test_the_overdue_gauge_reports_for_an_hour_after_its_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = [1_000.0]
    monkeypatch.setattr(metrics_gauges.time, "time", lambda: clock[0])
    monkeypatch.setattr(metrics_gauges, "_revocation_overdue", [])
    metrics_gauges.set_revocation_overdue(2)
    assert [o.value for o in metrics_gauges._revocation_overdue_entries(None)] == [2]
    clock[0] += 3_601
    assert metrics_gauges._revocation_overdue_entries(None) == []


def test_the_gauge_counts_what_the_leg_left_overdue(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when the overdue gauge is read before the leg, so an entry the pass finished
    counts until the next pass."""
    order: list[str] = []

    async def leg(*, stop_at: float) -> rp.Tally:
        order.append("leg")
        return rp.Tally(done=1)

    async def overdue() -> int:
        order.append("overdue")
        return 0

    monkeypatch.setattr(rp, "run_leg", leg)
    monkeypatch.setattr(revocation_queue, "overdue", overdue)
    monkeypatch.setattr(metrics_gauges, "set_revocation_overdue", lambda n: order.append(f"{n}"))
    tally = asyncio.run(governance._revocation_leg(stop_at=0.0))
    assert tally.done == 1 and order == ["leg", "overdue", "0"]


@pytest.mark.parametrize("unread", ["queue", "count"])
def test_an_unread_queue_or_count_is_noted_and_the_pass_goes_on(
    monkeypatch: pytest.MonkeyPatch, unread: str
) -> None:
    """Fails when an unread revocation queue or overdue count raises out of the governance
    pass, which would stop every later leg, when an unread queue marks the pass behind
    rather than leaving it to the failure's sooner retry, or when an unread count loses
    the leg's tally."""
    noted: list[str] = []

    async def down(**_: Any) -> Any:
        raise RuntimeError("queue unread")

    async def leg(*, stop_at: float) -> rp.Tally:
        return rp.Tally(done=1)

    async def overdue() -> int:
        return 0

    monkeypatch.setattr(rp, "run_leg", down if unread == "queue" else leg)
    monkeypatch.setattr(revocation_queue, "overdue", down if unread == "count" else overdue)
    monkeypatch.setattr(governance.pass_context, "note_failure", lambda e, w: noted.append(w))
    tally = asyncio.run(governance._revocation_leg(stop_at=0.0))
    # The noted failure brings the next pass sooner; a behind mark would not wait it out.
    assert noted == ["revocation purge"]
    assert (tally.behind, tally.done) == (False, 0 if unread == "queue" else 1)


@pytest.mark.parametrize(
    ("cause", "mode_reads", "recorded"),
    [
        ("source_removed", 0, ("source_removed", "source_removed")),
        ("credential_revoked", 1, ("credential_revoked", "revocation")),
        ("access_revoked", 1, ("credential_revoked", "revocation")),
    ],
)
async def test_each_cause_s_records_and_receipt_name_how_it_was_decided(
    world: World, cause: str, mode_reads: int, recorded: tuple[str, str]
) -> None:
    """Fails when a removed source's entry waits on the mode of a row its removal retired,
    which no card lists, or when its records and receipt name a revocation: its copies go
    because the source was removed."""
    await _queued(world, "drive/a", "drive/b", cause=cause)
    world.mode_reads = 0
    if cause == "source_removed":
        world.src = _src(active=False)
        world.rolling = None  # a retired row's mode does not read
    tally = await rp.run_leg(stop_at=1000.0)
    assert (tally.done, world.entry().state, world.mode_reads) == (1, "done", mode_reads)
    assert {(r.cause, r.mechanism) for r in world.records.values()} == {recorded}
    [receipt] = world.receipts()
    assert (receipt["cause"], receipt["mechanism"]) == recorded


async def test_a_removal_turns_a_pending_revocation_into_its_own(world: World) -> None:
    """Fails when a source removed while its revocation is pending leaves an entry whose
    leg reads the retired row's mode, or when the removal moves the entry's times or the
    cause its records and receipt name, the revocation's."""
    await _queued(world, "drive/a")
    later = LEARNED + timedelta(minutes=5)
    assert await rp.queue(_src(), cause="source_removed", learned_at=later)
    entry = world.entry()
    assert (entry.cause, entry.removal_cause) == ("source_removed", "credential_revoked")
    assert (entry.learned_at, entry.due_by) == (LEARNED, LEARNED + timedelta(seconds=3600))
    world.src, world.rolling, world.mode_reads = _src(active=False), None, 0
    tally = await rp.run_leg(stop_at=1000.0)
    assert (tally.done, world.mode_reads) == (1, 0)
    [receipt] = world.receipts()
    assert (receipt["cause"], receipt["mechanism"]) == ("credential_revoked", "revocation")


async def test_a_removal_between_the_page_read_and_the_decision_is_kept(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the leg decides on the entry it paged before a removal turned its cause,
    which keeps the row's version (`queue`): it reads the retired row's mode again, which
    leaves the purge pending, or writes the revocation's cause back over the removal's."""
    await _queued(world, "drive/a")
    page = world.pending_page

    async def removed_after(after: tuple[str, str, str]) -> PendingPage:
        read = await page(after)
        if world.src is not None and world.src.active:
            assert await rp.queue(world.src, cause="source_removed", learned_at=world.now)
            world.src, world.rolling, world.mode_reads = _src(active=False), None, 0
        return read

    monkeypatch.setattr(rp.queue_store, "pending_page", removed_after)
    tally = await rp.run_leg(stop_at=1000.0)
    assert (tally.done, world.mode_reads) == (1, 0)
    assert {e.cause for e in world.writes[1:]} == {"source_removed"}
    [receipt] = world.receipts()
    assert (receipt["cause"], receipt["mechanism"]) == ("credential_revoked", "revocation")


@pytest.mark.parametrize("pending", [False, True], ids=["new", "over-a-revocation"])
async def test_a_removal_that_failed_after_queuing_purges_nothing(
    world: World, pending: bool
) -> None:
    """Fails when the entry of a removal that raised after queuing it, which leaves the
    source active, walks the copies of a source that was never removed or files a receipt
    naming its removal."""
    if pending:
        await _queued(world, "drive/a")
    else:
        world.copies = {NS: ["drive/a"]}
    assert await rp.queue(_src(), cause="source_removed", learned_at=LEARNED)
    world.mode_reads = 0
    tally = await rp.run_leg(stop_at=1000.0)
    assert (tally.cancelled, world.entry().state, world.mode_reads) == (1, "cancelled", 0)
    assert (world.removed_calls, world.receipts()) == ([], [])


async def test_a_retried_removal_finds_its_entry_standing(world: World) -> None:
    """Fails when a removal retried after one that queued its entry and raised before it
    retired the row answers that it queued no purge, so its `copies` says the documents
    stay while the standing entry purges them on the leg's next pass."""
    world.copies = {NS: ["drive/a"]}
    assert await rp.queue(_src(), cause="source_removed", learned_at=LEARNED)
    later = LEARNED + timedelta(minutes=5)
    assert await rp.queue(_src(), cause="source_removed", learned_at=later)
    assert len(world.writes) == 1 and world.entry().learned_at == LEARNED
    world.src, world.rolling = _src(active=False), None
    tally = await rp.run_leg(stop_at=1000.0)
    assert (tally.done, world.entry().state) == (1, "done")


async def test_a_removal_over_a_cut_walk_counts_what_the_walk_wrote(world: World) -> None:
    """Fails when a removal that takes over a revocation whose walk a pass cut leaves the
    records that walk wrote outside the entry: the receipt undercounts the copies removed
    and purged, or the read receipts of the copies walked first are kept."""
    copies = [f"drive/{n:03}" for n in range(rp.PURGE_SLICE + 5)]
    await _queued(world, *copies)
    world.slice_cost = 10.0
    tally = await rp.run_leg(stop_at=10.0)
    walked = f"drive/{rp.PURGE_SLICE - 1:03}"
    assert tally.pending == 1 and world.entry().after_uri == walked
    assert await rp.queue(_src(), cause="source_removed", learned_at=world.now)
    entry = world.entry()
    assert (entry.cause, entry.removal_cause, entry.after_uri) == (
        "source_removed",
        "credential_revoked",
        walked,
    )
    world.src, world.rolling, world.mode_reads = _src(active=False), None, 0
    world.slice_cost = 0.0
    tally = await rp.run_leg(stop_at=1000.0)
    assert (tally.done, world.mode_reads) == (1, 0)
    assert {(r.cause, r.state) for r in world.records.values()} == {
        ("credential_revoked", "purged")
    }
    [receipt] = world.receipts()
    n = len(copies)
    assert (receipt["removed"], receipt["purged"]) == (n, n)
    deleted = [u for _, uris, _ in world.receipts_at for u in uris]
    assert sorted(deleted) == copies


async def test_a_removal_over_a_done_entry_follows_its_held_copies(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a removal queued over a done revocation whose copies a hold defers loses
    them: its receipt leaves out the deferred copy and the hold that keeps it, or a release
    after the removal's purge keeps the read receipts filed while the hold kept the copy."""
    _finish_after_purge(world, monkeypatch)
    await _queued(world, "drive/a", "drive/b")
    world.held = {"drive/b"}
    await rp.run_leg(stop_at=1000.0)
    assert (world.entry().state, world.entry().deferred) == ("done", 1)
    world.now += timedelta(hours=1)
    assert await rp.queue(_src(), cause="source_removed", learned_at=world.now)
    entry = world.entry()
    assert (entry.state, entry.removal_cause, entry.deferred_since) == (
        "pending",
        "credential_revoked",
        LEARNED,
    )
    world.src, world.rolling = _src(active=False), None
    await rp.run_leg(stop_at=1000.0)
    entry = world.entry()
    assert (entry.state, entry.deferred, entry.hold_ids) == ("done", 1, (HOLD,))
    receipt = world.receipts()[-1]
    assert (receipt["deferred"], receipt["hold_ids"]) == (1, [HOLD])
    world.records[NS, "drive/b"] = dataclasses.replace(
        world.records[NS, "drive/b"], state="purged", changed_at=world.now + timedelta(hours=1)
    )
    world.now += timedelta(hours=2)
    world.receipts_at.clear()
    await rp.run_leg(stop_at=1000.0)
    assert world.receipts_at == [(NS, ["drive/b"], False)]
    assert (world.entry().state, world.entry().deferred) == ("done", 0)


async def test_copies_a_removal_with_its_documents_removed_are_purged_on_its_records(
    world: World,
) -> None:
    """Fails when the purge of a source removed with its documents writes a second record
    of a copy the removal already recorded, or leaves one of them unpurged."""
    copies = ("drive/a", "drive/b")
    for u in copies:
        world.records[NS, u] = World._record(u, "source_removed", False, "pass-removal", LEARNED)
    await _queued(world, *copies, cause="source_removed")
    world.src, world.rolling = _src(active=False), None
    tally = await rp.run_leg(stop_at=1000.0)
    assert tally.done == 1
    assert sorted(u for _, u in world.records) == list(copies)
    assert {r.state for r in world.records.values()} == {"purged"}
    assert "pass-removal" not in {r.pass_id for r in world.records.values()}
    assert len(world.receipts()) == 1


def _principal(role: Role) -> AuthInfo:
    return AuthInfo(
        subject=f"{role.name.lower()}@example.com",
        org=ORG,
        namespaces=(NS,),
        roles=(role,),
        is_service_account=False,
    )


# Who reads the audit log: a viewer of the namespace, an admin of it, and a caller with no
# principal (auth off).
READERS: dict[str, AuthInfo | None] = {
    "viewer": _principal(Role.VIEWER),
    "admin": _principal(Role.ADMIN),
    "auth off": None,
}


async def _filed_and_served(
    monkeypatch: pytest.MonkeyPatch, *, hidden: bool
) -> tuple[dict[str, Any], dict[str, tuple[dict[str, Any], str]]]:
    """The receipt a worker source's purge files, then its subject and `row_hash` as
    `audit.list` serves the row to each of `READERS`. The source's copies are at its
    namespace and, with `hidden`, at the namespace's mirror too, whose copy each reader
    reads through its own access list: one a reader may not be served, and a hold defers
    it."""
    world = World(monkeypatch)
    world.homes = (NS, MIRROR)
    await _queued(world, "drive/a")
    if hidden:
        world.copies[MIRROR] = ["drive/m"]
        world.held = {"drive/m"}
    await rp.run_leg(stop_at=1000.0)
    (filed,) = world.receipts()
    row = AuditRow(
        ts=datetime(2026, 4, 1, 9, 20),
        event_type=removals.COPIES_PURGED,
        org=ORG,
        namespace=NS,
        actor=rp.REVOCATION_ACTOR,
        subject=json.dumps(filed, sort_keys=True),
        request_id="r-1",
        row_hash="a" * 64,
    )

    async def none_read(*_: Any, **__: Any) -> frozenset[str]:
        return frozenset()

    async def administered(*_: Any, **__: Any) -> set[str]:
        # The namespace's admin alone administers it.
        return {NS} if auth_context.current_auth() is READERS["admin"] else set()

    monkeypatch.setattr(audit_app, "readable_names", none_read)
    monkeypatch.setattr(audit_app, "listed_namespaces", none_read)
    monkeypatch.setattr(audit_app, "administered_namespaces", administered)
    served: dict[str, tuple[dict[str, Any], str]] = {}
    for reader, auth in READERS.items():
        auth_context.set_current_auth(auth)
        try:
            [answered] = await audit_app._answered(ORG, [row], notes=False)
        finally:
            auth_context.set_current_auth(None)
        served[reader] = (json.loads(answered.subject), answered.row_hash)
    return filed, served


async def test_a_principal_reads_the_receipt_the_same_with_and_without_a_copy_they_cannot_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when `audit.list` serves a caller with a principal, a viewer or an admin of
    the namespace, a count of the receipt or a hold it names that a copy they cannot read
    moves, or the stored `row_hash` beside the cut subject, from which the small counts
    could be guessed: the purge counts the source's copies at every home, its namespace's
    mirror among them. The receipt is filed whole, a compliance record, and a caller with
    no principal, from whom no copy is hidden, reads it so with its hash."""
    plain_filed, plain = await _filed_and_served(monkeypatch, hidden=False)
    filed, served = await _filed_and_served(monkeypatch, hidden=True)
    assert (plain_filed["removed"], plain_filed["purged"], plain_filed["deferred"]) == (1, 1, 0)
    assert (filed["removed"], filed["purged"], filed["deferred"]) == (2, 1, 1)
    assert filed["hold_ids"] == [HOLD]
    assert served["auth off"] == (filed, "a" * 64)
    kept = ("source", "source_id", "kind", "cause", "mechanism", "done_at", "late")
    for reader in ("viewer", "admin"):
        subject, row_hash = served[reader]
        assert (subject, row_hash) == plain[reader], reader
        assert row_hash == ""
        assert (subject["removed"], subject["purged"], subject["deferred"]) == (None, None, None)
        assert "hold_ids" not in subject
        assert {k: subject[k] for k in kept} == {k: filed[k] for k in kept}


async def test_an_erasure_export_narrowed_to_an_audience_reads_the_counts_as_a_principal_does(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when `erasure.export` serves a source purge's counts or the holds it names, or
    an erasure's residue count, to a read narrowed to an audience with auth off: the
    audience may not read every copy they count, so the read is answered as a caller with a
    principal is. The same export for the caller alone serves them as stored."""
    receipt = removals.receipt_subject(
        source="drive",
        source_id="s-1",
        kind="gdrive",
        cause="credential_revoked",
        mechanism="revocation",
        removed=2,
        deferred=1,
        done_at="2026-04-01T09:40:00+00:00",
        purged=1,
        hold_ids=(HOLD,),
    )
    abandoned = {
        "erasure_id": "e1",
        "last_error": "max_attempts (5) exceeded",
        "residue_count": 4,
        "completed_steps": ["a"],
    }
    rows: list[dict[str, object]] = [
        {"event_type": event, "namespace": NS, "subject": json.dumps(subject, sort_keys=True)}
        for event, subject in ((removals.COPIES_PURGED, receipt), ("erasure.abandoned", abandoned))
    ]

    async def none_read(*_: Any, **__: Any) -> frozenset[str]:
        return frozenset()

    monkeypatch.setattr(erasure_handlers, "readable_names", none_read)
    monkeypatch.setattr(erasure_handlers, "listed_namespaces", none_read)
    monkeypatch.setattr(erasure_handlers, "administered_namespaces", none_read)
    audience = reach.Audience("group", name="g", sent="group:g")

    async def exported(auth: AuthInfo | None, *, narrowed: bool) -> list[dict[str, Any]]:
        bound = reach.bound(reach.Reach(org=ORG, audience=audience))
        auth_context.set_current_auth(auth)
        try:
            with bound if narrowed else contextlib.nullcontext():
                _, audited = await erasure_handlers._as_answered(ORG, [], rows)
        finally:
            auth_context.set_current_auth(None)
        return [json.loads(str(r["subject"])) for r in audited]

    alone = await exported(None, narrowed=False)
    narrowed = await exported(None, narrowed=True)
    assert alone[0] == receipt and alone[1]["residue_count"] == 4
    assert narrowed == await exported(READERS["viewer"], narrowed=False)
    assert narrowed[0] == removals.uncounted_receipt(receipt)
    assert narrowed[1] != alone[1]
