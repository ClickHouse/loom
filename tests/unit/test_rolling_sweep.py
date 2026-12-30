"""The governance pass's rolling leg (`server.knowledge.app.rolling_sweep`), over fake
stores: what reached its expire age without being derived again is removed with cause
`rolling_expired` (a live copy, a retired one, a version below a newer head), a strict
source's removed revisions are recorded, a removed source's copies go at their age, the
decisions mined from its copies are stamped (once a window before every live process
purges confirmed decisions under the terms, then as each mined revision comes due), and
holds, the gates, the deadline and the sweep interval are kept."""

from __future__ import annotations

import contextlib
import json
import logging
import time
from collections import defaultdict
from collections.abc import AsyncIterator, Callable, Iterator, Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import instances, leases
from server.core.vectors.index.domain import PURGE_DUE_BY
from server.erasure.store.steps_lineage import version_at
from server.knowledge.app import (
    decision_mining,
    document_removals,
    document_state,
    legal_holds,
    mirrors,
    rolling_sweep,
)
from server.knowledge.app import sources as source_ops
from server.knowledge.app.document_removals import RemoveResult
from server.knowledge.app.document_state import HeadFacts
from server.knowledge.domain import rolling
from server.knowledge.domain.assigned_source import (
    AssignedItem,
    AssignedSourceConfig,
    assigned_uri,
    copy_uri,
    encode_assigned_source,
)
from server.knowledge.domain.legal_holds import HeldSet, Hold, HoldsUnreadable, Target, held_set_in
from server.knowledge.domain.mail_guard import MAIL_TERMS_MIGRATION
from server.knowledge.domain.removals import Removal
from server.knowledge.domain.source_contract import Terms
from server.knowledge.domain.sources import (
    MIRRORED_ACCESS,
    ROLLING_MINING_MIGRATION,
    KnowledgeSource,
    copy_tag,
    home,
    mirror_uri,
)
from server.knowledge.store import document_purge, documents
from server.knowledge.store import rolling as rolling_store
from server.knowledge.store import sources as store
from server.memory.app import decision_lineage
from server.memory.app.decision_cascade import FORCED_SWEEP_EVERY
from server.memory.domain.lineage import LineageEdge
from server.memory.store import decision_sources
from server.observability import metrics, metrics_gauges
from server.workers import pass_context

NOW = datetime(2026, 12, 1, 12, tzinfo=UTC)
EXPIRE = timedelta(days=27)  # the default window's expire age
PAST = EXPIRE + timedelta(minutes=1)  # a chunk's age past it: the read takes older only
TAG = "source:drive"
STARTED = NOW - timedelta(days=60)  # a settled source's clock


def _src(
    name: str = "drive", *, active: bool = True, updated_at: datetime | None = None, **options: Any
) -> KnowledgeSource:
    return KnowledgeSource(
        org="acme",
        namespace="docs",
        name=name,
        kind="gdrive",
        source_id=f"id-{name}",
        kind_options=options,
        active=active,
        updated_at=updated_at,
    )


class _Reads:
    def __init__(self, sources: list[KnowledgeSource]) -> None:
        self.sources = sources

    async def active_sources(self) -> list[KnowledgeSource]:
        return [s for s in self.sources if s.active]


class _Budget:
    """The pass's deadline, which also passes once the world's `cut_after` call
    (`(name, n)`: `n` calls of `name`) has been made."""

    def __init__(self, world: World, started: float, stop_after: float) -> None:
        self.world, self.stop_after = world, stop_after

    def exhausted(self) -> bool:
        cut = self.world.cut_after
        if cut is not None and len(self.world.calls[cut[0]]) >= cut[1]:
            return True
        return time.monotonic() >= self.stop_after


class World:
    """Every store the leg reads and writes, in memory."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *sources: KnowledgeSource) -> None:
        self.now = NOW
        self.sources = list(sources)
        self.states: dict[tuple[str, str, str], dict[str, Any]] = {}
        self.copies: dict[str, dict[str, str]] = {}  # address -> the live copy's row
        self.chunks: dict[str, list[datetime]] = defaultdict(list)  # address -> created_at
        self.tag_of: dict[str, str] = {}  # address -> the tag of its source's chunks
        self.heads: dict[str, HeadFacts] = {}
        self.records: dict[str, list[Removal]] = {}
        self.deferred: set[str] = set()
        self.others: set[str] = set()
        self.owed: set[str] = set()  # addresses whose head ClickHouse has not received yet
        self.held = HeldSet({}, {})
        self.held_in: dict[str, HeldSet] = {}  # a namespace's holds other than `held`
        self.holds_unreadable = False
        self.busy: set[str] = set()
        self.fleet = True
        # Whether every live process purges confirmed decisions under the terms; None for
        # heartbeats that cannot be read. The newest beat of a process that does not, which
        # the heartbeats keep once it stopped; None for none ever.
        self.terms: bool | None = False
        self.older_beat: datetime | None = None
        # Whether a process of a build that reads no window of a worker-fed source (below
        # `MAIL_TERMS_MIGRATION`) is live, and the newest beat of one, kept once it
        # stopped; None for none ever.
        self.unranged_live = False
        self.unranged_beat: datetime | None = None
        self.edges: list[LineageEdge] = []
        self.short = 0
        self.calls: dict[str, list[Any]] = defaultdict(list)
        self.gauge: list[int] = []
        self.recorded: list[dict[str, int]] = []
        self.failures: list[tuple[str, str, str]] = []
        self.cut_after: tuple[str, int] | None = None
        m = monkeypatch
        m.setattr(rolling_sweep, "PassBudget", lambda started, stop: _Budget(self, started, stop))
        m.setattr(rolling_sweep, "utc_now", lambda: self.now)
        m.setattr(rolling_sweep, "get_client", lambda: None)
        m.setattr(rolling_sweep.machines, "fleet_at", self._fleet_at)
        m.setattr(rolling_sweep.instances, "read_below_both", self._read_below_both)
        m.setattr(store, "removed_sources", self._removed_sources)
        m.setattr(store, "read_states_across", self._read_states_across)
        m.setattr(store, "read_states", self._read_states)
        m.setattr(store, "write_state", self._write_state)
        m.setattr(store, "latest_source", self._latest_source)
        m.setattr(store, "source_revisions", self._source_revisions)
        m.setattr(store, "written_by_others", self._written_by_others)
        m.setattr(documents, "heads_owed_at", self._heads_owed_at)
        m.setattr(mirrors, "homed_all", self._homed_all)
        m.setattr(rolling_store, "stale_addresses", self._stale_addresses)
        m.setattr(legal_holds, "held_set", self._held_set)
        m.setattr(document_removals, "deferred_uris", self._deferred_uris)
        m.setattr(document_removals, "privacy_remove", self._privacy_remove)
        m.setattr(document_removals, "removed_records_of", self._removed_records_of)
        m.setattr(document_state, "head_facts", self._head_facts)
        m.setattr(document_purge, "purge_documents", self._purge_documents)
        m.setattr(decision_sources, "edges_of_source", self._edges_of_source)
        m.setattr(decision_sources, "edges_of_documents", self._edges_of_documents)
        m.setattr(decision_sources, "set_edge_state", self._set_edge_state)
        m.setattr(source_ops, "sources_lease", self._lease)
        m.setattr(leases, "cluster_lease", self._turn_lease)
        m.setattr(metrics_gauges, "set_rolling_overdue", self.gauge.append)
        m.setattr(metrics, "record_rolling", lambda **kw: self.recorded.append(kw))

    # ---- the world's contents

    def state(self, src: KnowledgeSource) -> dict[str, Any]:
        return self.states.setdefault(("acme", "docs", src.name), {})

    def rolling_since(self, src: KnowledgeSource, since: datetime = STARTED) -> None:
        self.state(src)[rolling.SINCE_KEY] = since.isoformat()

    def copy(
        self,
        uri: str,
        age: timedelta | None,
        *,
        chunk_age: timedelta | None = None,
        revision: int = 1,
        tag: str = TAG,
    ) -> None:
        """A live copy derived `age` ago (None: a legacy copy, which names no derivation),
        its chunks written then (or `chunk_age` ago)."""
        self.tag_of[uri] = tag
        self.copies[uri] = {
            "source_uri": uri,
            "file_id": f"f-{uri.rsplit('/', 1)[-1]}",
            "source_revision": "r1",
            "derived_at": (self.now - age).isoformat() if age is not None else "",
        }
        self.chunks[uri].append(self.now - (chunk_age or age or timedelta(days=40)))
        self.heads[uri] = HeadFacts(1, False, None, "-", "d1", revision, {}, (tag,))

    def retired(self, uri: str, chunk_age: timedelta, *, deleted: bool = True) -> None:
        """A copy no longer live: its head deleted (or another writer's live one)."""
        self.tag_of[uri] = TAG
        self.chunks[uri].append(self.now - chunk_age)
        self.heads[uri] = HeadFacts(2, deleted, None, "-", "d1", 1, {}, (TAG,))

    def removed_uris(self) -> list[str]:
        return [u for uris, *_ in self.calls["remove"] for u in uris]

    async def sweep(self, *, stop_in: float = 100.0) -> rolling_sweep.Tally:
        ctx = pass_context.begin(rolling_sweep.WORKER)
        try:
            return await rolling_sweep.run_once(
                stop_at=time.monotonic() + stop_in, reads=_Reads(self.sources)
            )
        finally:
            self.failures += ctx.failures
            pass_context.clear()

    # ---- the fakes

    async def _fleet_at(self, ch: Any, migration: int) -> bool:
        return self.fleet

    async def _read_below_both(self, ch: Any, migration: int, later: int) -> instances.Below:
        assert (migration, later) == (ROLLING_MINING_MIGRATION, MAIL_TERMS_MIGRATION)
        self.calls["read_below"].append(migration)
        if self.terms is None:
            raise RuntimeError("heartbeats unread")
        if self.terms is False:
            self.older_beat = self.now  # live: its beat is kept once it stops
            return instances.Below(0, 0, migration - 1)
        if self.unranged_live:
            self.unranged_beat = self.now
        epoch = datetime(1970, 1, 1, tzinfo=UTC)
        beat = self.older_beat or epoch
        # A process below the first migration is below the second too.
        later_beat = max(beat, self.unranged_beat or epoch)

        def age(at: datetime) -> int:
            return int((self.now - at).total_seconds() * 1000)

        return instances.Below(
            age(beat), age(later_beat), later - 1 if self.unranged_live else None
        )

    async def _removed_sources(self, kinds: Sequence[str]) -> list[KnowledgeSource]:
        self.calls["removed_sources"].append(list(kinds))
        return [s for s in self.sources if not s.active]

    async def _read_states_across(self, keys: Any) -> dict[Any, dict[str, str]]:
        self.calls["states"].append(dict(keys))
        return {k: {"detail": json.dumps(self.states[k])} for k in keys if k in self.states}

    async def _read_states(
        self, org: str, ns: str, sources: Any, *, maps: bool = False
    ) -> dict[str, dict[str, str]]:
        assert maps
        found = {k: self.states[(org, ns, k)] for k in sources if (org, ns, k) in self.states}
        return {k: {"state_value": "", "detail": json.dumps(v)} for k, v in found.items()}

    async def _write_state(
        self, org: str, ns: str, key: str, *, source_id: str, state_value: str, detail: Any
    ) -> None:
        self.calls["write"].append(key)
        self.states[(org, ns, key)] = json.loads(json.dumps(detail))

    async def _latest_source(self, org: str, ns: str, name: str) -> KnowledgeSource | None:
        return next((s for s in self.sources if s.name == name), None)

    async def _source_revisions(
        self, org: str, ns: str, tag: str, *, searchable_only: bool
    ) -> list[dict[str, str]]:
        assert not searchable_only
        self.calls["revisions"].append(tag)
        return [
            dict(c)
            for u, c in sorted(self.copies.items())
            if self.tag_of[u] == tag and not self.heads[u].deleted
        ]

    async def _written_by_others(self, org: str, ns: str, tag: str, uris: Any) -> set[str]:
        return self.others & set(uris)

    async def _heads_owed_at(self, org: str, ns: str, uris: Any) -> set[str]:
        return self.owed & set(uris)

    async def _homed_all(self, org: str, sources: Any) -> tuple[KnowledgeSource, ...]:
        return tuple(sources)

    async def _stale_addresses(
        self, org: str, ns: str, tag: str, *, stale_before: datetime, after: str, limit: int
    ) -> list[str]:
        self.calls["stale"].append((stale_before, after, limit))
        stale = sorted(
            u
            for u, ats in self.chunks.items()
            if self.tag_of[u] == tag and u > after and any(a < stale_before for a in ats)
        )
        return stale[:limit]

    async def _held_set(self, org: str, ns: str) -> HeldSet:
        self.calls["held_set"].append((org, ns))
        if self.holds_unreadable:
            raise HoldsUnreadable("down")
        return self.held_in.get(ns, self.held)

    async def _deferred_uris(self, org: str, ns: str, *, source_name: str) -> set[str]:
        return set(self.deferred)

    async def _privacy_remove(
        self, org: str, ns: str, uris: Sequence[str], **kw: Any
    ) -> RemoveResult:
        assert len(uris) <= rolling_sweep.EXPIRE_SLICE
        self.calls["remove"].append((list(uris), kw["cause"], kw["decided"].mechanism))
        out = RemoveResult()
        for u in uris:
            if kw["held"].covers(kw["source"].name, u):
                out.deferred.append(u)
                self.deferred.add(u)
                continue
            out.removed.append(u)
            self.heads[u] = self.heads[u]._replace(deleted=True)
            self.records[u] = [_record(u, kw["cause"])]
        return out

    async def _removed_records_of(self, org: str, ns: str, uris: Any) -> dict[str, Any]:
        return {u: self.records[u] for u in uris if u in self.records}

    async def _head_facts(self, org: str, ns: str, keys: Any) -> dict[str, HeadFacts]:
        return {k: self.heads[k] for k in keys if k in self.heads}

    async def _purge_documents(self, org: str, ns: str, uris: Any, **kw: Any) -> Any:
        assert kw["vectors"] == "window"
        self.calls["purge"].append(dict(kw["below_revision"]))
        for u in uris:  # the versions below the head go: its own chunks are the newest
            self.chunks[u] = [max(self.chunks[u])]
        return SimpleNamespace(done=list(uris))

    async def _edges_of_source(
        self, org: str, ns: str, name: str, *, after: Any, limit: int, uri_suffix: str = ""
    ) -> list[LineageEdge]:
        self.calls["edges_of_source"].append(after)
        self.calls["edges_in"].append((ns, uri_suffix))
        mine = sorted(self.edges, key=lambda e: (e.key[4], e.source_uri))
        return [
            e
            for e in mine
            if e.key[0] == e.doc_namespace == ns
            and e.source_name == name
            and e.source_uri.endswith(uri_suffix)
            and (e.key[4], e.source_uri) > after
        ][:limit]

    async def _edges_of_documents(
        self, org: str, dns: str, uris: Any, *, namespace: str
    ) -> list[LineageEdge]:
        self.calls["edges_of_documents"].append(list(uris))
        return [
            e
            for e in self.edges
            if e.key[0] == namespace and e.doc_namespace == dns and e.source_uri in uris
        ]

    async def _set_edge_state(self, edges: Any, **kw: Any) -> int:
        self.calls["set_edge_state"].append(([e.key[4] for e in edges], kw))
        stamped = {(e.key, e.source_uri) for e in edges[self.short :]}
        self.edges = [
            replace(e, state=kw["state"], cause=kw["cause"])
            if (e.key, e.source_uri) in stamped
            else e
            for e in self.edges
        ]
        return len(edges) - self.short

    @contextlib.asynccontextmanager
    async def _lease(self, org: str, ns: str, **kw: Any) -> AsyncIterator[None]:
        yield

    @contextlib.asynccontextmanager
    async def _turn_lease(self, name: str, *, ttl_s: float) -> AsyncIterator[None]:
        if any(name.endswith(b) for b in self.busy):
            raise leases.LeaseBusy(name)
        yield


def _record(uri: str, cause: str, kind: str = "privacy") -> Removal:
    return Removal(
        removal_id=f"r-{uri}",
        kind=kind,
        cause=cause,
        state="removed",
        source_name="drive",
        item_type="",
        item_time=None,
        hold_ids=(),
        pass_id="p",
        source_uri=uri,
    )


def _edge(key: str, uri: str = "https://example.com/a", **over: Any) -> LineageEdge:
    base: dict[str, Any] = dict(
        org="acme",
        key=("docs", "loom-decisions", "-", "-", key),
        doc_namespace="docs",
        source_uri=uri,
        memory_id="00000000-0000-0000-0000-0000000000a1",
        section="",
        doc_revision=1,
        origin="document",
        item_type="other_document",
        item_time=None,
        quotes=(),
        outcome_quote_sha256="",
        check_flags=(),
        state="live",
        cause="",
        kept_by="",
        pass_id="",
        source_name="drive",
        judged_version=5,
        version=7,
    )
    base.update(over)
    return LineageEdge(**base)


MIRROR = "acl-0123456789abcdef01234567"  # the namespace's mirror (`naming.is_mirror_name`)


def _mirrored() -> KnowledgeSource:
    """The drive source with its copies in its namespace's mirror, each address ending in
    its id (`mirror_uri`)."""
    return replace(_src(), access=MIRRORED_ACCESS, mirror=MIRROR)


def _mirror_state(world: World, src: KnowledgeSource) -> dict[str, Any]:
    """A mirrored source's sync state, which is its mirror's, by its id."""
    return world.states.setdefault(("acme", MIRROR, src.source_id), {})


def _in_mirror(key: str, uri: str, **over: Any) -> LineageEdge:
    """An edge of a per-item decision: the decision and the copy it cites in the mirror."""
    edge = _edge(key, uri, doc_namespace=MIRROR, **over)
    return replace(edge, key=(MIRROR, *edge.key[1:]))


def _held_in_mirror(*targets: tuple[str, str]) -> HeldSet:
    """What one active hold of the namespace naming `targets` (kind, value) covers in its
    mirror, as the sweep reads it there (`legal_holds.held_set_in`)."""
    at = NOW - timedelta(days=1)
    hold = Hold(
        org="acme",
        namespace="docs",
        hold_no=1,
        state="active",
        reason="litigation",
        targets=tuple(Target(kind, value) for kind, value in targets),
        placed_by="ada",
        placed_at=at,
        updated_by="ada",
        updated_at=at,
        released_by="",
        released_at=None,
        erased_at=None,
        version=1,
    )
    return held_set_in(MIRROR, [hold])


def _stamping(
    monkeypatch: pytest.MonkeyPatch, path: str, *, mirror: bool = False
) -> tuple[World, KnowledgeSource, list[str]]:
    """A world whose decision step reads every edge at its next sweep, by `path`: `once`
    while an older build may write, `due` by revision. Two edges of the source at two
    addresses, answered in that order; with `mirror` the source is mirrored, its copies,
    decisions and state are in its mirror, and its own namespace answers no hold."""
    src = _mirrored() if mirror else _src()
    world = World(monkeypatch, src)
    world.terms = path == "due"
    if mirror:
        _mirror_state(world, src)[rolling.SINCE_KEY] = (NOW - FORCED_SWEEP_EVERY).isoformat()
        uris = [mirror_uri(f"https://example.com/{n}", src.source_id) for n in "ab"]
        world.edges = [_in_mirror(f"decision:{n}", u) for n, u in zip("ab", uris, strict=True)]
        world.held_in = {src.namespace: HeldSet({}, {})}
    else:
        world.rolling_since(src, NOW - FORCED_SWEEP_EVERY)
        uris = ["https://example.com/a", "https://example.com/b"]
        world.edges = [_edge(f"decision:{n}", u) for n, u in zip("ab", uris, strict=True)]
    return world, src, uris


def _before_page(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    change: Callable[[], object],
    *,
    later: bool = False,
) -> None:
    """Apply `change` right before the first page of edges is answered, or with `later`
    before each page past the first: after the sweep's own read of the holds."""

    async def page(*a: Any, **kw: Any) -> list[LineageEdge]:
        if (kw["after"] != ("", "")) is later:
            change()
        return await world._edges_of_source(*a, **kw)

    monkeypatch.setattr(decision_sources, "edges_of_source", page)


def _head_tags(monkeypatch: pytest.MonkeyPatch, where: str, tagged: dict[str, str]) -> list[Any]:
    """Stand in for the head tag read: `tagged` (address -> a source name) in the
    namespace `where` and nothing elsewhere; answers the (org, namespace, addresses) asked."""
    asked: list[Any] = []

    async def tags_of(org: str, ns: str, uris: list[str], **kw: Any) -> dict[str, Any]:
        asked.append((org, ns, sorted(uris)))
        return {u: (frozenset({tagged[u]}), "") for u in uris if ns == where and u in tagged}

    monkeypatch.setattr(legal_holds.store, "source_tags_of", tags_of)
    return asked


# The state keys that record the decision step's progress: its position, the addresses
# it left, whether it is done, and by revision whether it read every edge, when that
# read began and the ranges due when it began.
_STEP_KEYS = (
    rolling.DECISIONS_AFTER_KEY,
    rolling.DECISIONS_HELD_KEY,
    rolling.DECISIONS_DONE_KEY,
    rolling.TERMS_SWEPT_KEY,
    rolling.TERMS_READ_AT_KEY,
    rolling.TERMS_SPENT_KEY,
)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Iterator[World]:
    w = World(monkeypatch, _src())
    yield w
    assert w.failures == []  # every sweep ran to its end


def _drive(world: World) -> KnowledgeSource:
    return world.sources[0]


# ---- expiry


async def test_a_copy_not_derived_again_is_removed_at_its_expire_age(world: World) -> None:
    src = _drive(world)
    world.rolling_since(src)
    world.copy("https://example.com/old", EXPIRE)
    world.copy("https://example.com/young", EXPIRE - timedelta(hours=1))
    tally = await world.sweep()
    # The time bound's mechanism, with the cause the turn taught: never `copy_expired`.
    assert world.calls["remove"] == [(["https://example.com/old"], "rolling_expired", "retention")]
    assert (tally.sources, tally.purged_unrederived) == (1, 1)
    state = world.state(src)
    assert state[rolling.PURGED_KEY] == 1
    assert state[rolling.MAX_AGE_KEY] == int((EXPIRE - timedelta(hours=1)).total_seconds())
    assert state[rolling.EXPIRY_SWEPT_KEY] == NOW.isoformat()
    # A copy that derives again records no removed revision: its next turn fetches it.
    assert state[rolling.EXPIRED_KEY] == {}


def _fed(name: str = "threads") -> KnowledgeSource:
    """A source a worker feeds, in the namespace every reader of it reads."""
    config = AssignedSourceConfig(
        version=1,
        reader="mail_threads",
        ref="mail-1",
        generation=1,
        profile_digest="d" * 64,
        selection="selected",
        changed_since=False,
        max_documents=2000,
        paused=False,
    )
    return encode_assigned_source(
        org="acme",
        namespace="docs",
        name=name,
        source_id="11111111-2222-4333-8444-000000000001",
        worker_subject="sa:mail-worker",
        registrant="ada",
        access="namespace",
        config=config,
        items=(AssignedItem(id="inbox"),),
    )


def _bounded_terms(monkeypatch: pytest.MonkeyPatch, src: KnowledgeSource) -> dict[str, str]:
    """`src`'s card terms, which bound its copies to seven days, as every card read
    answers them; a case may change them in place."""
    card = (src.namespace, src.name, src.source_id)
    terms = {"terms_override": json.dumps({"storage": "bounded", "bounded_days": 7})}

    async def read_cards(org: str, keys: Any, **_: Any) -> dict[Any, Any]:
        return {card: terms} if card in [tuple(k) for k in keys] else {}

    monkeypatch.setattr(rolling_sweep.source_windows.catalog_store, "read_cards", read_cards)
    return terms


async def test_a_worker_fed_source_under_bounded_terms_is_purged_and_never_fetched(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a source a worker feeds keeps a copy past the window its terms set, or
    when its sweep records a revision for a turn not to fetch: Loom cannot derive such a
    copy again, and the worker's next put of it writes it anew. A source a worker feeds
    under terms with no bound is not swept."""
    src = _fed()
    world = World(monkeypatch, src)
    terms = _bounded_terms(monkeypatch, src)
    world.rolling_since(src)
    tag = copy_tag(src)
    expire = rolling.Rolling(7, True).expire_age
    old, young = (assigned_uri(src.source_id, d) for d in ("conv-1", "conv-2"))
    world.copy(old, expire + timedelta(minutes=1), tag=tag)
    world.copy(young, timedelta(days=1), tag=tag)
    tally = await world.sweep()
    assert world.calls["remove"] == [([old], "rolling_expired", "retention")]
    assert tally.sources == 1 and tally.purged_unrederived == 1
    assert world.state(src)[rolling.EXPIRED_KEY] == {}
    # Terms with no bound: no window, and its clock is cleared.
    terms["terms_override"] = json.dumps({"storage": "allowed"})
    world.now += timedelta(days=2)
    world.calls.clear()
    await world.sweep()
    assert world.calls["remove"] == [] and not world.state(src).get(rolling.SINCE_KEY)


async def test_an_org_whose_cards_are_unread_leaves_only_its_worker_fed_sources_unswept(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an unread card stops the sweep of a native source, or when a worker-fed
    source whose terms are unread is swept, cleared or left out of the overdue count."""
    drive, fed = _src(), _fed()
    world = World(monkeypatch, drive, fed)

    async def read_cards(org: str, keys: Any, **_: Any) -> dict[Any, Any]:
        raise RuntimeError("cards unread")

    monkeypatch.setattr(rolling_sweep.source_windows.catalog_store, "read_cards", read_cards)
    world.rolling_since(drive)
    world.rolling_since(fed)
    world.copy("https://example.com/old", EXPIRE)
    tally = await world.sweep()
    assert world.calls["remove"] == [(["https://example.com/old"], "rolling_expired", "retention")]
    assert tally.sources == 1 and tally.overdue == 1 and world.gauge == [1]
    assert world.state(fed)[rolling.SINCE_KEY] == STARTED.isoformat()
    assert [f[0] for f in world.failures] == ["rolling sweep cards"]


async def test_a_strict_copy_is_removed_and_its_revision_recorded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = World(monkeypatch, _src(rolling_rederive=False))
    src = _drive(world)
    world.rolling_since(src)
    world.copy("https://example.com/plan", EXPIRE)
    await world.sweep()
    assert world.removed_uris() == ["https://example.com/plan"]
    assert world.state(src)[rolling.EXPIRED_KEY] == {"f-plan": "r1"}
    assert world.failures == []


async def test_a_retired_copy_is_removed_once_and_another_writers_head_is_left(
    world: World,
) -> None:
    src = _drive(world)
    world.rolling_since(src)
    world.retired("https://example.com/retired", PAST)
    world.retired("https://example.com/taken", PAST, deleted=False)
    # Removed for privacy already (another source's removal, an earlier sweep): its purge
    # is under way, so no second record.
    world.retired("https://example.com/purging", PAST)
    world.records["https://example.com/purging"] = [_record("x", "source_removed")]
    # A restorable retirement is no privacy removal.
    world.retired("https://example.com/restorable", PAST)
    world.records["https://example.com/restorable"] = [_record("x", "source_retired", "restorable")]
    tally = await world.sweep()
    assert world.removed_uris() == ["https://example.com/restorable", "https://example.com/retired"]
    assert tally.expired_retired == 2 and tally.purged_unrederived == 0
    world.now += rolling_sweep.SWEEP_EVERY
    world.calls.clear()
    await world.sweep()
    assert world.calls["remove"] == []  # their newest records are the sweep's own


async def test_a_retired_legacy_copy_waits_for_the_clocks_end(world: World) -> None:
    src = _drive(world)
    world.rolling_since(src, NOW - EXPIRE + timedelta(hours=1))
    world.retired("https://example.com/retired", timedelta(days=60))
    await world.sweep()
    assert world.calls["remove"] == []
    world.now += timedelta(hours=1)
    await world.sweep()
    assert world.removed_uris() == ["https://example.com/retired"]


async def test_a_version_below_a_fresh_copy_is_purged_below_its_head(world: World) -> None:
    src = _drive(world)
    world.rolling_since(src)
    uri = "https://example.com/plan"
    world.copy(uri, timedelta(days=2), revision=3)
    world.chunks[uri].append(NOW - PAST)  # the version it replaced
    tally = await world.sweep()
    assert world.calls["purge"] == [{uri: 3}]
    assert tally.versions_purged == 1 and world.calls["remove"] == []
    # Another writer's text below the head keeps its versions.
    world.chunks[uri].append(NOW - PAST)
    world.others = {uri}
    world.now += rolling_sweep.SWEEP_EVERY
    world.calls.clear()
    await world.sweep()
    assert world.calls["purge"] == []


async def test_a_version_below_an_unpublished_or_held_head_stays(world: World) -> None:
    src = _drive(world)
    world.rolling_since(src)
    owed, kept = "https://example.com/owed", "https://example.com/kept"
    for uri in (owed, kept):
        world.copy(uri, timedelta(days=2), revision=2)
        world.chunks[uri].append(NOW - PAST)
    world.owed = {owed}  # ClickHouse still serves the version below the new head
    world.held = HeldSet({}, {kept: (3,)})
    tally = await world.sweep()
    assert world.calls["purge"] == [] and tally.versions_purged == 0 and tally.deferred == 1
    # Once the head is published, the next sweep finds the version again.
    world.owed = set()
    world.now += rolling_sweep.SWEEP_EVERY
    tally = await world.sweep()
    assert world.calls["purge"] == [{owed: 2}] and tally.versions_purged == 1


async def test_legacy_copies_are_never_version_candidates(world: World) -> None:
    src = _drive(world)
    world.rolling_since(src, NOW - timedelta(days=10))
    for n in range(1000):
        world.copy(f"https://example.com/{n:04d}", None, chunk_age=timedelta(days=40))
    tally = await world.sweep()
    assert world.calls["purge"] == [] and world.calls["remove"] == []
    assert tally.sources == 1
    # Only once the clock reaches its end do they go, all at once.
    world.now = NOW - timedelta(days=10) + EXPIRE
    await world.sweep()
    assert len(world.removed_uris()) == 1000
    assert {len(uris) for uris, *_ in world.calls["remove"]} == {rolling_sweep.EXPIRE_SLICE}


@pytest.mark.parametrize(("stale", "statements"), [(3, 1), (25_000, 3)])
async def test_the_stale_read_is_one_statement_a_page(
    world: World, stale: int, statements: int
) -> None:
    src = _drive(world)
    world.rolling_since(src)
    for n in range(25_000):
        uri = f"https://example.com/{n:05d}"
        world.copy(uri, timedelta(days=1), revision=2)
        if n < stale:
            world.chunks[uri].append(NOW - PAST)
    await world.sweep()
    calls = world.calls["stale"]
    assert len(calls) == statements
    assert {before for before, *_ in calls} == {NOW - EXPIRE}
    assert [after for _, after, _ in calls][1:] == [
        f"https://example.com/{n:05d}" for n in (9_999, 19_999)
    ][: statements - 1]


# ---- the clock's end over a whole window


async def test_legacy_copies_derived_again_in_time_are_kept_over_the_window(world: World) -> None:
    """1,000 legacy copies, each derived again at its due time by the turns: nothing goes
    while the upstream answers, the one copy it never serves goes at the clock's end, and
    no copy waits past its re-derive age and grace once the clock is settled."""
    src = _drive(world)
    t0 = NOW
    world.rolling_since(src, t0)
    uris = [f"https://example.com/{n:04d}" for n in range(1000)]
    for u in uris:
        world.copy(u, None, chunk_age=timedelta(days=60))
    clock = rolling.Clock(rolling.Rolling(28, True), t0, timedelta(hours=48), t0)
    unreadable = uris[0]
    for hour in range(0, 27 * 24 + 1, 6):
        world.now = t0 + timedelta(hours=hour)
        now_clock = replace(clock, now=world.now)
        for u in uris[1:]:  # a turn derives each due copy again, as `rederive_due` says
            c = world.copies[u]
            derived = datetime.fromisoformat(c["derived_at"]) if c["derived_at"] else None
            if not world.heads[u].deleted and now_clock.due(derived, u) == "rederive":
                world.copy(u, timedelta(0))
        await world.sweep()
        removed = world.removed_uris()
        if world.now < t0 + EXPIRE:
            assert removed == [], hour
        else:
            assert removed == [unreadable]
            max_age = world.state(src)[rolling.MAX_AGE_KEY]
            assert max_age <= (clock.rederive_age + rolling.ALERT_GRACE).total_seconds()


# ---- overdue


async def test_an_overdue_source_is_counted_and_logged_without_an_address(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    src = _drive(world)
    world.rolling_since(src)
    clock = rolling.Clock(rolling.Rolling(28, True), STARTED, timedelta(hours=48), NOW)
    age = clock.rederive_age + rolling.ALERT_GRACE
    world.copy("https://example.com/late", age)
    with caplog.at_level(logging.WARNING, logger=rolling_sweep.__name__):
        tally = await world.sweep()
    assert tally.overdue == 1 and world.gauge == [1]
    lines = [r.getMessage() for r in caplog.records if "overdue" in r.getMessage()]
    assert lines == [
        f"rolling copies of docs/drive overdue: oldest derived {int(age.total_seconds())} s"
    ]
    # Skipped until its next sweep, it still counts by the age it recorded.
    world.now += timedelta(minutes=15)
    assert (await world.sweep()).overdue == 1 and world.gauge == [1, 1]


async def test_a_source_left_unswept_keeps_its_overdue_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an overdue source drops out of the gauge because a sweep of it read no
    holds or failed: its last sweep's age stands until a sweep reads its copies again."""
    world = World(monkeypatch, _src())
    src = _drive(world)
    world.rolling_since(src)
    clock = rolling.Clock(rolling.Rolling(28, True), STARTED, timedelta(hours=48), NOW)
    world.copy("https://example.com/late", clock.rederive_age + rolling.ALERT_GRACE)
    assert (await world.sweep()).overdue == 1
    world.now += rolling_sweep.SWEEP_EVERY
    world.holds_unreadable = True
    tally = await world.sweep()
    assert (tally.sources, tally.overdue) == (0, 1) and world.gauge == [1, 1]
    world.holds_unreadable = False

    async def failing(*_a: Any, **_k: Any) -> list[dict[str, str]]:
        raise RuntimeError("copies unread")

    monkeypatch.setattr(store, "source_revisions", failing)
    tally = await world.sweep()
    assert (tally.sources, tally.overdue) == (0, 1) and world.gauge == [1, 1, 1]
    assert [f[0] for f in world.failures] == ["rolling sweep"]


async def test_an_old_copy_of_a_worker_fed_source_counts_no_overdue(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a copy of a source a worker feeds, past its re-derive age and within its
    expire age, counts in the overdue gauge, at its sweep or at a pass that skips it: the
    worker sends no unchanged item again, so the copy waits for its next put or its
    purge, and nothing is behind."""
    src = _fed()
    world = World(monkeypatch, src)
    _bounded_terms(monkeypatch, src)
    world.rolling_since(src)
    window = rolling.worker_window(Terms("bounded", 7))
    assert window is not None
    clock = rolling.Clock(window, STARTED, timedelta(hours=48), NOW)
    old = clock.rederive_age + rolling.ALERT_GRACE
    assert old < clock.expire_age
    world.copy(assigned_uri(src.source_id, "conv-1"), old, tag=copy_tag(src))
    tally = await world.sweep()
    assert (tally.sources, tally.overdue) == (1, 0) and world.gauge == [0]
    assert world.state(src)[rolling.MAX_AGE_KEY] == int(old.total_seconds())
    world.now += timedelta(minutes=15)
    assert (await world.sweep()).overdue == 0 and world.gauge == [0, 0]


async def test_a_young_copy_and_a_removed_source_count_no_overdue(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gone = _src("gone", active=False, updated_at=NOW - timedelta(days=1))
    world = World(monkeypatch, _src(), gone)
    world.rolling_since(world.sources[0])
    world.rolling_since(gone)
    world.copy("https://example.com/a", timedelta(days=26, hours=1))
    # A removed source's copies are never derived again: their age says nothing.
    world.copy("https://example.com/b", timedelta(days=26, hours=23), tag="source:gone")
    tally = await world.sweep()
    assert (tally.sources, tally.removed_sources, tally.overdue) == (1, 1, 0)
    assert world.gauge == [0] and world.failures == []


# ---- decisions, before every live process purges confirmed ones under the terms


async def test_the_decisions_are_stamped_once_after_the_backfill_wait(world: World) -> None:
    src = _drive(world)
    world.rolling_since(src, NOW)
    world.edges = [
        _edge("decision:served"),
        _edge("decision:pinned", kept_by="pinned"),
        _edge("decision:gone", state="retired"),
        _edge("decision:kept", state="kept"),  # kept for a person: not markable
        _edge("decision:removed", cause="source_removed"),  # a privacy cause stands
    ]
    await world.sweep()
    # Before the wait nothing is read, the heartbeats included.
    assert world.calls["edges_of_source"] == world.calls["read_below"] == []
    world.now = NOW + FORCED_SWEEP_EVERY
    tally = await world.sweep()
    assert world.calls["edges_of_source"] == [("", "")]
    # A namespace source's edges are read in its namespace, by its name alone.
    assert world.calls["edges_in"] == [("docs", "")]
    stamped = {k for keys, _ in world.calls["set_edge_state"] for k in keys}
    assert stamped == {"decision:served", "decision:pinned", "decision:gone"}
    for _, kw in world.calls["set_edge_state"]:
        assert kw["cause"] == "rolling_expired" and "judged_version" not in kw
    # State and kept_by are the edges' own: the cascade then decides each by its rules.
    assert {(kw["state"], kw["kept_by"]) for _, kw in world.calls["set_edge_state"]} == {
        ("live", ""),
        ("live", "pinned"),
        ("retired", ""),
    }
    assert tally.decisions_marked == 3
    assert world.state(src)[rolling.DECISIONS_DONE_KEY] is True
    # The cascade keeps the pinned row and turns its edge live with no cause: never
    # stamped again.
    world.edges = [replace(e, cause="") for e in world.edges]
    world.calls.clear()
    for _ in range(100):
        world.now += rolling_sweep.SWEEP_EVERY
        await world.sweep()
    assert world.calls["edges_of_source"] == [] and world.calls["set_edge_state"] == []


async def test_a_connected_sources_decisions_are_stamped_too(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the step skips a source the sync worker never mined, such as a connected
    one: a decision mined from its copy in its own namespace by another caller before the
    window would outlive it."""
    world = World(monkeypatch, replace(_src(), credential_mode="connected"))
    src = _drive(world)
    world.rolling_since(src, NOW - FORCED_SWEEP_EVERY)
    world.edges = [_edge("decision:a")]
    tally = await world.sweep()
    assert world.calls["edges_of_source"] == [("", "")] and tally.decisions_marked == 1
    assert world.state(src)[rolling.DECISIONS_DONE_KEY] is True
    assert world.failures == []


async def test_a_worker_fed_namespace_sources_decisions_are_stamped_under_bounded_terms(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the step skips a source a worker feeds in the namespace every reader of
    it reads, whose terms bound its copies: the extractor mines its copies there, and a
    decision citing one would outlive the window."""
    src = _fed()
    world = World(monkeypatch, src)
    _bounded_terms(monkeypatch, src)
    world.rolling_since(src, NOW - FORCED_SWEEP_EVERY)
    cited = assigned_uri(src.source_id, "conv-1")
    world.edges = [
        _edge("decision:a", cited, source_name=src.name),
        _edge("decision:other", source_name="drive"),  # another source's: not read
    ]
    tally = await world.sweep()
    assert world.calls["edges_of_source"] == [("", "")]
    assert [keys for keys, _ in world.calls["set_edge_state"]] == [["decision:a"]]
    for _, kw in world.calls["set_edge_state"]:
        assert kw["cause"] == "rolling_expired"
    assert tally.decisions_marked == 1
    assert world.state(src)[rolling.DECISIONS_DONE_KEY] is True
    assert world.failures == []


async def test_a_mirrored_sources_decisions_in_its_mirror_are_stamped_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when, while a process that keeps a decision a person stood behind may write,
    the step leaves the decisions a per-item source mined into its mirror before a window
    bounded its copies unstamped (they would outlive the window), changes an edge's state
    or keeper, stamps an edge kept for a person, or records the step anywhere but the
    source's state in the mirror: as in the namespace, the cascade then decides each
    decision by its rules."""
    src = _mirrored()
    world = World(monkeypatch, src)
    _mirror_state(world, src)[rolling.SINCE_KEY] = (NOW - FORCED_SWEEP_EVERY).isoformat()
    own = mirror_uri("https://example.com/a", src.source_id)
    world.edges = [
        _in_mirror("decision:served", own),
        _in_mirror("decision:pinned", own, kept_by="pinned"),
        _in_mirror("decision:kept", own, state="kept"),  # kept for a person: not markable
    ]
    tally = await world.sweep()
    assert world.calls["edges_in"] == [(MIRROR, f"#{src.source_id}")]
    assert _stamped(world) == ["decision:pinned", "decision:served"]
    assert {(kw["state"], kw["kept_by"]) for _, kw in world.calls["set_edge_state"]} == {
        ("live", ""),
        ("live", "pinned"),
    }
    assert tally.decisions_marked == 2
    assert _mirror_state(world, src)[rolling.DECISIONS_DONE_KEY] is True
    assert ("acme", "docs", src.name) not in world.states
    # Done for the window: the cascade keeps the pinned row and turns its edge live with
    # no cause, and it is never stamped again.
    world.edges = [replace(e, cause="") for e in world.edges]
    world.calls.clear()
    for _ in range(3):
        world.now += rolling_sweep.SWEEP_EVERY
        await world.sweep()
    assert world.calls["edges_of_source"] == [] and world.calls["set_edge_state"] == []
    assert world.failures == []


async def test_holds_read_for_the_mirror_keep_a_mirrored_sources_decisions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a hold on a mirrored source, read through its mirror, lets the step stamp
    a decision there, or once released is not let go of; or when a document hold, which
    names an address of the namespace and keeps no copy in the mirror, keeps the decisions
    citing the mirror's copy of that item past the window."""
    src = _mirrored()
    world = World(monkeypatch, src)
    _mirror_state(world, src)[rolling.SINCE_KEY] = (NOW - FORCED_SWEEP_EVERY).isoformat()
    item = "https://example.com/held"
    world.edges = [
        _in_mirror("decision:a", mirror_uri("https://example.com/a", src.source_id)),
        _in_mirror("decision:b", mirror_uri(item, src.source_id)),
    ]
    world.held_in = {MIRROR: _held_in_mirror(("source", src.name))}
    await world.sweep()
    # A hold on the source reads nothing, the heartbeats included.
    assert world.calls["edges_of_source"] == world.calls["read_below"] == []
    assert _mirror_state(world, src).get(rolling.DECISIONS_DONE_KEY) is not True
    # Released, with a hold on the item's address in the namespace in its place.
    world.held_in = {MIRROR: _held_in_mirror(("document", item))}
    world.now += rolling_sweep.SWEEP_EVERY
    tally = await world.sweep()
    assert _stamped(world) == ["decision:a", "decision:b"] and tally.decisions_held == 0
    state = _mirror_state(world, src)
    assert state[rolling.DECISIONS_HELD_KEY] == [] and state[rolling.DECISIONS_DONE_KEY] is True
    assert world.failures == []


@pytest.mark.parametrize("path", ["once", "due"])
async def test_a_mirrored_sources_page_of_decisions_reads_the_holds_of_its_mirror(
    monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    """A mirrored source's step reads the holds beside a page for its mirror, the namespace
    it reads and stamps its edges in: a hold on the source read there leaves the page
    whole, with the step's state in the mirror, while its own namespace answers no hold."""
    world, src, _uris = _stamping(monkeypatch, path, mirror=True)
    _before_page(
        world,
        monkeypatch,
        lambda: world.held_in.__setitem__(MIRROR, _held_in_mirror(("source", src.name))),
    )
    await world.sweep()
    assert world.calls["set_edge_state"] == []
    assert world.calls["held_set"] == [("acme", MIRROR)] * 2
    state = _mirror_state(world, src)
    assert state[rolling.DECISIONS_AFTER_KEY] == ["", ""]
    if path == "once":
        assert rolling.DECISIONS_DONE_KEY not in state and rolling.TERMS_SWEPT_KEY not in state
    else:
        assert state[rolling.DECISIONS_DONE_KEY] is True
        assert state[rolling.TERMS_SWEPT_KEY] is False
    assert ("acme", "docs", src.name) not in world.states
    assert world.failures == []


async def test_a_worker_fed_mirrored_sources_decisions_in_its_mirror_are_stamped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the step leaves unstamped the decisions a mirrored source a worker feeds
    mined into its namespace's mirror before its terms bound its copies (they would outlive
    the window), stamps one citing a copy an earlier source of its name left there or one
    in the namespace, or records the step anywhere but the source's state in its
    namespace, where a worker-fed source keeps it wherever its copies live."""
    src = replace(_fed(), access=MIRRORED_ACCESS, mirror=MIRROR)
    world = World(monkeypatch, src)
    _bounded_terms(monkeypatch, src)
    world.rolling_since(src, NOW - FORCED_SWEEP_EVERY)
    earlier = "11111111-2222-4333-8444-000000000009"
    world.edges = [
        _in_mirror("decision:a", copy_uri(src, "conv-1"), source_name=src.name),
        _in_mirror(
            "decision:earlier",
            mirror_uri(assigned_uri(earlier, "conv-1"), earlier),
            source_name=src.name,
        ),
        _edge("decision:namespace", assigned_uri(src.source_id, "conv-1"), source_name=src.name),
    ]
    tally = await world.sweep()
    assert world.calls["edges_in"] == [(MIRROR, f"#{src.source_id}")]
    assert _stamped(world) == ["decision:a"] and tally.decisions_marked == 1
    for _, kw in world.calls["set_edge_state"]:
        assert kw["cause"] == "rolling_expired"
    assert world.state(src)[rolling.DECISIONS_DONE_KEY] is True
    assert ("acme", MIRROR, src.source_id) not in world.states
    assert world.failures == []


async def test_a_worker_fed_sources_edges_are_read_whole_while_a_build_that_records_no_range_may_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when, by revision, the step leaves a decision a mirrored source a worker feeds
    mined into its mirror with no range unstamped, reads its edges anywhere but there, or
    records the step anywhere but its state in its namespace; or when a complete read
    counts for the window while a build that reads no window of such a source may write:
    that build mines it under the window and records no range, so a decision it mines
    after the read would outlive the window. A native source's read is not held to it."""
    src, drive = replace(_fed(), access=MIRRORED_ACCESS, mirror=MIRROR), _src()
    world = World(monkeypatch, src, drive)
    _bounded_terms(monkeypatch, src)
    for s in (src, drive):
        world.rolling_since(s, NOW - FORCED_SWEEP_EVERY)
    world.terms, world.unranged_live = True, True
    in_mirror = (MIRROR, f"#{src.source_id}")
    world.edges = [
        _in_mirror("decision:a", copy_uri(src, "conv-1"), source_name=src.name),
        _edge("decision:native"),
    ]
    tally = await world.sweep()
    assert sorted(world.calls["edges_in"]) == [in_mirror, ("docs", "")]
    assert _stamped(world) == ["decision:a", "decision:native"] and tally.decisions_marked == 2
    state = world.state(src)
    assert state[rolling.TERMS_SWEPT_KEY] is True and state[rolling.DECISIONS_DONE_KEY] is True
    assert ("acme", MIRROR, src.source_id) not in world.states
    # The older build mines another thread into the mirror and records no range.
    world.edges.append(_in_mirror("decision:b", copy_uri(src, "conv-2"), source_name=src.name))
    world.now += rolling_sweep.SWEEP_EVERY
    world.calls.clear()
    await world.sweep()
    assert world.calls["edges_in"] == [in_mirror] and _stamped(world) == ["decision:b"]
    # It stops: the read after its last write is the window's, and the next reads nothing.
    world.unranged_live = False
    for reads in ([in_mirror], []):
        world.now += rolling_sweep.SWEEP_EVERY
        world.calls.clear()
        await world.sweep()
        assert world.calls["edges_in"] == reads
    assert world.failures == []


async def test_a_worker_fed_sources_cut_read_resumes_while_a_build_that_records_no_range_may_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when, while a build that reads no window of a worker-fed source may write, a
    read of its edges the deadline cut starts again from the first edge: a source with more
    edges than one sweep reads would never have the rest stamped. Fails too when the read
    it completes counts as complete then: no later read would find a decision that build
    mined behind the cut."""
    monkeypatch.setattr(decision_lineage, "MARK_PAGE", 2)
    src = _fed()
    world = World(monkeypatch, src)
    _bounded_terms(monkeypatch, src)
    world.rolling_since(src, NOW - FORCED_SWEEP_EVERY)
    world.terms, world.unranged_live = True, True
    uris = [assigned_uri(src.source_id, f"conv-{n}") for n in range(5)]
    world.edges = [_edge(f"decision:{n}", u, source_name=src.name) for n, u in enumerate(uris)]
    world.cut_after = ("set_edge_state", 1)
    assert (await world.sweep()).behind and _stamped(world) == ["decision:0", "decision:1"]
    assert world.state(src)[rolling.DECISIONS_AFTER_KEY] == ["decision:1", uris[1]]
    world.cut_after = None
    world.now += rolling_sweep.SWEEP_EVERY
    world.calls.clear()
    await world.sweep()
    assert world.calls["edges_of_source"][0] == ("decision:1", uris[1])
    assert _stamped(world) == ["decision:2", "decision:3", "decision:4"]
    state = world.state(src)
    assert state[rolling.TERMS_SWEPT_KEY] is True and state[rolling.DECISIONS_AFTER_KEY] == []
    # The build mined behind the cut: the next sweep reads every edge from the first.
    world.edges.append(_edge("decision:00", uris[0], source_name=src.name))
    world.now += rolling_sweep.SWEEP_EVERY
    world.calls.clear()
    await world.sweep()
    assert world.calls["edges_of_source"][0] == ("", "")
    assert _stamped(world) == ["decision:00"]
    assert world.failures == []


async def test_a_cut_read_resumed_once_a_build_that_records_no_range_stopped_does_not_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a read of a worker-fed source's edges, cut while a build that reads no
    window of it may write and resumed once that build stopped, counts as complete: it
    began before the build's last write, which may have mined behind the cut. The read
    from the first edge after it counts, and the next sweep reads no edge."""
    monkeypatch.setattr(decision_lineage, "MARK_PAGE", 2)
    src = _fed()
    world = World(monkeypatch, src)
    _bounded_terms(monkeypatch, src)
    world.rolling_since(src, NOW - FORCED_SWEEP_EVERY)
    world.terms, world.unranged_live = True, True
    uris = [assigned_uri(src.source_id, f"conv-{n}") for n in range(3)]
    world.edges = [_edge(f"decision:{n}", u, source_name=src.name) for n, u in enumerate(uris)]
    world.cut_after = ("set_edge_state", 1)
    assert (await world.sweep()).behind
    world.cut_after, world.unranged_live = None, False
    first_reads = []
    for _ in range(3):
        world.now += rolling_sweep.SWEEP_EVERY
        world.calls.clear()
        await world.sweep()
        first_reads.append(world.calls["edges_of_source"][:1])
    assert first_reads == [[("decision:1", uris[1])], [("", "")], []]
    assert world.failures == []


async def test_a_cut_read_an_older_process_may_have_written_after_starts_from_the_first_edge(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a read by revision the deadline cut resumes past its last page although
    an older process ran after it began: that process's cascade may have kept a decision
    the read stamped on an earlier page, which only a read from the first edge turns live."""
    monkeypatch.setattr(decision_lineage, "MARK_PAGE", 2)
    src = _drive(world)
    world.rolling_since(src, NOW - FORCED_SWEEP_EVERY)
    world.terms = True
    world.edges = [_edge(f"decision:{n}", f"https://example.com/{n}") for n in range(3)]
    world.cut_after = ("set_edge_state", 1)
    assert (await world.sweep()).behind and _stamped(world) == ["decision:0", "decision:1"]
    # Between the two sweeps an older build runs, and its cascade keeps the first decision.
    world.older_beat = NOW + timedelta(minutes=30)
    world.edges[0] = replace(world.edges[0], state="kept", kept_by="pinned")
    world.cut_after = None
    world.now += rolling_sweep.SWEEP_EVERY
    world.calls.clear()
    tally = await world.sweep()
    assert world.calls["edges_of_source"][0] == ("", "")
    assert _stamped(world) == ["decision:0", "decision:2"] and tally.decisions_restated == 1


async def test_a_cut_stamping_resumes_past_its_last_page(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a sweep resumes a stamping the deadline cut from the first edge: a
    decision the cascade kept and released since (its edge live with no cause) would be
    stamped a second time in the window, and every earlier page read again."""
    monkeypatch.setattr(decision_lineage, "MARK_PAGE", 2)
    src = _drive(world)
    world.rolling_since(src, NOW - FORCED_SWEEP_EVERY)
    held_uri = "https://example.com/held"
    world.edges = [
        _edge("decision:0", kept_by="pinned"),
        _edge("decision:1", held_uri),
        _edge("decision:2"),
    ]
    world.held = HeldSet({}, {held_uri: (1,)})
    world.cut_after = ("set_edge_state", 1)
    tally = await world.sweep()
    assert tally.behind and tally.decisions_marked == 1
    state = world.state(src)
    assert state[rolling.DECISIONS_AFTER_KEY] == ["decision:1", held_uri]
    assert state[rolling.DECISIONS_HELD_KEY] == [held_uri]
    # The cascade keeps the pinned decision and turns its edge live with no cause.
    world.edges = [replace(e, cause="") for e in world.edges]
    world.cut_after = None
    world.calls.clear()
    tally = await world.sweep()
    assert world.calls["edges_of_source"] == [("decision:1", held_uri)]
    assert [keys for keys, _ in world.calls["set_edge_state"]] == [["decision:2"]]
    state = world.state(src)
    assert state[rolling.DECISIONS_AFTER_KEY] == []
    # The address a hold left on the first page is still kept for the release.
    assert state[rolling.DECISIONS_HELD_KEY] == [held_uri] and tally.decisions_held == 1
    assert state[rolling.DECISIONS_DONE_KEY] is False


async def test_a_short_stamp_leaves_the_step_for_the_next_sweep(world: World) -> None:
    src = _drive(world)
    world.rolling_since(src, NOW - FORCED_SWEEP_EVERY)
    world.edges = [_edge("decision:a")]
    world.short = 1
    await world.sweep()
    assert rolling.DECISIONS_DONE_KEY not in world.state(src)
    # The page written short is read again.
    assert world.state(src)[rolling.DECISIONS_AFTER_KEY] == ["", ""]
    world.short = 0
    world.now += rolling_sweep.SWEEP_EVERY
    await world.sweep()
    assert world.calls["edges_of_source"] == [("", ""), ("", "")]
    assert world.state(src)[rolling.DECISIONS_DONE_KEY] is True


async def test_holds_defer_the_decision_step(world: World) -> None:
    src = _drive(world)
    world.rolling_since(src, NOW - FORCED_SWEEP_EVERY)
    held_uri = "https://example.com/held"
    world.edges = [_edge("decision:a"), _edge("decision:b", held_uri)]
    world.held = HeldSet({"drive": (1,)}, {})
    await world.sweep()
    # A hold on the source reads nothing, the heartbeats included.
    assert world.calls["edges_of_source"] == world.calls["read_below"] == []
    world.held = HeldSet({}, {held_uri: (2,)})
    world.now += rolling_sweep.SWEEP_EVERY
    tally = await world.sweep()
    assert [keys for keys, _ in world.calls["set_edge_state"]] == [["decision:a"]]
    assert tally.decisions_held == 1
    assert world.state(src)[rolling.DECISIONS_HELD_KEY] == [held_uri]
    assert world.state(src)[rolling.DECISIONS_DONE_KEY] is False
    # Released: the next sweep reads that address alone.
    world.held = HeldSet({}, {})
    world.now += rolling_sweep.SWEEP_EVERY
    world.calls.clear()
    await world.sweep()
    assert world.calls["edges_of_source"] == []
    assert world.calls["edges_of_documents"] == [[held_uri]]
    assert [keys for keys, _ in world.calls["set_edge_state"]] == [["decision:b"]]
    assert world.state(src)[rolling.DECISIONS_DONE_KEY] is True


@pytest.mark.parametrize("path", ["once", "due"])
async def test_a_hold_placed_after_the_sweep_read_its_holds_leaves_the_decisions_of_its_address_unstamped(
    monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    """The step reads the holds by address beside each page of edges it writes: an address
    a hold covers at that read is left unstamped, counted, and kept for the next sweeps,
    which read it alone and stamp it after the release."""
    world, src, uris = _stamping(monkeypatch, path)
    _before_page(world, monkeypatch, lambda: setattr(world, "held", HeldSet({}, {uris[1]: (2,)})))
    tally = await world.sweep()
    assert [keys for keys, _ in world.calls["set_edge_state"]] == [["decision:a"]]
    assert tally.decisions_held == 1
    state = world.state(src)
    assert state[rolling.DECISIONS_HELD_KEY] == [uris[1]]
    assert state[rolling.DECISIONS_AFTER_KEY] == []
    assert state[rolling.DECISIONS_DONE_KEY] is (path == "due")
    if path == "due":
        assert state[rolling.TERMS_SWEPT_KEY] is True
    # The sweep's own read, then the one beside the page.
    assert world.calls["held_set"] == [("acme", "docs")] * 2
    # The hold standing: the kept address is read alone, and left again.
    monkeypatch.setattr(decision_sources, "edges_of_source", world._edges_of_source)
    world.calls.clear()
    world.now += rolling_sweep.SWEEP_EVERY
    tally = await world.sweep()
    assert world.calls["edges_of_source"] == []
    assert world.calls["edges_of_documents"] == [[uris[1]]]
    assert world.calls["set_edge_state"] == [] and tally.decisions_held == 1
    assert world.state(src)[rolling.DECISIONS_HELD_KEY] == [uris[1]]
    # Released: the next sweep stamps it.
    world.held = HeldSet({}, {})
    world.calls.clear()
    world.now += rolling_sweep.SWEEP_EVERY
    tally = await world.sweep()
    assert [keys for keys, _ in world.calls["set_edge_state"]] == [["decision:b"]]
    assert tally.decisions_held == 0
    state = world.state(src)
    assert state[rolling.DECISIONS_HELD_KEY] == [] and state[rolling.DECISIONS_DONE_KEY] is True
    assert world.failures == []


@pytest.mark.parametrize("path", ["once", "due"])
async def test_a_hold_on_the_source_placed_after_the_sweep_read_its_holds_stamps_no_decision_and_keeps_the_step(
    monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    """A hold that names the source at the read beside a page leaves the page whole: no
    edge of it is written, the stored position stays before it, the sweep ends as any
    other, the next sweep defers the step with no read while the hold stands, and the
    first sweep after the release stamps the page."""
    world, src, _uris = _stamping(monkeypatch, path)
    _before_page(world, monkeypatch, lambda: setattr(world, "held", HeldSet({src.name: (1,)}, {})))
    tally = await world.sweep()
    assert world.calls["set_edge_state"] == []
    assert tally.decisions_held == 0 and tally.behind is False
    state = world.state(src)
    assert state[rolling.DECISIONS_AFTER_KEY] == ["", ""]
    assert state[rolling.DECISIONS_HELD_KEY] == []
    if path == "once":
        assert rolling.DECISIONS_DONE_KEY not in state and rolling.TERMS_SWEPT_KEY not in state
    else:
        assert state[rolling.DECISIONS_DONE_KEY] is True
        assert state[rolling.TERMS_SWEPT_KEY] is False
        assert state[rolling.TERMS_READ_AT_KEY] == NOW.isoformat()
        assert state[rolling.TERMS_SPENT_KEY] == {}
    assert rolling.EXPIRY_SWEPT_KEY in state
    assert world.calls["held_set"] == [("acme", "docs")] * 2
    left = {key: state.get(key, "absent") for key in _STEP_KEYS}
    # The hold standing: the step is deferred at its start, with no read.
    monkeypatch.setattr(decision_sources, "edges_of_source", world._edges_of_source)
    world.calls.clear()
    world.now += rolling_sweep.SWEEP_EVERY
    await world.sweep()
    assert (
        world.calls["edges_of_source"]
        == world.calls["edges_of_documents"]
        == world.calls["read_below"]
        == []
    )
    assert world.calls["held_set"] == [("acme", "docs")]
    assert {key: world.state(src).get(key, "absent") for key in _STEP_KEYS} == left
    # Released: the page is read from the stored position and stamped.
    world.held = HeldSet({}, {})
    world.calls.clear()
    world.now += rolling_sweep.SWEEP_EVERY
    await world.sweep()
    assert world.calls["edges_of_source"] == [("", "")]
    assert [keys for keys, _ in world.calls["set_edge_state"]] == [["decision:a", "decision:b"]]
    state = world.state(src)
    assert state[rolling.DECISIONS_AFTER_KEY] == [] and state[rolling.DECISIONS_DONE_KEY] is True
    if path == "due":
        assert state[rolling.TERMS_SWEPT_KEY] is True
    assert world.failures == []


@pytest.mark.parametrize("path", ["once", "due"])
async def test_a_hold_on_the_source_read_beside_a_later_page_keeps_the_pages_before_it(
    monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    """Each page has its own read of the holds: a hold that names the source at the read
    beside a later page leaves that page whole, and the stored position is the one past
    the last page written whole."""
    monkeypatch.setattr(decision_lineage, "MARK_PAGE", 1)
    world, src, uris = _stamping(monkeypatch, path)
    _before_page(
        world,
        monkeypatch,
        lambda: setattr(world, "held", HeldSet({src.name: (1,)}, {})),
        later=True,
    )
    tally = await world.sweep()
    assert [keys for keys, _ in world.calls["set_edge_state"]] == [["decision:a"]]
    assert tally.decisions_marked == 1
    assert world.calls["edges_of_source"] == [("", ""), ("decision:a", uris[0])]
    state = world.state(src)
    assert state[rolling.DECISIONS_AFTER_KEY] == ["decision:a", uris[0]]
    assert state[rolling.DECISIONS_HELD_KEY] == []
    if path == "once":
        assert rolling.DECISIONS_DONE_KEY not in state
    else:
        assert state[rolling.DECISIONS_DONE_KEY] is True
        assert state[rolling.TERMS_SWEPT_KEY] is False
    assert rolling.EXPIRY_SWEPT_KEY in state
    assert world.failures == []


async def test_a_page_left_for_a_hold_on_the_source_stores_none_of_its_addresses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A page a hold on the source leaves stores none of its addresses, one whose due edge
    is left to the cascade included: the first sweep after the release reads the page
    again and keeps that address then."""
    world, src, uris = _stamping(monkeypatch, "due")
    # A due edge that carries another removal's mark is left to the cascade.
    world.edges[1] = replace(world.edges[1], cause="optout", kept_by="pinned")
    _before_page(world, monkeypatch, lambda: setattr(world, "held", HeldSet({src.name: (1,)}, {})))
    await world.sweep()
    state = world.state(src)
    assert world.calls["set_edge_state"] == []
    assert state[rolling.DECISIONS_AFTER_KEY] == ["", ""]
    assert state[rolling.DECISIONS_HELD_KEY] == []
    world.held = HeldSet({}, {})
    monkeypatch.setattr(decision_sources, "edges_of_source", world._edges_of_source)
    world.calls.clear()
    world.now += rolling_sweep.SWEEP_EVERY
    tally = await world.sweep()
    assert [keys for keys, _ in world.calls["set_edge_state"]] == [["decision:a"]]
    assert world.state(src)[rolling.DECISIONS_HELD_KEY] == [uris[1]]
    assert tally.decisions_held == 0
    assert world.failures == []


async def test_a_source_that_rolls_again_is_stamped_again(monkeypatch: pytest.MonkeyPatch) -> None:
    attested = {"terms_attestation": {"at": "2026-11-01T00:00:00+00:00", "sha256": "0" * 64}}
    world = World(monkeypatch, _src(**attested))
    src = _drive(world)
    world.rolling_since(src, NOW - FORCED_SWEEP_EVERY)
    world.state(src)[rolling.DECISIONS_DONE_KEY] = True
    await world.sweep()
    # No longer rolling: every rolling key is cleared, and nothing else is done.
    assert world.state(src)[rolling.SINCE_KEY] == ""
    assert world.state(src)[rolling.DECISIONS_DONE_KEY] is False
    assert world.calls["remove"] == world.calls["revisions"] == []
    world.sources = [_src()]  # the attestation withdrawn: a new clock
    world.edges = [_edge("decision:a")]
    world.now += FORCED_SWEEP_EVERY
    await world.sweep()
    assert world.calls["edges_of_source"] == []  # the new clock's wait first
    world.now += FORCED_SWEEP_EVERY
    await world.sweep()
    assert world.calls["edges_of_source"] == [("", "")]
    assert world.failures == []


# ---- decisions, once every live process purges confirmed ones under the terms

A_URI, B_URI = "https://example.com/a", "https://example.com/b"


def _mining(world: World) -> KnowledgeSource:
    """The world's source with mining turned on by an admin, its clock past the wait."""
    src = replace(_drive(world), mining_enabled_at=STARTED.isoformat())
    world.sources = [src]
    world.rolling_since(src, NOW - FORCED_SWEEP_EVERY)
    world.terms = True
    return src


def _ranges(**by_uri: list[tuple[int, int, datetime]]) -> dict[str, Any]:
    return {
        {"a": A_URI, "b": B_URI}[k]: rolling.stored_ranges([rolling.Mined(*m) for m in v])
        for k, v in by_uri.items()
    }


def _stamped(world: World) -> list[str]:
    return sorted(k for keys, kw in world.calls["set_edge_state"] for k in keys)


async def test_each_decision_is_stamped_once_the_revision_it_cites_comes_due(
    world: World,
) -> None:
    """Fails when a decision is stamped before the copy revision it was mined from comes
    due, or not by then; when an edge with no mined range waits; when a decision kept for
    a person under the terms stays kept, or one kept for another cause outlives its
    revision; or when the sweeps before a range comes due read the edges again."""
    src = _mining(world)
    fresh, old = NOW - timedelta(days=1), NOW - timedelta(days=26)
    world.state(src)[rolling.MINED_KEY] = _ranges(a=[(2, 2, fresh)], b=[(1, 1, old)])
    world.edges = [
        _edge("decision:a2", A_URI, doc_revision=2),  # its range is not due yet
        _edge("decision:a1", A_URI, doc_revision=1),  # no range holds it: at once
        _edge("decision:b", B_URI, doc_revision=1),
        _edge("decision:pinned", B_URI, kept_by="pinned"),
        _edge("decision:kept", B_URI, state="kept", cause="rolling_expired", kept_by="pinned"),
        # Kept for a person once the document was deleted: due with its revision.
        _edge("decision:other", B_URI, state="kept", cause="deleted", kept_by="pinned"),
        _edge("decision:later", A_URI, state="kept", cause="deleted", doc_revision=2),
    ]
    tally = await world.sweep()
    assert _stamped(world) == [
        "decision:a1",
        "decision:b",
        "decision:kept",
        "decision:other",
        "decision:pinned",
    ]
    assert (tally.decisions_marked, tally.decisions_restated) == (3, 2)
    # Both kept edges are turned live with the terms cause, in one write.
    pass_id = world.calls["set_edge_state"][0][1]["pass_id"]
    assert [(keys, kw) for keys, kw in world.calls["set_edge_state"] if "kept_by" not in kw] == [
        (
            ["decision:kept", "decision:other"],
            dict(state="live", cause="rolling_expired", pass_id=pass_id),
        )
    ]
    state = world.state(src)
    # The range past due is dropped: an edge at its revision reads as due at once.
    assert state[rolling.MINED_KEY] == _ranges(a=[(2, 2, fresh)])
    assert state[rolling.TERMS_SWEPT_KEY] is True and state[rolling.DECISIONS_AFTER_KEY] == []
    # Not yet due at the next sweeps, which read no edge...
    world.calls.clear()
    world.now = rolling.decision_due(fresh, rolling.Rolling(28, True)) - timedelta(minutes=1)
    await world.sweep()
    assert world.calls["edges_of_source"] == [] and world.calls["set_edge_state"] == []
    # ...and stamped once it is, beside the edge kept for another cause at its revision.
    world.now += timedelta(minutes=1) + rolling_sweep.SWEEP_EVERY
    await world.sweep()
    assert world.calls["edges_of_source"] == [("", "")]
    assert _stamped(world) == ["decision:a2", "decision:later"]
    assert world.state(src)[rolling.MINED_KEY] == {}


@pytest.mark.parametrize("fleet", [False, None], ids=["behind", "unread"])
async def test_a_fleet_behind_or_unread_stamps_no_decision_of_a_mined_source(
    world: World, fleet: bool | None, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when, with an older process beside this one or heartbeats that cannot be read,
    the step falls back to stamping every edge once a window, or leaves an older process
    to do so (it reads only `rolling_decisions_done`): a decision mined from a fresh copy
    would be purged weeks before its revision comes due. Fails too when a source an older
    process keeps unstamped goes unlogged. Once the fleet is back, an older process having
    run, every edge is read again from the first."""
    src = _mining(world)
    fresh = NOW - timedelta(days=1)
    world.state(src)[rolling.MINED_KEY] = _ranges(a=[(1, 1, fresh)])
    world.edges = [_edge("decision:a", A_URI)]
    await world.sweep()
    assert _stamped(world) == [] and world.state(src)[rolling.TERMS_SWEPT_KEY] is True
    assert world.state(src)[rolling.DECISIONS_DONE_KEY] is True
    world.terms = fleet
    world.calls.clear()
    with caplog.at_level(logging.WARNING, logger=rolling_sweep.__name__):
        for _ in range(3):
            world.now += rolling_sweep.SWEEP_EVERY
            await world.sweep()
    assert world.calls["edges_of_source"] == [] and world.calls["set_edge_state"] == []
    unstamped = f"decisions of {src.namespace}/{src.name} not stamped while an older build"
    assert any(unstamped in r.getMessage() for r in caplog.records) is (fleet is False)
    # With mining off and no range left, a source stamped by revision in this window is
    # still never stamped once a window.
    world.sources = [replace(src, mining_enabled_at="")]
    world.state(src)[rolling.MINED_KEY] = {}
    world.now += rolling_sweep.SWEEP_EVERY
    await world.sweep()
    assert world.calls["edges_of_source"] == []
    world.terms = True
    world.now += rolling_sweep.SWEEP_EVERY
    await world.sweep()
    assert world.calls["edges_of_source"] == ([("", "")] if fleet is False else [])


async def test_a_source_that_mines_no_more_is_read_whole_once_then_left(world: World) -> None:
    """Fails when the first sweep after the gate leaves a decision stamped once a window
    before it, which an older build's cascade kept and released, unstamped, or a decision
    it kept for a person kept; or when a source that mines nothing and holds no range is
    read again after one whole read."""
    src = _drive(world)
    world.rolling_since(src, NOW - FORCED_SWEEP_EVERY)
    world.state(src)[rolling.DECISIONS_DONE_KEY] = True
    world.terms = True
    world.edges = [
        _edge("decision:released"),  # kept, then released by an older build's cascade
        _edge("decision:kept", state="kept", cause="rolling_expired", kept_by="pinned"),
    ]
    tally = await world.sweep()
    assert world.calls["edges_of_source"] == [("", "")]
    assert _stamped(world) == ["decision:kept", "decision:released"]
    assert (tally.decisions_marked, tally.decisions_restated) == (1, 1)
    assert world.state(src)[rolling.TERMS_SWEPT_KEY] is True
    world.calls.clear()
    for _ in range(3):
        world.now += rolling_sweep.SWEEP_EVERY
        await world.sweep()
    assert world.calls["edges_of_source"] == [] and world.calls["set_edge_state"] == []


async def test_a_mirrored_sources_decisions_mined_before_its_window_are_stamped_in_its_mirror(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the step of a mirrored source leaves the decisions a per-item source mined
    into its namespace's mirror before a window bounded its copies (it mines none once
    rolling, `mining.refusal`): each cites a copy the window bounds, and would outlive it.
    Fails too when it stamps an edge in the mirror citing the copy of another source of
    its name (an earlier one, removed), whose id ends that address, or an edge in the
    namespace citing its name, which cites no copy of it; or when the step is not done
    once the mirror's edges are read whole, so the next sweeps read them again."""
    src = _mirrored()
    world = World(monkeypatch, src)
    world.terms = True
    _mirror_state(world, src)[rolling.SINCE_KEY] = (NOW - FORCED_SWEEP_EVERY).isoformat()
    own_a, own_b = mirror_uri(A_URI, src.source_id), mirror_uri(B_URI, src.source_id)
    world.edges = [
        _in_mirror("decision:a", own_a),
        _in_mirror("decision:b", own_b, state="retired"),
        # Kept for a person once its copy was deleted: under the terms, live again.
        _in_mirror("decision:kept", own_b, state="kept", cause="deleted", kept_by="pinned"),
        _in_mirror("decision:earlier", mirror_uri(A_URI, "id-earlier")),
        _edge("decision:namespace", A_URI),
    ]
    tally = await world.sweep()
    assert world.calls["edges_in"] == [(MIRROR, f"#{src.source_id}")]
    assert _stamped(world) == ["decision:a", "decision:b", "decision:kept"]
    assert (tally.decisions_marked, tally.decisions_restated) == (2, 1)
    for _, kw in world.calls["set_edge_state"]:
        assert kw["cause"] == "rolling_expired"
    state = _mirror_state(world, src)
    assert state[rolling.DECISIONS_DONE_KEY] is True and state[rolling.TERMS_SWEPT_KEY] is True
    assert state[rolling.DECISIONS_HELD_KEY] == [] and state[rolling.DECISIONS_AFTER_KEY] == []
    world.calls.clear()
    for _ in range(3):
        world.now += rolling_sweep.SWEEP_EVERY
        await world.sweep()
    assert world.calls["edges_of_source"] == [] and world.calls["set_edge_state"] == []
    assert world.failures == []


async def test_a_whole_read_resumes_only_at_a_position_it_wrote(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the first read after the gate resumes at the position of a stamping
    made once a window before it, whose earlier pages hold kept edges it never turned
    live, or when a read of its own cut between two pages starts again from the first."""
    monkeypatch.setattr(decision_lineage, "MARK_PAGE", 2)
    src = _drive(world)
    world.rolling_since(src, NOW - FORCED_SWEEP_EVERY)
    world.state(src)[rolling.DECISIONS_AFTER_KEY] = ["decision:1", "https://example.com/1"]
    world.terms = True
    world.edges = [_edge(f"decision:{n}", f"https://example.com/{n}") for n in range(5)]
    world.cut_after = ("set_edge_state", 1)
    tally = await world.sweep()
    assert tally.behind and world.calls["edges_of_source"] == [("", "")]
    state = world.state(src)
    assert state[rolling.DECISIONS_AFTER_KEY] == ["decision:1", "https://example.com/1"]
    assert state[rolling.TERMS_SWEPT_KEY] is False
    # Begun by revision: an older build, which reads only this key, stamps none of them.
    assert state[rolling.DECISIONS_DONE_KEY] is True
    world.cut_after = None
    world.calls.clear()
    await world.sweep()
    assert world.calls["edges_of_source"][0] == ("decision:1", "https://example.com/1")
    assert _stamped(world) == ["decision:2", "decision:3", "decision:4"]
    assert world.state(src)[rolling.TERMS_SWEPT_KEY] is True


@pytest.mark.parametrize("change", ["comes_due", "merged"])
async def test_a_whole_read_finished_in_a_later_sweep_drops_only_the_ranges_due_when_it_began(
    world: World, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    """Fails when a read of every edge that a cut carried into a later sweep drops a range
    that came due during it: an edge its first page judged before its range came due, or
    before that range merged into an older one, would never be read again. Fails too when
    it keeps a range due when it began and recorded as it was since."""
    monkeypatch.setattr(decision_lineage, "MARK_PAGE", 2)
    src = _mining(world)
    window = rolling.Rolling(28, True)

    def derived(due: datetime) -> datetime:  # a copy whose decisions come due at `due`
        return due - window.expire_age + rolling.DECISION_LEAD

    hour = timedelta(hours=1)
    b_ranges = (
        [(1, 1, derived(NOW + hour / 2))]
        if change == "comes_due"
        else [(0, 0, derived(NOW - 2 * hour)), (1, 1, derived(NOW + timedelta(days=9)))]
    )
    world.state(src)[rolling.MINED_KEY] = _ranges(a=[(1, 1, derived(NOW - hour))], b=b_ranges)
    c_uri = "https://example.com/c"
    world.edges = [
        _edge("decision:0", B_URI),  # first page: not yet due
        _edge("decision:1", A_URI),  # first page: due
        _edge("decision:2", c_uri),  # second page: no range, at once
    ]
    world.cut_after = ("set_edge_state", 1)
    assert (await world.sweep()).behind and _stamped(world) == ["decision:1"]
    state = world.state(src)
    assert state[rolling.TERMS_READ_AT_KEY] == NOW.isoformat()
    assert state[rolling.TERMS_SWEPT_KEY] is False
    # Before the next sweep, the first page's edge comes due: its range's time passes, or
    # a fifth range merges it into the older one.
    if change == "merged":
        merged = rolling.Mined(0, 1, derived(NOW - 2 * hour))
        state[rolling.MINED_KEY][B_URI] = rolling.stored_ranges([merged])
    ranges = state[rolling.MINED_KEY]
    world.now = NOW + hour
    world.cut_after = None
    world.calls.clear()
    await world.sweep()
    assert world.calls["edges_of_source"][0] == ("decision:1", A_URI)
    assert _stamped(world) == ["decision:2"]
    state = world.state(src)
    assert state[rolling.TERMS_SWEPT_KEY] is True and state[rolling.TERMS_SPENT_KEY] == {}
    assert state[rolling.MINED_KEY] == {B_URI: ranges[B_URI]}
    # The next sweep reads every edge again, then drops the range that came due.
    world.now += rolling_sweep.SWEEP_EVERY
    world.calls.clear()
    await world.sweep()
    assert world.calls["edges_of_source"][0] == ("", "")
    assert _stamped(world) == ["decision:0"]
    assert world.state(src)[rolling.MINED_KEY] == {}


async def test_a_read_cut_at_every_sweep_still_drops_the_ranges_due_when_it_began(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a read of every edge that the pass's budget cuts at each sweep never drops
    a range past due: each sweep would read every edge again, and the ranges grow until
    they merge into coarse ones."""
    monkeypatch.setattr(decision_lineage, "MARK_PAGE", 1)
    src = _mining(world)
    window = rolling.Rolling(28, True)
    old = NOW - window.expire_age + rolling.DECISION_LEAD  # its decisions due now
    fresh = NOW - timedelta(days=1)
    world.state(src)[rolling.MINED_KEY] = _ranges(a=[(1, 1, old)], b=[(1, 1, fresh)])
    c_uri = "https://example.com/c"
    world.edges = [
        _edge("decision:0", A_URI),  # due with its range
        _edge("decision:1", B_URI),  # not due
        _edge("decision:2", c_uri),  # no range: at once
    ]
    for stamped in (["decision:0"], ["decision:2"]):
        world.calls.clear()
        world.cut_after = ("set_edge_state", 1)
        assert (await world.sweep()).behind and _stamped(world) == stamped
        state = world.state(src)
        assert state[rolling.TERMS_SWEPT_KEY] is False
        assert state[rolling.TERMS_SPENT_KEY] == _ranges(a=[(1, 1, old)])
        world.now += rolling_sweep.SWEEP_EVERY
    # The sweep that reaches the last edge drops the range due when the read began.
    world.calls.clear()
    await world.sweep()
    state = world.state(src)
    assert state[rolling.TERMS_SWEPT_KEY] is True and state[rolling.TERMS_SPENT_KEY] == {}
    assert state[rolling.MINED_KEY] == _ranges(b=[(1, 1, fresh)])
    # With no range due, the next sweep reads no edge.
    world.now += rolling_sweep.SWEEP_EVERY
    world.calls.clear()
    await world.sweep()
    assert world.calls["edges_of_source"] == []


async def test_an_older_process_between_two_sweeps_has_every_edge_read_again(
    world: World,
) -> None:
    """Fails when an older process that ran only between two sweeps goes unseen: its
    cascade may have kept a stamped decision for a person, and with the source read whole,
    mining off and no range, the kept edge would never be turned live."""
    src = _drive(world)
    world.rolling_since(src, NOW - FORCED_SWEEP_EVERY)
    world.terms = True
    world.edges = [_edge("decision:a")]
    await world.sweep()
    assert _stamped(world) == ["decision:a"]
    # Between the two sweeps an older build runs, and its cascade keeps the decision.
    world.older_beat = NOW + timedelta(minutes=30)
    world.edges = [replace(e, state="kept", kept_by="pinned") for e in world.edges]
    world.now += rolling_sweep.SWEEP_EVERY
    world.calls.clear()
    tally = await world.sweep()
    assert world.calls["edges_of_source"] == [("", "")]
    assert _stamped(world) == ["decision:a"] and tally.decisions_restated == 1
    # Read whole since that process last wrote: the next sweep reads nothing.
    world.now += rolling_sweep.SWEEP_EVERY
    world.calls.clear()
    await world.sweep()
    assert world.calls["edges_of_source"] == []


async def test_a_range_recorded_during_a_sweep_is_neither_stamped_nor_dropped(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the step judges the edges against the ranges the sweep read at its start:
    a copy the mining worker recorded and mined while the sweep removed copies would have
    its fresh decision stamped at once, or its range erased by the step's write, and the
    decision then stamped at once by a later read."""
    src = _mining(world)
    fresh = NOW - timedelta(hours=1)
    world.state(src)[rolling.MINED_KEY] = _ranges(a=[(1, 1, NOW - timedelta(days=26))])
    world.edges = [_edge("decision:a", A_URI)]
    revisions = store.source_revisions

    async def mined_meanwhile(*a: Any, **kw: Any) -> list[dict[str, str]]:
        # After the sweep read its state: revision 7 of B is recorded, then mined.
        state = world.state(src)
        state[rolling.MINED_KEY] = {**state[rolling.MINED_KEY], **_ranges(b=[(7, 7, fresh)])}
        world.edges.append(_edge("decision:b", B_URI, doc_revision=7))
        return await revisions(*a, **kw)

    monkeypatch.setattr(store, "source_revisions", mined_meanwhile)
    await world.sweep()
    assert _stamped(world) == ["decision:a"]
    assert world.state(src)[rolling.MINED_KEY] == _ranges(b=[(7, 7, fresh)])


async def test_an_edge_the_cascade_writes_late_is_stamped_when_its_range_comes_due(
    world: World,
) -> None:
    """Fails when an edge the decision cascade's backfill writes after a read of every
    edge (one the extractor's write left out, citing no revision) is never read: the
    mining worker mines a copy only while its range comes due past the backfill's forced
    sweep and one more sweep (`rolling.MINING_MARGIN`), so the read that the range coming
    due starts finds the edge and stamps it beside the extractor's own."""
    src = _mining(world)
    window = rolling.Rolling(28, True)
    # The soonest the worker mines a copy: its range comes due just past the margin.
    due = NOW + rolling.MINING_MARGIN + timedelta(minutes=1)
    mined = due - window.expire_age + rolling.DECISION_LEAD
    world.state(src)[rolling.MINED_KEY] = _ranges(a=[(1, 1, mined)])
    world.edges = [_edge("decision:a", A_URI)]
    await world.sweep()
    assert _stamped(world) == [] and world.state(src)[rolling.TERMS_SWEPT_KEY] is True
    # Within its forced sweep, the cascade's backfill writes the edge the extractor left out.
    world.edges.append(_edge("decision:late", A_URI, doc_revision=0, version=version_at(world.now)))
    world.now += FORCED_SWEEP_EVERY
    world.calls.clear()
    await world.sweep()
    assert world.calls["edges_of_source"] == []
    world.now = due
    await world.sweep()
    assert world.calls["edges_of_source"] == [("", "")]
    assert _stamped(world) == ["decision:a", "decision:late"]
    assert world.state(src)[rolling.MINED_KEY] == {}


async def test_an_edge_the_cascade_writes_waits_for_its_own_addresss_range(world: World) -> None:
    """Fails when an edge the decision cascade's backfill wrote (citing no revision) is
    stamped by the read another address's range starts, before any copy of its own
    address comes due: it is judged by its address's earliest range, and stamped at once
    only at an address that holds none."""
    src = _mining(world)
    window = rolling.Rolling(28, True)
    a_mined, b_mined = NOW - timedelta(days=2), NOW - timedelta(days=20)
    world.state(src)[rolling.MINED_KEY] = _ranges(
        a=[(1, 1, a_mined), (2, 2, NOW - timedelta(days=1))], b=[(1, 1, b_mined)]
    )
    world.edges = [
        _edge("decision:a", A_URI, doc_revision=2),
        _edge("decision:b", B_URI),
        _edge(
            "decision:none", "https://example.com/c", doc_revision=0, version=version_at(world.now)
        ),
    ]
    await world.sweep()
    assert _stamped(world) == ["decision:none"]
    # The backfill writes the edge of a decision mined from A that the extractor left out.
    world.edges.append(_edge("decision:late", A_URI, doc_revision=0, version=version_at(world.now)))
    # B's range comes due first: the read of every edge it starts leaves A's.
    world.now = rolling.decision_due(b_mined, window)
    world.calls.clear()
    await world.sweep()
    assert world.calls["edges_of_source"] == [("", "")]
    assert _stamped(world) == ["decision:b"]
    # A's earliest range comes due, and the backfill's edge with it; revision 2 waits.
    world.now = rolling.decision_due(a_mined, window)
    world.calls.clear()
    await world.sweep()
    assert _stamped(world) == ["decision:late"]


async def test_an_edge_the_cascade_wrote_before_mining_was_turned_on_is_stamped_at_once(
    world: World,
) -> None:
    """Fails when an edge the decision cascade's backfill wrote before mining was turned on
    (citing no revision), such as that of a confirmed decision an earlier step stamped, a
    cascade kept and an older build's cascade released, waits for the earliest range its
    address holds: its decision was mined from a copy no range records, so a wait would
    keep it past that copy's window. That holds when its state changed since mining was
    turned on, which moves its `changed_at` and not its version. The backfill's edge
    written since waits for the range."""
    src = _mining(world)
    world.state(src)[rolling.MINED_KEY] = _ranges(a=[(1, 1, NOW - timedelta(days=1))])
    written, late = STARTED - timedelta(days=1), NOW - timedelta(hours=1)
    world.edges = [
        # Released by the cascade since mining was turned on, as ClickHouse reads a time.
        _edge(
            "decision:released",
            A_URI,
            doc_revision=0,
            version=version_at(written) + 2,
            changed_at=(NOW - timedelta(hours=2)).replace(tzinfo=None),
        ),
        _edge("decision:late", A_URI, doc_revision=0, version=version_at(late), changed_at=late),
    ]
    tally = await world.sweep()
    assert world.calls["edges_of_source"] == [("", "")]
    assert _stamped(world) == ["decision:released"] and tally.decisions_marked == 1
    assert world.state(src)[rolling.MINED_KEY] == _ranges(a=[(1, 1, NOW - timedelta(days=1))])


async def test_a_mining_turn_holding_the_lease_defers_the_stamp_within_its_lead(
    world: World,
) -> None:
    """Fails when the step reads the edges while a mining turn holds the source's mining
    lease, under which a range is recorded and an edge citing it written; when such a
    sweep records its time, or leaves the pass to its next run rather than its behind
    interval; or when it does not ask the turn for the lease (`STAMP_WANTED_KEY`), at
    whose time a turn stops before its next document. A source with a mining backlog
    holds the lease most of the time, so a step put off pass after pass would stamp past
    the lead the cascade and the purge need; once the lease is free, the stamp lands and
    the ask is withdrawn."""
    src = _mining(world)
    window = rolling.Rolling(28, True)
    derived = NOW - window.expire_age + rolling.DECISION_LEAD  # its range comes due now
    world.state(src)[rolling.MINED_KEY] = _ranges(a=[(1, 1, derived)])
    world.edges = [_edge("decision:a", A_URI)]
    world.busy = {decision_mining.lease_name(src.org, src.source_id)}
    behind = timedelta(seconds=30)  # the pass's behind interval
    for _ in range(3):
        tally = await world.sweep()
        assert tally.behind and tally.sources == 1 and world.calls["edges_of_source"] == []
        state = world.state(src)
        assert state[rolling.STAMP_WANTED_KEY] == world.now.isoformat()
        assert rolling.EXPIRY_SWEPT_KEY not in state
        world.now += behind
    world.busy = set()
    tally = await world.sweep()
    assert not tally.behind and _stamped(world) == ["decision:a"]
    assert world.state(src)[rolling.STAMP_WANTED_KEY] == ""
    slack = rolling.DECISION_LEAD - FORCED_SWEEP_EVERY - PURGE_DUE_BY
    assert world.now - rolling.decision_due(derived, window) < slack


async def test_the_heartbeats_are_read_once_a_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when each rolling source's step reads the heartbeats again: a pass over N
    sources would make N identical reads."""
    world = World(monkeypatch, _src("alpha"), _src("beta"))
    for s in world.sources:
        world.rolling_since(s, NOW - FORCED_SWEEP_EVERY)
    world.terms = True
    world.edges = [
        _edge("decision:a", source_name="alpha"),
        _edge("decision:b", source_name="beta"),
    ]
    await world.sweep()
    assert world.calls["read_below"] == [ROLLING_MINING_MIGRATION]
    assert _stamped(world) == ["decision:a", "decision:b"]
    assert world.failures == []


async def test_a_held_address_is_left_and_read_alone_once_the_read_is_whole(
    world: World,
) -> None:
    """Fails when a decision at an address a hold covers is stamped, or once released is
    not, or when the sweeps after a whole read read every edge again for it."""
    src = _drive(world)
    world.rolling_since(src, NOW - FORCED_SWEEP_EVERY)
    world.terms = True
    held_uri = "https://example.com/held"
    world.edges = [_edge("decision:a"), _edge("decision:b", held_uri)]
    world.held = HeldSet({}, {held_uri: (1,)})
    tally = await world.sweep()
    assert _stamped(world) == ["decision:a"] and tally.decisions_held == 1
    assert world.state(src)[rolling.DECISIONS_HELD_KEY] == [held_uri]
    world.held = HeldSet({}, {})
    world.now += rolling_sweep.SWEEP_EVERY
    world.calls.clear()
    await world.sweep()
    assert world.calls["edges_of_source"] == []
    assert world.calls["edges_of_documents"] == [[held_uri]]
    assert _stamped(world) == ["decision:b"]
    assert world.state(src)[rolling.DECISIONS_HELD_KEY] == []


async def test_a_due_decision_another_removal_marked_is_read_again_until_the_cascade_acts(
    world: World,
) -> None:
    """Fails when a due edge that carries another privacy cause's mark is passed over for
    good: the cascade may keep its confirmed decision for that cause once the read
    dropped the range and judged the source whole, and no later read would turn it live."""
    src = _mining(world)
    old = NOW - timedelta(days=26)
    world.state(src)[rolling.MINED_KEY] = _ranges(a=[(1, 1, old)])
    world.edges = [
        _edge("decision:a", A_URI, cause="optout", kept_by="pinned"),  # its range is due
        _edge("decision:b", B_URI, cause="optout", kept_by="pinned"),  # no range: at once
    ]
    tally = await world.sweep()
    assert _stamped(world) == [] and tally.decisions_held == 0
    state = world.state(src)
    assert state[rolling.MINED_KEY] == {} and state[rolling.TERMS_SWEPT_KEY] is True
    assert state[rolling.DECISIONS_HELD_KEY] == [A_URI, B_URI]
    # The cascade has not acted yet: both are read again, alone, and left.
    world.now += rolling_sweep.SWEEP_EVERY
    world.calls.clear()
    await world.sweep()
    assert world.calls["edges_of_source"] == []
    assert world.calls["edges_of_documents"] == [[A_URI, B_URI]]
    assert _stamped(world) == []
    assert world.state(src)[rolling.DECISIONS_HELD_KEY] == [A_URI, B_URI]
    # The cascade keeps both for the person under `optout`: the next sweep turns them live
    # with the terms cause, and the sweep after reads nothing.
    world.edges = [replace(e, state="kept") for e in world.edges]
    world.now += rolling_sweep.SWEEP_EVERY
    world.calls.clear()
    tally = await world.sweep()
    assert world.calls["edges_of_documents"] == [[A_URI, B_URI]]
    assert _stamped(world) == ["decision:a", "decision:b"] and tally.decisions_restated == 2
    assert {kw["cause"] for _, kw in world.calls["set_edge_state"]} == {"rolling_expired"}
    assert world.state(src)[rolling.DECISIONS_HELD_KEY] == []
    world.now += rolling_sweep.SWEEP_EVERY
    world.calls.clear()
    await world.sweep()
    assert world.calls["edges_of_source"] == world.calls["edges_of_documents"] == []


async def test_a_source_stamped_by_revision_that_rolls_again_is_read_whole_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a source whose every edge was read in one window is not read whole in
    the next: a decision mined in between, or kept and released, would never be stamped."""
    world = World(monkeypatch, _src())
    src = _drive(world)
    world.rolling_since(src, NOW - FORCED_SWEEP_EVERY)
    world.terms = True
    world.edges = [_edge("decision:a")]
    await world.sweep()
    assert world.calls["edges_of_source"] == [("", "")]
    assert world.state(src)[rolling.TERMS_SWEPT_KEY] is True
    world.now += rolling_sweep.SWEEP_EVERY
    world.calls.clear()
    await world.sweep()
    assert world.calls["edges_of_source"] == []  # read whole in this window
    attested = {"terms_attestation": {"at": "2026-11-01T00:00:00+00:00", "sha256": "0" * 64}}
    world.sources = [_src(**attested)]  # no longer rolling: every rolling key is cleared
    world.now += rolling_sweep.SWEEP_EVERY
    await world.sweep()
    state = world.state(src)
    assert (state[rolling.TERMS_READ_AT_KEY], state[rolling.TERMS_SWEPT_KEY]) == ("", False)
    world.sources = [_src()]  # the attestation withdrawn: a new clock
    world.edges = [_edge("decision:b")]
    world.now += rolling_sweep.SWEEP_EVERY
    await world.sweep()
    assert world.calls["edges_of_source"] == []  # the new clock's wait first
    world.now += FORCED_SWEEP_EVERY
    await world.sweep()
    assert world.calls["edges_of_source"] == [("", "")]
    assert _stamped(world) == ["decision:b"]
    assert world.failures == []


# ---- removed sources


async def test_a_removed_sources_copies_go_at_their_age_then_it_is_done(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    t0 = NOW
    gone = _src(active=False, updated_at=t0)
    world = World(monkeypatch, gone)
    world.rolling_since(gone, t0 - timedelta(days=30))
    for n in range(3):
        world.copy(f"https://example.com/{n}", timedelta(days=2))
    world.retired("https://example.com/retired", timedelta(days=10))
    world.state(gone)[rolling.DECISIONS_DONE_KEY] = True
    tally = await world.sweep()
    assert tally.removed_sources == 1 and world.calls["remove"] == []
    world.now = t0 + timedelta(days=17, minutes=1)
    await world.sweep()
    assert world.removed_uris() == ["https://example.com/retired"]
    world.now = t0 + EXPIRE - timedelta(days=2)
    await world.sweep()
    assert sorted(world.removed_uris())[:3] == [f"https://example.com/{n}" for n in range(3)]
    assert rolling.REMOVED_DONE_KEY not in world.state(gone)  # before the removal's age
    world.now = t0 + EXPIRE
    await world.sweep()
    assert world.state(gone)[rolling.REMOVED_DONE_KEY] is True
    # Done: later passes read its state alone.
    world.calls.clear()
    world.now += timedelta(days=1)
    assert (await world.sweep()).removed_sources == 0
    assert world.calls["revisions"] == [] and world.calls["write"] == []
    assert world.failures == []


async def test_a_removed_source_that_never_rolled_is_skipped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = World(monkeypatch, _src(active=False, updated_at=NOW - timedelta(days=40)))
    world.copy("https://example.com/a", timedelta(days=30))
    tally = await world.sweep()
    assert tally.removed_sources == 0 and world.calls["revisions"] == []
    assert world.failures == []


# ---- fail closed, holds and skips


async def test_unread_holds_remove_nothing(world: World) -> None:
    src = _drive(world)
    world.rolling_since(src)
    world.copy("https://example.com/a", EXPIRE)
    world.holds_unreadable = True
    await world.sweep()
    assert world.calls["remove"] == [] and world.calls["write"] == []


async def test_a_held_copy_is_deferred_once(world: World, caplog: pytest.LogCaptureFixture) -> None:
    src = _drive(world)
    world.rolling_since(src)
    world.copy("https://example.com/a", EXPIRE)
    world.held = HeldSet({}, {"https://example.com/a": (4,)})
    with caplog.at_level(logging.WARNING, logger=rolling_sweep.__name__):
        tally = await world.sweep()
    assert tally.deferred == 1 and tally.purged_unrederived == 0
    assert not world.heads["https://example.com/a"].deleted
    assert any(
        "kept past their window by a legal hold: 1" in r.getMessage() for r in caplog.records
    )
    # Its deferred record stands until the release: no second record an hour later.
    world.now += rolling_sweep.SWEEP_EVERY
    world.calls.clear()
    await world.sweep()
    assert world.calls["remove"] == []


async def test_a_source_swept_within_the_interval_is_skipped(world: World) -> None:
    src = _drive(world)
    world.rolling_since(src)
    world.state(src)[rolling.EXPIRY_SWEPT_KEY] = (NOW - timedelta(minutes=59)).isoformat()
    world.copy("https://example.com/a", EXPIRE)
    tally = await world.sweep()
    assert tally.sources == 0 and world.calls["revisions"] == []


async def test_below_the_gate_nothing_is_read(world: World) -> None:
    world.fleet = False
    world.rolling_since(_drive(world))
    world.copy("https://example.com/a", EXPIRE)
    assert await world.sweep() == rolling_sweep.Tally()
    assert world.calls["removed_sources"] == [] and world.gauge == []


async def test_a_source_a_turn_holds_waits_for_the_next_pass(world: World) -> None:
    src = _drive(world)
    world.rolling_since(src)
    world.copy("https://example.com/a", EXPIRE)
    world.busy = {"drive"}
    tally = await world.sweep()
    assert tally.sources == 0 and world.calls["remove"] == [] and world.gauge == [0]


async def test_the_deadline_leaves_the_pass_behind_and_publishes_nothing(world: World) -> None:
    src = _drive(world)
    world.rolling_since(src)
    world.copy("https://example.com/a", EXPIRE)
    tally = await world.sweep(stop_in=-1.0)
    assert tally.behind and tally.sources == 0 and world.gauge == []


async def test_a_sweep_cut_between_removal_slices_is_finished_first_next_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a sweep the deadline cuts between two removal calls records a sweep time,
    loses the copies it removed, purges versions or stamps decisions past the deadline, or
    is not taken first by the next pass."""
    world = World(monkeypatch, _src("alpha"), _src(rolling_rederive=False))
    alpha, src = world.sources
    for s in (alpha, src):
        world.rolling_since(s, NOW - FORCED_SWEEP_EVERY - EXPIRE)
    world.state(alpha)[rolling.DECISIONS_DONE_KEY] = True
    world.copy("https://example.com/alpha", timedelta(days=1), tag="source:alpha")
    due = [f"https://example.com/{n:03d}" for n in range(rolling_sweep.EXPIRE_SLICE + 50)]
    for uri in due:
        world.copy(uri, EXPIRE)
    fresh = "https://example.com/fresh"
    world.copy(fresh, timedelta(days=2), revision=2)
    world.chunks[fresh].append(NOW - PAST)  # a version below its head
    world.edges = [_edge("decision:a")]
    world.cut_after = ("remove", 1)
    tally = await world.sweep()
    assert tally.behind and tally.purged_unrederived == rolling_sweep.EXPIRE_SLICE
    state = world.state(src)
    assert rolling.EXPIRY_SWEPT_KEY not in state
    assert state[rolling.PURGED_KEY] == rolling_sweep.EXPIRE_SLICE
    # Every due revision is recorded, the removed ones among them: none is fetched again.
    assert len(state[rolling.EXPIRED_KEY]) == len(due)
    assert world.calls["purge"] == [] and world.calls["edges_of_source"] == []
    assert world.gauge == []  # a pass behind publishes no count
    world.cut_after = None
    world.now += rolling_sweep.SWEEP_EVERY
    world.calls.clear()
    tally = await world.sweep()
    assert world.calls["revisions"] == ["source:drive", "source:alpha"]  # the cut one first
    assert not tally.behind and tally.purged_unrederived == 50
    assert world.calls["purge"] == [{fresh: 2}] and world.calls["edges_of_source"] == [("", "")]
    state = world.state(src)
    assert state[rolling.PURGED_KEY] == len(due) and rolling.EXPIRY_SWEPT_KEY in state
    assert world.failures == []


@pytest.mark.parametrize("step", ["purge", "set_edge_state"])
async def test_the_deadline_stops_the_version_purge_and_the_decision_pages(
    world: World, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    """Fails when the version purge or the decision step runs past the deadline: each stops
    between two calls, and the sweep records no sweep time and no finished step."""
    monkeypatch.setattr(decision_lineage, "MARK_PAGE", 2)
    src = _drive(world)
    world.rolling_since(src)
    fresh = [f"https://example.com/{n:04d}" for n in range(document_purge.MAX_ADDRESSES + 1)]
    for uri in fresh if step == "purge" else fresh[:1]:
        world.copy(uri, timedelta(days=2), revision=2)
        world.chunks[uri].append(NOW - PAST)
    world.edges = [_edge(f"decision:{n}") for n in range(3)]
    world.cut_after = (step, 1)
    tally = await world.sweep()
    assert tally.behind and len(world.calls[step]) == 1
    state = world.state(src)
    assert rolling.EXPIRY_SWEPT_KEY not in state and rolling.DECISIONS_DONE_KEY not in state
    if step == "set_edge_state":  # one page stamped, the next left for the next sweep
        assert world.calls["edges_of_source"] == [("", "")] and tally.decisions_marked == 2
    world.cut_after = None
    world.calls.clear()
    await world.sweep()
    assert world.state(src)[rolling.DECISIONS_DONE_KEY] is True


async def test_a_failure_after_the_removals_still_records_them(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when a step after the removals that raises loses a strict source's removed
    revisions, so its next turn fetches a removed copy again, or the count of them in the
    source's state, the pass's counts, the metric or the log."""
    world = World(monkeypatch, _src(rolling_rederive=False))
    src = _drive(world)
    world.rolling_since(src)
    world.copy("https://example.com/plan", EXPIRE)
    fresh = "https://example.com/fresh"
    world.copy(fresh, timedelta(days=2), revision=2)
    world.chunks[fresh].append(NOW - PAST)

    async def failing(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("purge failed")

    monkeypatch.setattr(document_purge, "purge_documents", failing)
    with caplog.at_level(logging.INFO, logger=rolling_sweep.__name__):
        tally = await world.sweep()
    assert world.removed_uris() == ["https://example.com/plan"]
    assert [f[0] for f in world.failures] == ["rolling sweep"]
    assert (tally.sources, tally.purged_unrederived) == (1, 1)
    assert world.recorded == [dict(purged_unrederived=1, expired_retired=0, versions_purged=0)]
    assert any("1 removed unrederived" in r.getMessage() for r in caplog.records)
    state = world.state(src)
    assert state[rolling.EXPIRED_KEY] == {"f-plan": "r1"} and state[rolling.PURGED_KEY] == 1
    assert rolling.EXPIRY_SWEPT_KEY not in state  # the next pass sweeps it again


async def test_a_strict_sources_revisions_are_recorded_before_the_first_removal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a strict source's due revisions are written only after its removals: a
    process stopped between a removal and that write loses them, and the next turn fetches
    the removed revision again."""
    world = World(monkeypatch, _src(rolling_rederive=False))
    src = _drive(world)
    world.rolling_since(src)
    world.copy("https://example.com/plan", EXPIRE)
    remove = world._privacy_remove
    seen: list[Any] = []

    async def stopped(org: str, ns: str, uris: Sequence[str], **kw: Any) -> RemoveResult:
        seen.append(world.state(src).get(rolling.EXPIRED_KEY))
        return await remove(org, ns, uris, **kw)

    monkeypatch.setattr(document_removals, "privacy_remove", stopped)
    await world.sweep()
    assert seen == [{"f-plan": "r1"}]
    # With nothing newly due, the sweep writes its state once.
    world.now += rolling_sweep.SWEEP_EVERY
    world.calls.clear()
    await world.sweep()
    assert world.calls["write"] == ["drive"]


async def test_a_hold_placed_after_the_sweep_read_its_holds_keeps_the_versions_below(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The sweep reads the holds by address before each purge call of versions below live
    copies: an address a hold covers at that read keeps its versions and counts deferred."""
    src = _drive(world)
    world.rolling_since(src)
    uri = "https://example.com/plan"
    world.copy(uri, timedelta(days=2), revision=3)
    world.chunks[uri].append(NOW - PAST)  # the version it replaced

    async def stale_then_held(org: str, ns: str, tag: str, **kw: Any) -> list[str]:
        # The stale read follows the sweep's own read of the holds.
        world.held = HeldSet({}, {uri: (3,)})
        return await world._stale_addresses(org, ns, tag, **kw)

    monkeypatch.setattr(rolling_store, "stale_addresses", stale_then_held)
    tally = await world.sweep()
    assert world.calls["purge"] == []
    assert tally.versions_purged == 0 and tally.deferred == 1


async def test_a_hold_placed_on_one_copy_of_a_purge_call_leaves_the_other_purged_below_its_head(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The read before a purge call takes the addresses a hold covers out of it, and the
    rest of the call goes on: the purge names the other copy alone, below its own head,
    and the held one counts deferred."""
    src = _drive(world)
    world.rolling_since(src)
    held, free = "https://example.com/held", "https://example.com/plan"
    world.copy(held, timedelta(days=2), revision=2)
    world.copy(free, timedelta(days=2), revision=3)
    for uri in (held, free):
        world.chunks[uri].append(NOW - PAST)  # the version it replaced

    async def stale_then_held(org: str, ns: str, tag: str, **kw: Any) -> list[str]:
        # The stale read follows the sweep's own read of the holds.
        world.held = HeldSet({}, {held: (3,)})
        return await world._stale_addresses(org, ns, tag, **kw)

    monkeypatch.setattr(rolling_store, "stale_addresses", stale_then_held)
    tally = await world.sweep()
    assert world.calls["purge"] == [{free: 3}]
    assert tally.versions_purged == 1 and tally.counts()["rolling_deferred"] == 1


async def test_a_hold_placed_in_a_mirror_after_the_sweep_read_its_holds_keeps_the_versions_below(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A mirrored source's sweep reads the holds before a purge call for the mirror, the
    namespace the purge names: a copy a hold on its source covers there at that read, by
    its head's `source:` tag, keeps its versions and counts deferred."""
    src = replace(_src(), access=MIRRORED_ACCESS, mirror="docs-mirror")
    world = World(monkeypatch, src)
    mirror, own_tag = home(src)  # where its copies live, and the tag that marks them its own
    world.states[("acme", mirror, src.source_id)] = {rolling.SINCE_KEY: STARTED.isoformat()}
    uri = "https://example.com/plan"
    world.copy(uri, timedelta(days=2), revision=3, tag=own_tag)
    world.chunks[uri].append(NOW - PAST)  # the version it replaced

    async def tags_of(org: str, ns: str, uris: list[str], **kw: Any) -> dict[str, Any]:
        # A copy's head names its source, and is stored in the mirror alone.
        return {u: (frozenset({src.name}), "") for u in uris} if ns == mirror else {}

    async def stale_then_held(org: str, ns: str, tag: str, **kw: Any) -> list[str]:
        # The stale read follows the sweep's own read of the holds.
        world.held_in[mirror] = HeldSet({src.name: (3,)}, {})
        return await world._stale_addresses(org, ns, tag, **kw)

    monkeypatch.setattr(rolling_store, "stale_addresses", stale_then_held)
    monkeypatch.setattr(legal_holds.store, "source_tags_of", tags_of)
    tally = await world.sweep()
    assert tally.sources == 1 and world.calls["purge"] == []
    assert tally.versions_purged == 0 and tally.counts()["rolling_deferred"] == 1
    assert world.failures == []


async def test_holds_unread_beside_a_purge_of_versions_end_the_sweep_and_purge_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Holds that cannot be read beside a purge call of versions purge nothing: the sweep
    ends as a failed one, noted on the pass, and records no sweep time, so the next pass
    takes the source again."""
    world = World(monkeypatch, _src())
    src = _drive(world)
    world.rolling_since(src)
    uri = "https://example.com/plan"
    world.copy(uri, timedelta(days=2), revision=3)
    world.chunks[uri].append(NOW - PAST)

    async def stale_then_unread(org: str, ns: str, tag: str, **kw: Any) -> list[str]:
        world.holds_unreadable = True
        return await world._stale_addresses(org, ns, tag, **kw)

    monkeypatch.setattr(rolling_store, "stale_addresses", stale_then_unread)
    tally = await world.sweep()
    assert world.calls["purge"] == [] and tally.versions_purged == 0
    assert [f[0] for f in world.failures] == ["rolling sweep"]
    assert rolling.EXPIRY_SWEPT_KEY not in world.state(src)


@pytest.mark.parametrize("unread", ["set", "heads"])
@pytest.mark.parametrize("later", [False, True])
@pytest.mark.parametrize("path", ["once", "due"])
async def test_holds_unread_beside_a_page_of_decisions_stamp_nothing_of_it_and_end_the_sweep(
    monkeypatch: pytest.MonkeyPatch, path: str, later: bool, unread: str
) -> None:
    """Holds that cannot be read beside a page of edges stamp nothing of that page, whether
    the read that fails is the held set's or, under a hold that names another source, the
    read of the heads at the page's addresses: the sweep ends as a failed one, noted on the
    pass, and records nothing of the step's progress and no sweep time, so the next pass
    takes the source again and reads from the stored position."""
    if later:
        monkeypatch.setattr(decision_lineage, "MARK_PAGE", 1)
    world, src, uris = _stamping(monkeypatch, path)
    heads_down: list[bool] = []  # holds an entry while the heads cannot be read

    async def tags_of(*_a: Any, **_k: Any) -> dict[str, Any]:
        if heads_down:
            raise ConnectionError("store down")
        return {}  # no head names the held source

    def fail() -> None:
        if unread == "heads":
            heads_down.append(True)
        else:
            world.holds_unreadable = True

    if unread == "heads":
        # A hold on another source: the read by address reads the heads of the page.
        world.held = HeldSet({"plans": (3,)}, {})
        monkeypatch.setattr(legal_holds.store, "source_tags_of", tags_of)
    _before_page(world, monkeypatch, fail, later=later)
    await world.sweep()
    stamped = [keys for keys, _ in world.calls["set_edge_state"]]
    assert stamped == ([["decision:a"]] if later else [])
    assert [f[0] for f in world.failures] == ["rolling sweep"]
    state = world.state(src)
    for key in (*_STEP_KEYS, rolling.EXPIRY_SWEPT_KEY):
        assert key not in state
    # The holds read again: the next pass takes the source at the same time.
    world.holds_unreadable = False
    heads_down.clear()
    monkeypatch.setattr(decision_sources, "edges_of_source", world._edges_of_source)
    world.calls.clear()
    await world.sweep()
    stamped = [keys for keys, _ in world.calls["set_edge_state"]]
    if later:  # the first page is found stamped
        assert stamped == [["decision:b"]]
        assert world.calls["edges_of_source"] == [
            ("", ""),
            ("decision:a", uris[0]),
            ("decision:b", uris[1]),
        ]
    else:
        assert stamped == [["decision:a", "decision:b"]]
        assert world.calls["edges_of_source"] == [("", "")]
    state = world.state(src)
    assert state[rolling.DECISIONS_AFTER_KEY] == [] and state[rolling.DECISIONS_HELD_KEY] == []
    assert state[rolling.DECISIONS_DONE_KEY] is True
    if path == "due":
        assert state[rolling.TERMS_SWEPT_KEY] is True
    assert rolling.EXPIRY_SWEPT_KEY in state
    assert [f[0] for f in world.failures] == ["rolling sweep"]


@pytest.mark.parametrize("mirror", [False, True])
@pytest.mark.parametrize("path", ["once", "due"])
async def test_an_edge_whose_head_another_held_source_tags_is_left_unstamped(
    monkeypatch: pytest.MonkeyPatch, path: str, mirror: bool
) -> None:
    """The read beside a page is the read by address: where a hold names a source, it reads
    the head tags of the page's addresses in the namespace the step stamps in, and an
    address whose head carries that source's name is left unstamped, counted and kept."""
    world, src, uris = _stamping(monkeypatch, path, mirror=mirror)
    ns = MIRROR if mirror else "docs"
    if mirror:
        world.held_in[MIRROR] = HeldSet({"plans": (3,)}, {})
    else:
        world.held = HeldSet({"plans": (3,)}, {})
    asked = _head_tags(monkeypatch, ns, {uris[1]: "plans"})
    tally = await world.sweep()
    assert [keys for keys, _ in world.calls["set_edge_state"]] == [["decision:a"]]
    assert tally.decisions_held == 1
    state = _mirror_state(world, src) if mirror else world.state(src)
    assert state[rolling.DECISIONS_HELD_KEY] == [uris[1]]
    assert state[rolling.DECISIONS_AFTER_KEY] == []
    assert state[rolling.DECISIONS_DONE_KEY] is (path == "due")
    assert asked == [("acme", ns, uris)]
    assert world.calls["held_set"] == [("acme", ns)] * 2
    assert world.failures == []


@pytest.mark.parametrize("path", ["once", "due"])
async def test_a_hold_on_the_source_read_beside_the_kept_addresses_writes_and_stores_nothing(
    monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    """A hold that names the source at the read beside the kept addresses, which a sweep
    reads alone, writes no edge and stores nothing: the kept addresses stay as stored."""
    world, src, uris = _stamping(monkeypatch, path)
    world.held = HeldSet({}, {uris[1]: (2,)})
    await world.sweep()
    assert [keys for keys, _ in world.calls["set_edge_state"]] == [["decision:a"]]
    assert world.state(src)[rolling.DECISIONS_HELD_KEY] == [uris[1]]
    before = dict(world.state(src))
    world.held = HeldSet({}, {})
    world.calls.clear()
    world.now += rolling_sweep.SWEEP_EVERY

    async def kept_then_held(*a: Any, **kw: Any) -> list[LineageEdge]:
        # The read of the kept addresses follows the sweep's own read of the holds.
        world.held = HeldSet({src.name: (1,)}, {})
        return await world._edges_of_documents(*a, **kw)

    monkeypatch.setattr(decision_sources, "edges_of_documents", kept_then_held)
    tally = await world.sweep()
    assert world.calls["set_edge_state"] == [] and tally.decisions_held == 0
    state = world.state(src)
    for key in _STEP_KEYS:
        assert state.get(key, "absent") == before.get(key, "absent")
    assert world.failures == []


@pytest.mark.parametrize("path", ["once", "due"])
async def test_holds_unread_beside_the_kept_addresses_stamp_nothing_and_end_the_sweep(
    monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    """Holds that cannot be read beside the kept addresses, which a sweep reads alone, stamp
    no edge citing them: the sweep ends as a failed one, noted on the pass, and the step's
    progress and the sweep time stay as stored, so the next pass takes the source again."""
    world, src, uris = _stamping(monkeypatch, path)
    world.held = HeldSet({}, {uris[1]: (2,)})
    await world.sweep()
    assert [keys for keys, _ in world.calls["set_edge_state"]] == [["decision:a"]]
    assert world.state(src)[rolling.DECISIONS_HELD_KEY] == [uris[1]]
    before = dict(world.state(src))
    world.held = HeldSet({}, {})
    world.calls.clear()
    world.now += rolling_sweep.SWEEP_EVERY

    async def kept_then_unread(*a: Any, **kw: Any) -> list[LineageEdge]:
        # The read of the kept addresses follows the sweep's own read of the holds.
        world.holds_unreadable = True
        return await world._edges_of_documents(*a, **kw)

    monkeypatch.setattr(decision_sources, "edges_of_documents", kept_then_unread)
    await world.sweep()
    assert world.calls["edges_of_documents"] == [[uris[1]]]
    assert world.calls["set_edge_state"] == []
    assert [f[0] for f in world.failures] == ["rolling sweep"]
    state = world.state(src)
    for key in _STEP_KEYS:
        assert state.get(key, "absent") == before.get(key, "absent")
    assert state[rolling.EXPIRY_SWEPT_KEY] == before[rolling.EXPIRY_SWEPT_KEY]
