"""The `decision_mining` worker's pass (`server.knowledge.app.decision_mining`) over an
in-memory registry, document store, turn maps and mining table: what discovery finds and
backfills, which rows a pass mines, in which order and under which bounds, and what it
records for the rest."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import itertools
import json
import time
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import leases
from server.core.ch import sequential_reads_active
from server.core.errors import ModelCallRefused
from server.core.hashing import sha256_document_text
from server.core.naming import is_shadow, shadow_of
from server.knowledge.app import decision_mining as dm
from server.knowledge.domain import failures, mining, rolling
from server.knowledge.domain import source_controls as controls_domain
from server.knowledge.domain.recording_copies import SUMMARY_FORMAT
from server.knowledge.domain.source_contract import Terms
from server.knowledge.domain.sources import (
    LIVE_CARDS_ACTOR,
    MIRRORED_ACCESS,
    NAMESPACE_ACCESS,
    REPO_DOCUMENTS_ACTOR,
    SYNC_WORKER_ACTOR,
    KnowledgeSource,
    copy_tag,
)
from server.knowledge.store import decision_mining as mining_store
from server.knowledge.store import source_controls as controls_store
from server.knowledge.store.decision_mining import MiningRow
from server.knowledge.workers.decision_mining import outcome
from server.memory.app.decision_extract import ExtractReport
from server.settings import settings
from server.workers import pass_context
from tests.unit.test_knowledge_sources import ATTESTED, FOLDER
from tests.unit.test_source_uri_prefix import _assigned

ORG = "acme"
OTHER = "globex"
NS = "docs"
DECKS = "00000000-0000-4000-8000-0000000000d1"
NOTES = "00000000-0000-4000-8000-0000000000d2"
CHAT = "00000000-0000-4000-8000-0000000000c1"
# The namespace's mirror, where a per-item source's copies live.
MIRROR = "acl-0123456789abcdef01234567"
# The namespace's derived shadow, where a document stored under a label that names a
# namespace lives.
APART = shadow_of(NS)
# The instant the pass's clock reads (`utc_now`), fixed for the run; the row versions are
# the wall clock's, as the store's are, so they follow it.
NOW = datetime.now(UTC)
_META = (
    "source_revision",
    "text_sha256",
    "source_item_type",
    "ingested_format",
    "source_kind",
    "source_created_at",
    "source_modified_at",
)


def _drive(name: str = "decks", source_id: str = DECKS, **kw: Any) -> KnowledgeSource:
    """A Drive source holding a terms attestation: not rolling, so its switch decides."""
    return KnowledgeSource(
        org=kw.pop("org", ORG),
        namespace=NS,
        name=name,
        kind="gdrive",
        source_id=source_id,
        config={"folder_ids": [FOLDER]},
        kind_options=kw.pop("kind_options", ATTESTED),
        **kw,
    )


def _other(name: str, source_id: str) -> KnowledgeSource:
    """A source of another org, in a namespace of its own: the in-memory store keys a
    document by namespace and address."""
    return dataclasses.replace(_drive(name, source_id, org=OTHER), namespace=f"{OTHER}-docs")


def _chat() -> KnowledgeSource:
    return KnowledgeSource(org=ORG, namespace=NS, name="chat", kind="slack", source_id=CHAT)


_QUEUED_SPENT = ("queued", mining.QUEUED_SPENT)


class _Table:
    """`loom.decision_mining` read FINAL: the newest version of each key."""

    def __init__(self) -> None:
        self.rows: dict[tuple[str, str, str, str], MiningRow] = {}
        self.ripe_reads = 0
        self.held_reads = 0

    async def write(self, org: str, rows: Any, **_: Any) -> None:
        for r in rows:
            held = self.rows.get((org, *r.key))
            if held is None or r.version >= held.version:
                self.rows[(org, *r.key)] = r

    async def ripe_batch(
        self, org: str, ids: Any, now: datetime, limit: int, *, spent: Any = (), **_: Any
    ) -> list[MiningRow]:
        self.ripe_reads += 1
        found = sorted(
            (
                r
                for (o, *_k), r in self.rows.items()
                if o == org
                and r.source_id in ids
                and r.state in mining_store.OPEN_STATES
                and not (r.state == "queued" and r.source_id in spent)
                and r.ripe_at <= now
            ),
            key=lambda r: (
                r.source_id,
                r.tries == 0,
                -r.said_at.timestamp(),
                r.doc_namespace,
                r.source_uri,
            ),
        )
        per: dict[str, int] = {}
        out = []
        for r in found:
            per[r.source_id] = per.get(r.source_id, 0) + 1
            if per[r.source_id] <= limit:
                out.append(r)
        return out

    async def forget(self, org: str, ns: str, uris: Any, **_: Any) -> None:
        for key in [k for k in self.rows if k[0] == org and k[2] == ns and k[3] in uris]:
            del self.rows[key]

    async def counts(self, org: str, ids: Any, **_: Any) -> dict[str, mining_store.Counts]:
        """`store.counts` over the table: a held chat document is not pending, and the
        reason is the newest of a row that waits or failed."""
        out = {}
        for sid in set(ids):
            rows = [r for (o, s, *_k), r in self.rows.items() if (o, s) == (org, sid)]
            if not rows:
                continue
            opened = [r for r in rows if r.state in mining_store.OPEN_STATES]
            held = [r for r in opened if r.reason in ("pending_notice", "no_entry")]
            told = [r for r in rows if r.reason and (r in opened or r.state == "failed")]
            out[sid] = mining_store.Counts(
                pending=len(opened) - len(held),
                mined=sum(r.state == "mined" for r in rows),
                failed=sum(r.state == "failed" for r in rows),
                last_mined_at=max((r.mined_at for r in rows if r.mined_at), default=None),
                reason=max(told, key=lambda r: r.version).reason if told else "",
                queued=sum(r.state == "queued" for r in rows),
                queued_since=min(
                    (r.version for r in rows if (r.state, r.reason) == _QUEUED_SPENT),
                    default=0,
                ),
            )
        return out

    async def held_counts(self, keys: Any, **_: Any) -> tuple[int, int]:
        self.held_reads += 1
        wanted = set(keys)
        held = [
            r.reason
            for (o, s, *_k), r in self.rows.items()
            if (o, s) in wanted and r.state == "waiting"
        ]
        return held.count("pending_notice"), held.count("no_entry")

    def _rewrite(self, org: str, sid: str, match: Any, version: int, **change: Any) -> None:
        for key, r in list(self.rows.items()):
            if key[:2] == (org, sid) and match(r):
                self.rows[key] = dataclasses.replace(
                    r, version=max(r.version + 1, version), **change
                )

    async def queue_ripe(
        self, org: str, sid: str, now: datetime, reason: str, version: int, **_: Any
    ) -> None:
        self._rewrite(
            org,
            sid,
            lambda r: (
                (r.state == "pending" or (r.state == "queued" and r.reason != reason))
                and r.ripe_at <= now
            ),
            version,
            state="queued",
            reason=reason,
        )

    async def reopen(self, org: str, sid: str, reasons: Any, version: int, **_: Any) -> None:
        self._rewrite(
            org,
            sid,
            lambda r: r.state == "skipped" and r.reason in reasons,
            version,
            state="pending",
            reason="",
        )

    def of(self, uri: str, source_id: str = DECKS) -> MiningRow:
        return self.rows[(ORG, source_id, NS, uri)]


class _World:
    def __init__(self) -> None:
        self.sources: list[KnowledgeSource] = [_drive()]
        self.controls: dict[tuple[str, str], dict[str, Any]] = {}
        # (namespace, card key, source id) -> the card's columns.
        self.cards: dict[tuple[str, str, str], dict[str, Any]] = {}
        self.docs: dict[tuple[str, str], dict[str, Any]] = {}
        self.said: dict[tuple[str, str, int], datetime] = {}
        self.states: dict[str, dict[str, str]] = {}
        self.follow: dict[str, dict[str, Any]] = {}
        self.table = _Table()
        self.cursor: dict[str, Any] = {}
        # loom.code_index_state rows of the sources' own namespaces: (org, ns, key) -> value.
        self.state: dict[tuple[str, str, str], str] = {}
        self.state_writes = 0
        # What a replica behind on the writes answers a read outside `sequential_reads()`
        # (`lag`): "state", "rows" or "cursor" -> that store as it was.
        self.behind: dict[str, dict[Any, Any]] = {}
        # Each write's version, as the store's: nanoseconds of the wall clock.
        self.clock = 0
        self.fleet = True
        # Whether every live build keeps a decision's removals (`decision_gates`).
        self.removals_ready = True
        self.busy: set[str] = set()
        self.off: Any = frozenset()
        self.no_model = ""
        self.over_cap: set[tuple[str, str]] = set()
        self.answer: Any = None  # a report, a callable making one, or an exception
        self.mined: list[tuple[str, str, Any]] = []
        # (address, the decision keys its run was asked to compare again) of each run.
        self.compared: list[tuple[str, tuple[str, ...]]] = []
        # (address, the rolling copy its run was held to) of each run.
        self.rolling_copies: list[tuple[str, rolling.Recorded | None]] = []
        # (address, the source and window its run judges the copy by) of each run.
        self.mined_for: list[tuple[str, Any]] = []
        self.scans: list[dict[str, Any]] = []
        # The (tag, after) of each backfill page read in a home, and in a home's shadow.
        self.pages: list[tuple[str, str]] = []
        self.apart_pages: list[tuple[str, str]] = []
        self.cost_rows: list[dict[str, Any]] = []
        self.gauge: list[tuple[int, int]] = []
        self.running = 0
        self.most = 0
        self.gate: asyncio.Event | None = None
        # What each document's run spends, as its calls' accumulator totals it.
        self.doc_usd = 0.0
        # (org, namespace, source id, kind, usd, calls, day) for each spend row written.
        self.spend: list[tuple[str, str, str, str, float, int, Any]] = []
        self.spend_fails: Exception | None = None
        self.spend_reads: list[tuple[Any, list[tuple[str, str]]]] = []
        # (document namespace, address) -> facet -> values.
        self.facets: dict[tuple[str, str], dict[str, list[str]]] = {}
        self.facet_reads: list[str] = []
        # (document namespace, address) -> (revision, state) of its derivation record, for
        # one that is not `current` at its document's revision.
        self.derived: dict[tuple[str, str], tuple[int, str]] = {}
        # The sources queued past the alert days the last pass published; None for none.
        self.queued_past: int | None = None
        # How far the clock the pass reads is past NOW: the pass's clock moves only by it,
        # so a run that crosses a UTC midnight reads the same days.
        self.shift = timedelta(0)
        # org -> the namespaces whose uploads are mined (`mine_uploads`).
        self.uploads: dict[str, list[str]] = {}
        # The orgs a pass's picks leave out (`org_registry.work_refused`); None while this
        # process may pick nothing.
        self.refused: list[str] | None = []

    def write(
        self,
        uri: str,
        *,
        src: KnowledgeSource | None = None,
        said: datetime | None = None,
        revision: str = "r1",
        item_type: str = "other_document",
        actor: str = SYNC_WORKER_ACTOR,
        apart: bool = False,
        **kw: Any,
    ) -> None:
        """A write of the document at `uri` by `src` (the first source by default), stored
        in its namespace's derived shadow when `apart` (a label that names a namespace)."""
        src = src or self.sources[0]
        self.clock = max(self.clock + 1, time.time_ns())
        stored = shadow_of(src.namespace) if apart else src.namespace
        before = self.docs.get((stored, uri))
        self.docs[(stored, uri)] = {
            "source_uri": uri,
            "version": self.clock,
            "revision": (before["revision"] + 1) if before else 1,
            "tags": [copy_tag(src)],
            "actor": actor,
            "author_kind": kw.pop("author_kind", ""),
            "ingested_at": NOW,
            "gone": kw.pop("gone", False),
            "live": kw.pop("searchable", True),
            "source_revision": revision,
            "source_item_type": item_type,
            "source_modified_at": (said or NOW - timedelta(days=1)).isoformat(),
            **kw,
        }

    def upload(
        self,
        uri: str,
        *,
        tags: tuple[str, ...] = (),
        text: str = "standup",
        apart: bool = False,
        **kw: Any,
    ) -> None:
        """A person's upload of a meeting transcript at `uri` with `text`: no `source:` tag
        and no source revision; a new write of it, its text the same or not, takes the next
        revision. Stored in the namespace's derived shadow when `apart`."""
        self.clock = max(self.clock + 1, time.time_ns())
        stored = APART if apart else NS
        before = self.docs.get((stored, uri))
        self.docs[(stored, uri)] = {
            "source_uri": uri,
            "version": self.clock,
            "revision": (before["revision"] + 1) if before else 1,
            "content_sha256": sha256_document_text(f"{uri}\n{text}"),
            "tags": list(tags),
            "actor": "human:ana@acme.com",
            "author_kind": kw.pop("author_kind", ""),
            "ingested_at": NOW,
            "gone": False,
            "live": True,
            "source_item_type": "meeting_transcript",
            "ingested_format": "transcript",
            **kw,
        }

    def remove(self, uri: str) -> None:
        self.clock = max(self.clock + 1, time.time_ns())
        self.docs[(NS, uri)] = {**self.docs[(NS, uri)], "gone": True, "version": self.clock}

    def controls_of(self, src: KnowledgeSource, mining_json: str) -> None:
        controls = dataclasses.replace(
            controls_domain.defaults(src.kind, src.source_id), mining_json=mining_json
        )
        self.controls[(src.namespace, src.name)] = controls_store.controls_row(
            src, controls, "", actor="human:ana@acme.com", version=1
        )

    def lag(self, *stores: str) -> None:
        """From now on, a read of `stores` ("state", "rows", "cursor") outside
        `sequential_reads()` answers them as they are now: a replica that sees none of the
        later writes."""
        live = {"state": self.state, "rows": self.table.rows, "cursor": self.cursor}
        self.behind = {name: dict(live[name]) for name in stores}

    def seen(self, name: str, live: dict[Any, Any]) -> dict[Any, Any]:
        """`live`, the store `name`, as the read in progress sees it (`lag`)."""
        if name in self.behind and not sequential_reads_active():
            return self.behind[name]
        return live

    def run(self, deadline_s: float = 600.0) -> dm.MiningPassResult:
        return asyncio.run(dm.run_pass(deadline_s=deadline_s))

    def uris_mined(self) -> list[str]:
        return [uri for uri, _, _ in self.mined]


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    return mining_world(monkeypatch)


def mining_world(monkeypatch: pytest.MonkeyPatch) -> _World:
    """A `_World` the mining pass reads and writes: every store, lease and model call it
    makes, patched onto the world."""
    from server.erasure.app import speaker_saga
    from server.knowledge.app import slack_sources
    from server.knowledge.app import sources as source_ops
    from server.llm import customer
    from server.memory.app import decision_extract, decision_gates
    from server.memory.domain.provenance import pipeline_actor_var
    from server.observability import budget, cost_accumulator, events, metrics
    from server.workers import cost_event

    w = _World()
    monkeypatch.setattr(settings, "llm_provider", "openai")
    monkeypatch.setattr(dm, "_HELD", dm.Held())

    async def fleet(migration: int) -> bool:
        assert migration == mining.DECISION_MINING_MIGRATION
        return w.fleet

    async def refused() -> list[str] | None:
        return w.refused

    async def removals_ready() -> bool:
        return w.removals_ready

    async def active() -> list[KnowledgeSource]:
        return list(w.sources)

    async def get_source(org: str, ns: str, name: str) -> KnowledgeSource | None:
        return next((s for s in w.sources if (s.org, s.namespace, s.name) == (org, ns, name)), None)

    async def controls_across(org: str, keys: Any, **_: Any) -> dict[Any, Any]:
        return {k: dict(w.controls[k]) for k in keys if k in w.controls}

    async def controls_of(org: str, ns: str, names: Any, **_: Any) -> dict[str, Any]:
        return {n: dict(w.controls[(ns, n)]) for n in names if (ns, n) in w.controls}

    @contextlib.asynccontextmanager
    async def lease(name: str, **_: Any) -> AsyncIterator[Any]:
        if name in w.busy:
            raise leases.LeaseBusy(name)
        yield SimpleNamespace(held=True)

    class _Cursor:
        def __init__(self, name: str) -> None:
            self.name = name

        async def read(self) -> dict[str, Any]:
            return json.loads(json.dumps(w.seen("cursor", w.cursor).get(self.name) or {}))

        async def write(self, value: dict[str, Any]) -> None:
            w.cursor[self.name] = json.loads(json.dumps(value))

        async def clear(self) -> None:
            w.cursor[self.name] = ""

    async def cursors() -> dict[str, str]:
        return {
            name.removeprefix("discovery/"): json.dumps(v) if v else ""
            for name, v in w.cursor.items()
        }

    class _State:
        async def get_state(self, org: str, ns: str, key: str) -> str:
            return w.seen("state", w.state).get((org, ns, key), "")

        async def get_states(self, org: str, ns: str, keys: Any) -> dict[str, str]:
            seen = w.seen("state", w.state)
            return {k: seen[(org, ns, k)] for k in keys if (org, ns, k) in seen}

        async def set_state(self, org: str, ns: str, key: str, value: str) -> None:
            w.state[(org, ns, key)] = value

        async def set_states(self, org: str, ns: str, values: dict[str, str]) -> None:
            w.state_writes += 1
            w.state.update({(org, ns, k): v for k, v in values.items()})

    async def rows_of(org: str, keys: Any, **_: Any) -> dict[Any, MiningRow]:
        rows = w.seen("rows", w.table.rows)
        return {k: r for k in keys if (r := rows.get((org, *k))) is not None}

    async def written_since(org: str, version: int, *, limit: int, namespaces: Any) -> Any:
        w.scans.append({"org": org, "version": version, "limit": limit, "namespaces": namespaces})
        found = sorted(
            (d["version"], ns, uri)
            for (ns, uri), d in w.docs.items()
            if d["version"] > version and ns in namespaces
        )
        return [(ns, uri, v) for v, ns, uri in found[:limit]]

    async def heads(org: str, ns: str, uris: Any, *, searchable: bool = False) -> list[Any]:
        out = []
        for uri in uris:
            d = w.docs.get((ns, uri))
            if d is not None:
                meta = {k: str(d.get(k, "")) for k in _META}
                live = bool(d["live"]) and not d["gone"] if searchable else False
                out.append({**d, **meta, "searchable": live})
        return out

    async def last_said(org: str, keys: Any) -> dict[Any, datetime]:
        return {k: w.said[k] for k in keys if k in w.said}

    async def page_addresses(org: str, ns: str, tag: str, after: str, page: int) -> list[str]:
        (w.apart_pages if is_shadow(ns) else w.pages).append((tag, after))
        return sorted(
            uri
            for (n, uri), d in w.docs.items()
            if n == ns and tag in d["tags"] and uri > after and not d["gone"]
        )[:page]

    async def upload_addresses(org: str, ns: str, after: str, page: int) -> list[str]:
        (w.apart_pages if is_shadow(ns) else w.pages).append(("uploads", after))
        return sorted(
            uri
            for (n, uri), d in w.docs.items()
            if n == ns and mining.is_upload(d["tags"], d["actor"]) and uri > after and not d["gone"]
        )[:page]

    async def upload_homes() -> dict[str, list[str]]:
        return {org: list(nss) for org, nss in w.uploads.items() if nss}

    async def uploads_mined(org: str, ns: str) -> bool:
        return ns in w.uploads.get(org, [])

    async def revisions_at(org: str, ns: str, tag: str, uris: Any, **_: Any) -> list[Any]:
        found = (w.docs.get((ns, u)) for u in sorted(set(uris)))
        return [
            {
                "source_uri": d["source_uri"],
                "revision": str(d["revision"]),
                "derived_at": str(d.get("derived_at") or ""),
            }
            for d in found
            if d is not None and tag in d["tags"] and d["live"] and not d["gone"]
        ]

    async def read_states(org: str, ns: str, names: Any, **_: Any) -> dict[str, Any]:
        return {n: dict(w.states[n]) for n in names if n in w.states}

    async def write_state(org: str, ns: str, name: str, **kw: Any) -> None:
        w.states[name] = {"state_value": kw["state_value"], "detail": json.dumps(kw["detail"])}

    async def read_cards(org: str, keys: Any, **_: Any) -> dict[Any, Any]:
        return {tuple(k): w.cards[tuple(k)] for k in keys if tuple(k) in w.cards}

    @contextlib.asynccontextmanager
    async def sources_lease(org: str, ns: str, **_: Any) -> AsyncIterator[None]:
        yield

    async def current(src: KnowledgeSource) -> KnowledgeSource:
        return src

    async def follow(org: str, ns: str, srcs: Any) -> dict[str, Any]:
        return {s.source_id: w.follow[s.source_id] for s in srcs if s.source_id in w.follow}

    async def switched_off() -> frozenset[str]:
        if isinstance(w.off, Exception):
            raise w.off
        return w.off

    async def extract(org: str, ns: str, uri: str, **kw: Any) -> ExtractReport:
        assert kw["notice_checked"] and kw["may_write"]() and not kw["dry_run"]
        w.mined.append((uri, pipeline_actor_var.get(), customer.attribution()))
        w.compared.append((uri, tuple(kw["compare_again"])))
        w.rolling_copies.append((uri, kw["rolling_copy"]))
        w.mined_for.append((uri, kw["mined_for"]))
        w.running += 1
        w.most = max(w.most, w.running)
        try:
            if w.gate is not None:
                await w.gate.wait()
            cost_accumulator.report_llm("m", 10, 5)
            if w.doc_usd:
                cost_accumulator.report_charge("m", w.doc_usd)
        finally:
            w.running -= 1
        answer = w.answer
        if isinstance(answer, Exception):
            raise answer
        report = answer(uri) if callable(answer) else answer
        return report or ExtractReport(uri, False)

    async def over(org: str, ns: str, **kw: Any) -> bool:
        return (org, ns) in w.over_cap

    class _Emitter:
        async def flush_now(self) -> None:
            return None

    def cost(**kw: Any) -> None:
        w.cost_rows.append(kw)

    async def marked_cost(**kw: Any) -> None:
        w.cost_rows.append({**kw, "marked": True})

    async def after_mined(*a: Any) -> None:
        return None

    async def spend_today(org: str, keys: Any, day: Any, **_: Any) -> dict[str, float]:
        w.spend_reads.append((day, sorted(keys)))
        out: dict[str, float] = {}
        for o, ns, sid, kind, usd, _calls, d in w.spend:
            if (o, d) == (org, day) and (ns, sid) in keys and kind in dm.mining_spend.BUDGETED:
                out[sid] = out.get(sid, 0.0) + usd
        return out

    async def spend_add(org: str, ns: str, sid: str, day: Any, spends: Any, **_: Any) -> None:
        if w.spend_fails is not None:
            raise w.spend_fails
        w.spend += [(org, ns, sid, kind, usd, calls, day) for kind, (usd, calls) in spends.items()]

    async def items_facets(org: str, items: Any, *, limit: int, field: str, **_: Any) -> Any:
        w.facet_reads.append(field)
        return {i: {field: w.facets[i][field]} for i in items if field in w.facets.get(i, {})}

    async def derivation_records(org: str, ns: str, uris: Any, **_: Any) -> dict[str, Any]:
        found = {}
        for uri in uris:
            if (doc := w.docs.get((ns, uri))) is not None:
                revision, state = w.derived.get((ns, uri), (doc["revision"], "current"))
                found[uri] = SimpleNamespace(revision=revision, state=state)
        return found

    def queued_past(n: int) -> None:
        w.queued_past = n

    store = dm.source_store
    for target, name, fn in [
        (dm.instances, "fleet_at_cached", fleet),
        (decision_gates, "removals_ready", removals_ready),
        (dm.org_registry, "work_refused", refused),
        (store, "all_active_sources", active),
        (store, "get_source", get_source),
        (store, "page_addresses", page_addresses),
        (store, "upload_addresses", upload_addresses),
        (dm.upload_mining, "homes", upload_homes),
        (dm.upload_mining, "mines", uploads_mined),
        (store, "revisions_at", revisions_at),
        (store, "read_states", read_states),
        (store, "write_state", write_state),
        (dm.source_windows.catalog_store, "read_cards", read_cards),
        (controls_store, "read_controls_across", controls_across),
        (controls_store, "read_controls", controls_of),
        (leases, "cluster_lease", lease),
        (dm, "_cursor", lambda org: _Cursor(f"discovery/{org}")),
        (dm, "_cursors", cursors),
        (dm, "code_index", lambda: _State()),
        (dm.documents, "written_since", written_since),
        (dm.documents, "mining_heads", heads),
        (dm.discussion_turns, "last_said", last_said),
        (mining_store, "rows_of", rows_of),
        (mining_store, "counts", w.table.counts),
        (mining_store, "write", w.table.write),
        (mining_store, "ripe_batch", w.table.ripe_batch),
        (mining_store, "forget", w.table.forget),
        (mining_store, "held_counts", w.table.held_counts),
        (mining_store, "queue_ripe", w.table.queue_ripe),
        (mining_store, "reopen", w.table.reopen),
        (dm.mining_spend, "for_day", spend_today),
        (dm.mining_spend, "add", spend_add),
        (dm.document_facets, "items_facets", items_facets),
        (dm.item_links, "derivation_records", derivation_records),
        (dm.metrics_gauges, "set_decision_mining_queued_past", queued_past),
        (dm, "utc_now", lambda: NOW + w.shift),
        (source_ops, "sources_lease", sources_lease),
        (source_ops, "current_native_source", current),
        (slack_sources, "follow_states", follow),
        (customer, "switched_off_orgs", switched_off),
        (decision_extract, "no_model_error", lambda: w.no_model),
        (decision_extract, "extract_document", extract),
        (budget, "namespace_over_cap", over),
        (events, "get_emitter", lambda: _Emitter()),
        (cost_event, "emit_worker_cost_event_for", cost),
        (cost_event, "write_marked_cost_event_for", marked_cost),
        (speaker_saga, "after_mined", after_mined),
        (metrics, "set_mining_held", lambda **kw: w.gauge.append((kw["notice"], kw["no_entry"]))),
    ]:
        monkeypatch.setattr(target, name, fn)
    return w


def _known(world: _World) -> None:
    """The world's sources already discovered and backfilled by an earlier pass."""
    world.run()
    world.mined.clear()
    world.scans.clear()
    world.pages.clear()
    world.spend_reads.clear()


# --- Gates ---


def test_nothing_runs_before_every_process_runs_the_migration(world: _World) -> None:
    world.fleet = False
    world.write("u1")
    result = world.run()
    assert (result.orgs, world.scans, world.pages, world.mined) == (0, [], [], [])


@pytest.mark.parametrize(
    "src",
    [
        _drive(mine_decisions=False),
        _drive(kind_options={}),  # rolling
        _drive(active=False),
        dataclasses.replace(_drive(), access=MIRRORED_ACCESS),
    ],
    ids=["off", "rolling", "inactive", "mirrored"],
)
def test_a_source_that_does_not_mine_is_neither_scanned_nor_mined(
    world: _World, src: KnowledgeSource
) -> None:
    world.sources = [src]
    world.write("u1", src=_drive())
    world.run()
    assert (world.scans, world.mined, world.table.rows) == ([], [], {})


def test_an_assigned_source_mines_only_with_its_controls_switch(world: _World) -> None:
    """Fails when an assigned source mines with no switch on, or when its run is not handed
    the source and the window its turn read (none: its terms bound nothing), so that the
    extractor reads them again for each copy."""
    src = _assigned()
    assert src.access == NAMESPACE_ACCESS
    world.sources = [src]
    world.write("w1", src=src)
    world.run()
    assert world.mined == []
    world.controls_of(src, '{"mine_decisions": true}')
    world.run()
    assert world.uris_mined() == ["w1"]
    assert world.mined_for == [("w1", (src, None))]


# --- Discovery and backfill ---


def test_a_new_source_mines_only_once_its_backlog_is_known_newest_said_first(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a source starts mining before its backfill read its last page, or mines
    its backlog in another order than newest said first."""
    monkeypatch.setattr(dm, "BACKFILL_PAGE", 2)
    monkeypatch.setattr(dm, "BACKFILL_PAGES", 1)
    monkeypatch.setattr(dm, "BATCH", 2)
    for i in range(5):
        world.write(f"u{i}", said=NOW - timedelta(days=10 - i))
    world.run()
    world.run()
    # Two pages of two read, and the recent writes the scan read: pending, none mined.
    assert world.mined == [] and len(world.table.rows) == 5
    assert world.pages == [("source:decks", ""), ("source:decks", "u1")]
    world.run()  # the last page: the backlog is known, and the newest go first
    assert world.uris_mined() == ["u4", "u3"]
    world.run()
    assert world.uris_mined() == ["u4", "u3", "u2", "u1"]


def test_the_scan_reads_at_most_its_pages_and_a_page_only_after_a_full_one(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(dm, "DISCOVERY_PAGE", 2)
    monkeypatch.setattr(dm, "DISCOVERY_PAGES", 3)
    world.sources.append(_drive("notes", NOTES))
    _known(world)
    for i in range(7):
        world.write(f"n{i}")
    world.run()
    # Three full pages, bound to the mining homes and their derived shadows; the cursor
    # resumes after the sixth.
    assert [s["limit"] for s in world.scans] == [2, 2, 2]
    assert {tuple(s["namespaces"]) for s in world.scans} == {(NS, APART)}
    assert world.scans[1]["version"] == world.docs[(NS, "n1")]["version"]
    assert world.cursor[f"discovery/{ORG}"]["version"] == world.docs[(NS, "n5")]["version"]
    world.scans.clear()
    world.run()  # one short page: the scan ends
    assert len(world.scans) == 1
    assert sorted(uri for (_o, _s, _n, uri) in world.table.rows) == [f"n{i}" for i in range(7)]


def test_a_document_no_mining_source_wrote_is_left_out(world: _World) -> None:
    _known(world)
    world.write("person", actor="human:ana@acme.com")
    world.write("other", src=_drive("other", "00000000-0000-4000-8000-0000000000ff"))
    world.run()
    assert world.table.rows == {} and world.mined == []


def test_a_removed_document_s_row_is_deleted_when_the_scan_reads_its_tombstone(
    world: _World,
) -> None:
    _known(world)
    world.write("u1")
    world.run()
    assert world.table.of("u1").state == "mined"
    world.remove("u1")
    result = world.run()
    assert result.forgotten == 1 and world.table.rows == {}


def test_a_rewrite_at_the_mined_revision_mines_nothing_again(world: _World) -> None:
    """A metadata-only rewrite writes a new version at the same revision: its row stays
    mined. A new revision is mined again."""
    _known(world)
    world.write("u1")
    world.run()
    world.write("u1")  # same revision, new version
    world.run()
    assert world.uris_mined() == ["u1"] and world.table.of("u1").state == "mined"
    world.write("u1", revision="r2")
    world.run()
    assert world.uris_mined() == ["u1", "u1"]
    assert world.table.of("u1").mined_revision == "r2"


def _asked(world: _World, uri: str, *keys: str) -> None:
    """Another link scope's mining asks the document's next mining to compare `keys`
    again, as `store.ask_compare` writes the row: a mined row turns pending."""
    row = world.table.of(uri)
    state = "pending" if row.state == "mined" else row.state
    keys = tuple(sorted({*row.compare_keys, *keys}))
    world.table.rows[(ORG, DECKS, NS, uri)] = dataclasses.replace(
        row, state=state, compare_keys=keys, version=row.version + 1
    )


def test_a_document_asked_to_compare_again_is_mined_again_at_its_revision(
    world: _World,
) -> None:
    """Fails when a row mined at its revision whose decisions another link scope asked to
    compare again is settled unmined, or its run is not told which decisions, or the keys
    stay once it is mined: the link that the other scope's later decision needs would
    never form, or the document would be mined again at every pass."""
    _known(world)
    world.write("u1")
    world.run()
    _asked(world, "u1", "decision:b", "decision:a")
    world.run()
    assert world.compared == [("u1", ()), ("u1", ("decision:a", "decision:b"))]
    row = world.table.of("u1")
    assert (row.state, row.mined_revision, row.compare_keys) == ("mined", "r1", ())
    world.run()
    assert world.uris_mined() == ["u1", "u1"]


@pytest.mark.parametrize("again", ["decision:b", "decision:a"], ids=["new key", "same key"])
def test_an_ask_made_while_its_document_is_mined_waits_for_the_next_mining(
    world: _World, again: str
) -> None:
    """Fails when the outcome of a run drops an ask that reached its row while it ran:
    the run compared only the keys it was chosen with, and the newer one would never be
    compared; nor would a key the run was comparing, asked again by a decision written
    after the run compared it."""
    _known(world)
    world.write("u1")
    world.run()
    _asked(world, "u1", "decision:a")
    world.answer = lambda uri: _asked(world, uri, again)
    world.run()
    keys = tuple(sorted({"decision:a", again}))
    row = world.table.of("u1")
    assert (row.state, row.compare_keys) == ("pending", keys)
    world.answer = None
    world.run()
    assert world.compared[-1] == ("u1", keys)
    assert world.table.of("u1").compare_keys == ()


def test_a_decision_its_mining_did_not_compare_stays_asked_for_the_next_mining(
    world: _World,
) -> None:
    """Fails when a run that did not compare a decision it was asked to (the model did not
    state it again) clears its key, so the restatement the other scope wrote is never
    linked to it; or when that key alone mines the document again at the same revision,
    which would repeat the run at every pass."""
    _known(world)
    world.write("u1")
    world.run()
    _asked(world, "u1", "decision:a", "decision:b")
    world.answer = lambda uri: ExtractReport(uri, False, asked_left=["decision:b"])
    world.run()
    row = world.table.of("u1")
    assert (row.state, row.compare_keys) == ("mined", ("decision:b",))
    world.answer = None
    world.run()
    assert world.uris_mined() == ["u1", "u1"]
    world.write("u1", revision="r2")
    world.run()
    assert world.compared[-1] == ("u1", ("decision:b",))
    assert world.table.of("u1").compare_keys == ()


def test_an_ask_survives_a_failed_try_and_a_new_revision(world: _World) -> None:
    """Fails when a failed try or the scan's pending row at a newer revision drops the
    decisions a row was asked to compare again: no later mining would compare them."""
    _known(world)
    world.write("u1")
    world.run()
    _asked(world, "u1", "decision:a")
    world.answer = RuntimeError("model gone")
    world.run()
    row = world.table.of("u1")
    assert (row.state, row.tries, row.compare_keys) == ("pending", 1, ("decision:a",))
    world.answer = None
    world.write("u1", revision="r2")
    world.run()
    assert world.compared[-1] == ("u1", ("decision:a",))
    assert world.table.of("u1").mined_revision == "r2"


def test_an_ask_rewrites_its_rows_as_every_replica_wrote_them(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an ask's rewrite reads its rows outside `sequential_reads()`: a replica
    that missed a row's settle writes the earlier row back over it at a newer version, so
    the outcome is lost, and a document given up or removed is mined again."""
    sent: list[tuple[str, list[Any], bool]] = []

    async def ask(org: str, ns: str, asks: Any, version: int, **_: Any) -> None:
        sent.append((ns, list(asks), sequential_reads_active()))

    monkeypatch.setattr(mining_store, "ask_compare", ask)
    asyncio.run(dm.ask_compare(ORG, NS, [(NS, "u1", "decision:a")]))
    assert sent == [(NS, [(NS, "u1", "decision:a")], True)]


def test_a_native_source_s_mined_map_is_taken_once_and_its_keys_cleared(
    world: _World,
) -> None:
    """Fails when a document the sync's own leg mined is mined again, or the map and the
    failed tries beside it stay in the sync state."""
    world.write("u1")
    world.write("u2", revision="r2")
    world.write("u3", revision="")
    mined = {"u1": "r1", "u2": "r1", "u3": ""}
    detail = {"status": "ok", "mined": mined, "extract_waits": {"u2": 1}}
    world.states["decks"] = {"state_value": "v", "detail": json.dumps(detail)}
    world.run()
    # u1 and u3 at their mined revisions, u3's none; u2 changed since its sync mined it.
    assert world.uris_mined() == ["u2"]
    assert world.table.of("u1").state == world.table.of("u3").state == "mined"
    after = json.loads(world.states["decks"]["detail"])
    assert after == {"status": "ok"} and world.states["decks"]["state_value"] == "v"


def test_a_native_source_s_imported_rows_are_read_where_they_were_written(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the pass that records a native source's mined revisions reads those rows
    back from a replica that has not seen them yet: its documents are made pending over
    them and mined again."""
    world.write("u1")
    world.states["decks"] = {"state_value": "v", "detail": json.dumps({"mined": {"u1": "r1"}})}
    world.lag("rows")
    world.run()
    assert world.mined == [] and world.table.of("u1").state == "mined"


def test_a_later_pass_carrying_a_native_source_s_backfill_on_mines_no_imported_document(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a pass that carries on the backfill of a native source whose mined
    revisions an earlier pass, maybe another process's, recorded reads those rows from a
    replica behind on that write: each document its sync mined is mined a second time."""
    world.write("u1")
    world.write("u2")
    detail = {"mined": {"u1": "r1", "u2": "r1"}}
    world.states["decks"] = {"state_value": "v", "detail": json.dumps(detail)}
    world.lag("rows")
    # The pass that records them runs out of its discovery share before the first page.
    checks = iter([True])
    with monkeypatch.context() as m:
        m.setattr(dm.PassClock, "time_to_scan", lambda self: next(checks, False))
        world.run()
    assert world.cursor[f"discovery/{ORG}"]["backfill"] == [DECKS]
    world.run()
    assert world.mined == [] and world.cursor[f"discovery/{ORG}"]["backfill"] == []
    assert {world.table.of(u).state for u in ("u1", "u2")} == {"mined"}


def test_a_source_in_backfill_or_new_to_the_last_scan_waits_while_another_scans(
    world: _World,
) -> None:
    """Fails when `backfilling`, which the source card's `discovering` reads, names a
    source the last scan found whole or leaves out one in backfill or one that starts, or
    when a pass that finds the org's scan busy mines another source than the rest."""
    slides = "00000000-0000-4000-8000-0000000000d3"
    world.sources = [_drive(), _drive("notes", NOTES), _drive("slides", slides)]
    # Decks still pages its backfill, notes was found whole, slides starts.
    world.cursor[f"discovery/{ORG}"] = {
        "version": 1,
        "mining": [DECKS, NOTES],
        "backfill": [DECKS],
    }
    assert asyncio.run(dm.backfilling(ORG, [DECKS, NOTES, slides])) == {DECKS, slides}
    world.busy.add(dm._discovery_lease(ORG))
    sources = asyncio.run(dm.mining_sources(ORG, world.sources))
    clock = dm.PassClock.starting(600.0)
    ready = asyncio.run(dm.discover(ORG, sources, clock, dm.MiningPassResult()))
    assert [m.sid for m in ready] == [NOTES] and world.scans == []


def test_a_source_withheld_for_an_acknowledgement_mines_nothing(world: _World) -> None:
    """Fails when a source withheld past the deadline of an acknowledgement it lacks is
    named to mine, or one that mined when the pass found it and is withheld when its
    turn comes is still mined."""
    past = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
    held = dataclasses.replace(
        _drive(), items=[{"type": "folder", "id": FOLDER}], credential_mode="shared"
    )
    assert dm.collection_wide_ack.state(held) == "ack_due"
    world.sources = [held, _drive("notes", NOTES)]
    found = asyncio.run(dm.mining_sources(ORG, world.sources))
    assert [m.sid for m in found] == [DECKS, NOTES]
    assert asyncio.run(dm._still_mines(found[0]))
    world.sources = [dataclasses.replace(held, ack_due_at=past), _drive("notes", NOTES)]
    assert dm.collection_wide_ack.withheld(world.sources[0])
    assert not asyncio.run(dm._still_mines(found[0]))
    assert [m.sid for m in asyncio.run(dm.mining_sources(ORG, world.sources))] == [NOTES]


# --- Mining ---


def test_a_document_is_mined_as_the_source_s_work(world: _World) -> None:
    _known(world)
    world.write("u1")
    result = world.run()
    [(uri, actor, attribution)] = world.mined
    assert (uri, actor) == ("u1", SYNC_WORKER_ACTOR)
    assert (attribution.org, attribution.namespace) == (ORG, NS)
    # A source shown to every reader books an unmarked row.
    assert [(r["namespace"], r["operation"], r.get("marked")) for r in world.cost_rows] == [
        (NS, "worker.decision_mining", None)
    ]
    row = world.table.of("u1")
    assert (row.state, row.mined_revision, row.tries) == ("mined", "r1", 0)
    assert row.mined_at is not None and row.spent_usd >= 0
    assert (result.mined, result.failed) == (1, 0)


def test_a_document_with_no_revision_is_mined_once(world: _World) -> None:
    """Fails when a document whose copy records no revision is taken for one mined at it
    (a new row's mined revision is '' too) and settled with no run, or is mined again at
    each rewrite of it."""
    _known(world)
    world.write("u1", revision="")
    world.run()
    row = world.table.of("u1")
    assert world.uris_mined() == ["u1"] and (row.state, row.mined_revision) == ("mined", "")
    world.write("u1", revision="")
    world.run()
    assert world.uris_mined() == ["u1"]


def test_a_document_not_searchable_yet_waits_with_no_try_and_backs_off(world: _World) -> None:
    """Fails when a document whose chunks are not live is given up, counts a try, or is
    chosen again before its wait doubles."""
    _known(world)
    world.write("u1", searchable=False)
    waits = []
    for _ in range(3):
        world.run()
        row = world.table.of("u1")
        assert (row.state, row.reason, row.tries) == ("waiting", "not_searchable", 0)
        waits.append(round((row.ripe_at - dm.utc_now()).total_seconds() / 60))
        # Chosen again once the wait is over.
        world.table.rows[(ORG, DECKS, NS, "u1")] = dataclasses.replace(row, ripe_at=NOW)
    assert waits == [1, 2, 4] and world.mined == []
    world.docs[(NS, "u1")]["live"] = True
    world.run()
    assert world.uris_mined() == ["u1"]


def test_a_machine_authored_document_is_never_mined(world: _World) -> None:
    _known(world)
    world.write("bot", author_kind="bot")
    world.write("summary", ingested_format="meeting_summary")
    result = world.run()
    assert world.mined == [] and result.skipped == 2
    assert {world.table.of(u).reason for u in ("bot", "summary")} == {"machine_authored"}


def test_a_thread_waits_the_quiet_period(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a thread still going is mined, or one is not mined once the quiet period
    passed since its last message."""
    monkeypatch.setattr(settings, "knowledge_mining_quiet_period_seconds", 6 * 3600)
    _known(world)
    world.write("thread", item_type="issue_thread", said=NOW - timedelta(hours=2))
    world.write("doc", said=NOW - timedelta(hours=2))
    world.run()
    assert world.uris_mined() == ["doc"]
    assert world.table.of("thread").ripe_at == NOW + timedelta(hours=4)
    # Its last turn, not its revision time, says when it was last said.
    rev = world.docs[(NS, "thread")]["revision"]
    world.write("thread", item_type="issue_thread", revision="r2")
    world.said[(NS, "thread", rev + 1)] = NOW - timedelta(hours=7)
    world.run()
    assert world.uris_mined() == ["doc", "thread"]


@pytest.mark.parametrize("why", ["switched_off", "switch_unread", "no_model", "over_cap"])
def test_a_deferred_org_s_rows_wait_with_why_and_no_try(world: _World, why: str) -> None:
    from server.llm import customer

    _known(world)
    world.write("u1")
    if why == "switched_off":
        world.off = frozenset({ORG})
    elif why == "switch_unread":
        world.off = customer.SwitchUnread("old")
    elif why == "no_model":
        world.no_model = "no key"
    else:
        world.over_cap = {(ORG, NS)}
    world.run()
    row = world.table.of("u1")
    assert world.mined == [] and (row.state, row.reason, row.tries) == ("waiting", why, 0)
    # A pass that finds it waiting for the same reason writes nothing.
    version = row.version
    world.run()
    assert world.table.of("u1").version == version


def test_the_cap_is_read_for_the_workers_own_share_and_closed_when_unread(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the worker reads the whole cap, which leaves requests none of it, when
    it reads the namespace's spend and not its own, or when a cap that cannot be read
    counts as not reached."""
    from server.observability import budget

    asked: list[tuple[str, str, dict[str, Any]]] = []

    async def over(org: str, ns: str, **kw: Any) -> bool:
        asked.append((org, ns, kw))
        return False

    monkeypatch.setattr(budget, "namespace_over_cap", over)
    monkeypatch.setattr(settings, "knowledge_source_sync_cap_share", 0.4)
    _known(world)
    world.write("u1")
    world.run()
    assert world.uris_mined() == ["u1"]
    own = {"operation": "worker.decision_mining", "share": 0.4, "fail_open": False}
    assert asked == [(ORG, NS, own)]


def test_a_failed_try_counts_and_is_given_up_after_its_passes(world: _World) -> None:
    _known(world)
    world.write("u1")
    world.answer = lambda uri: ExtractReport(uri, False, error="model down")
    for n in range(1, failures.GIVE_UP_PASSES + 1):
        result = world.run()
        row = world.table.of("u1")
        assert (row.tries, row.reason, result.failed) == (n, "not_run", 1)
    assert row.state == "failed" and result.given_up == 1
    world.run()
    assert len(world.mined) == failures.GIVE_UP_PASSES
    # Written again, it is tried anew.
    world.answer = None
    world.write("u1", revision="r2")
    world.run()
    assert world.table.of("u1").state == "mined"


@pytest.mark.parametrize(("docs", "noted"), [(1, False), (3, True)])
def test_a_model_outage_is_the_worker_s_failure_from_two_tries(
    world: _World, docs: int, noted: bool
) -> None:
    """One document tried tells nothing of the model; most of the org's tries failing is
    the worker's failure."""
    _known(world)
    for i in range(docs):
        world.write(f"u{i}")
    world.answer = lambda uri: ExtractReport(uri, False, error="model down")
    ctx = pass_context.begin(dm.WORKER)
    try:
        world.run()
    finally:
        pass_context.clear()
    assert bool(ctx.failures) is noted


def test_a_hold_on_the_namespace_leaves_its_rows_waiting_with_no_try(world: _World) -> None:
    _known(world)
    world.write("u1", said=NOW - timedelta(hours=1))
    world.write("u2", said=NOW - timedelta(hours=2))
    world.answer = lambda uri: ExtractReport(
        uri, False, held=ModelCallRefused("busy", hold_s=600.0)
    )
    world.run()
    assert world.uris_mined() == ["u1"]
    assert {(r.state, r.reason, r.tries) for r in world.table.rows.values()} == {
        ("waiting", "held", 0)
    }
    world.run()  # held until the hold ends: nothing tried
    assert world.uris_mined() == ["u1"]


def test_a_wait_of_the_namespace_s_label_holds_the_source_s_rows_with_no_try(
    world: _World,
) -> None:
    """Fails when a document whose decisions' label can be neither stored nor read yet
    counts a failed try, past whose passes it would be given up until written again; or
    when the source goes on past a wait of the label its namespace gives every document
    (the document carries none of its own) to its other rows, which would each wait too."""
    _known(world)
    world.write("u1", said=NOW - timedelta(hours=1))
    world.write("u2", said=NOW - timedelta(hours=2))
    world.answer = lambda uri: ExtractReport(
        uri, False, error="could not label its decisions", label_wait="rollout_incomplete"
    )
    passes = failures.GIVE_UP_PASSES + 1
    for _ in range(passes):
        result = world.run()
        assert (result.failed, result.given_up, result.mined) == (0, 0, 0)
    assert world.uris_mined() == ["u1"] * passes
    assert {(r.state, r.reason, r.tries) for r in world.table.rows.values()} == {
        ("waiting", "label:rollout_incomplete", 0)
    }
    # Once the label can be stored, both are mined.
    world.answer = None
    world.run()
    assert {world.table.of(u).state for u in ("u1", "u2")} == {"mined"}


def test_a_wait_of_a_document_s_own_label_leaves_the_source_to_mine_the_rest(
    world: _World,
) -> None:
    """Fails when a document whose own label waits stops its source: the source's
    documents that carry no such label would wait behind it until every build runs the
    version."""
    _known(world)
    world.write("u1", said=NOW - timedelta(hours=1))
    world.write("u2", said=NOW - timedelta(hours=2))
    world.answer = lambda uri: (
        ExtractReport(
            uri,
            False,
            error="could not label its decisions yet",
            label_wait="document_revised",
            label_wait_own=True,
        )
        if uri == "u1"
        else None
    )
    result = world.run()
    assert world.uris_mined() == ["u1", "u2"] and (result.failed, result.mined) == (0, 1)
    row = world.table.of("u1")
    assert (row.state, row.reason, row.tries, row.waits) == (
        "waiting",
        "label:document_revised",
        0,
        1,
    )
    assert world.table.of("u2").state == "mined"


def _candidate_waits(world: _World, **kw: Any) -> None:
    """u1 and u2 written; each run of u1 reads its windows, writes its other candidates and
    leaves one whose found decisions' label cannot be derived yet, with `kw` besides."""
    _known(world)
    world.write("u1", said=NOW - timedelta(hours=1))
    world.write("u2", said=NOW - timedelta(hours=2))

    def answer(uri: str) -> ExtractReport | None:
        if uri != "u1":
            return None
        wait = {"label_wait": "derivation_pending", "label_wait_own": True}
        return ExtractReport(uri, False, windows=1, **wait, **kw)

    world.answer = answer


def test_a_candidates_label_wait_counts_a_try_only_past_its_passes(world: _World) -> None:
    """Fails when a run that wrote its other candidates and left one whose found decisions'
    label cannot be derived yet counts a try at once: three such passes would give the
    document up until it is written again. Fails too when such waits never count one: a
    wait that does not clear would pay for the document's model calls every wait."""
    _candidate_waits(world)
    for _ in range(failures.GIVE_UP_PASSES):
        assert world.run().failed == 0
        row = world.table.of("u1")
        assert (row.state, row.reason, row.tries) == ("waiting", "label:derivation_pending", 0)
        # Chosen again once the wait is over.
        world.table.rows[(ORG, DECKS, NS, "u1")] = dataclasses.replace(row, ripe_at=NOW)
    assert world.run().failed == 1
    row = world.table.of("u1")
    assert (row.state, row.reason, row.tries) == ("pending", "label:derivation_pending", 1)
    assert world.uris_mined().count("u1") == failures.GIVE_UP_PASSES + 1


def test_a_candidate_onto_a_decision_being_stated_again_waits_with_no_try_until_placed(
    world: _World,
) -> None:
    """Fails when a run that left a candidate because the decision it would be placed onto
    is being stated again after a privacy removal counts a try: the re-derivation may last
    until its removal's deadline, past `failures.GIVE_UP_PASSES` minings, and the document
    would be given up with every decision it holds at its revision."""
    _known(world)
    world.write("u1")
    world.answer = lambda uri: ExtractReport(uri, False, windows=1, rederive_wait=True)
    for _ in range(failures.GIVE_UP_PASSES + 2):
        result = world.run()
        row = world.table.of("u1")
        assert (result.failed, result.given_up) == (0, 0)
        assert (row.state, row.reason, row.tries) == ("waiting", "rederiving", 0)
        # Chosen again once the wait is over.
        world.table.rows[(ORG, DECKS, NS, "u1")] = dataclasses.replace(row, ripe_at=NOW)
    # The re-derivation ended: a run places the candidate, and the document is mined.
    world.answer = None
    world.run()
    assert world.table.of("u1").state == "mined"
    assert world.uris_mined().count("u1") == failures.GIVE_UP_PASSES + 3


@pytest.mark.parametrize("before", ["not_searchable", "pending_notice", "label:rollout_incomplete"])
def test_a_candidates_label_wait_counts_no_wait_for_another_reason_before_it(
    world: _World, before: str
) -> None:
    """Fails when a candidate's label wait counts the row's earlier waits at its revision
    for its chunks, a notice or the fleet mark, which made no model call: its first wait
    after them would count a try, and three such would give the document up until it is
    written again."""
    _candidate_waits(world)
    world.docs[(NS, "u1")]["live"] = False
    world.run()  # u1 waits for its chunks at its revision
    world.docs[(NS, "u1")]["live"] = True
    row = world.table.of("u1")
    world.table.rows[(ORG, DECKS, NS, "u1")] = dataclasses.replace(
        row, reason=before, waits=failures.GIVE_UP_PASSES + 2, ripe_at=NOW
    )
    assert world.run().failed == 0
    row = world.table.of("u1")
    assert (row.state, row.reason, row.tries, row.waits) == (
        "waiting",
        "label:derivation_pending",
        0,
        1,
    )


@pytest.mark.parametrize("stop", ["write_stopped", "held"])
def test_a_candidates_label_wait_hides_no_stop_of_the_same_run(world: _World, stop: str) -> None:
    """Fails when a candidate's label wait settles a run whose writes stopped (the lease was
    lost: the next document's model calls would run with its writes refused) or whose
    model calls the org's hold refused (the hold would not be kept)."""
    if stop == "write_stopped":
        _candidate_waits(world, write_stopped=True)
    else:
        _candidate_waits(world, held=ModelCallRefused("busy", hold_s=600.0))
    world.run()
    assert world.uris_mined() == ["u1"]
    reasons = {r.reason for r in world.table.rows.values()}
    assert reasons == ({""} if stop == "write_stopped" else {"held"})


def test_a_row_waiting_for_the_fleet_is_mined_again_only_once_every_build_keeps_removals(
    world: _World,
) -> None:
    """Fails when a document whose label waited for every live build to keep removals is
    mined again before that: each pass would pay for its model calls and wait again."""
    _known(world)
    world.write("u1")
    world.removals_ready = False

    def answer(uri: str) -> ExtractReport:
        wait = {"label_wait": "rollout_incomplete", "label_wait_own": True}
        return ExtractReport(uri, False, windows=1, **wait)

    world.answer = answer
    world.run()
    row = world.table.of("u1")
    world.table.rows[(ORG, DECKS, NS, "u1")] = dataclasses.replace(row, ripe_at=NOW)
    world.run()
    row = world.table.of("u1")
    assert world.uris_mined() == ["u1"]
    assert (row.state, row.reason, row.tries, row.waits) == (
        "waiting",
        "label:rollout_incomplete",
        0,
        2,
    )
    world.removals_ready = True
    world.answer = None
    world.table.rows[(ORG, DECKS, NS, "u1")] = dataclasses.replace(row, ripe_at=NOW)
    world.run()
    assert world.uris_mined() == ["u1", "u1"] and world.table.of("u1").state == "mined"


def test_at_most_its_concurrency_of_an_org_s_sources_mine_at_once(world: _World) -> None:
    world.sources = [
        _drive(f"s{i}", f"00000000-0000-4000-8000-00000000010{i}")
        for i in range(dm.MINING_CONCURRENCY + 2)
    ]
    _known(world)
    for src in world.sources:
        world.write(f"{src.name}-doc", src=src)

    async def run() -> None:
        world.gate = asyncio.Event()
        task = asyncio.create_task(dm.run_pass(deadline_s=600.0))
        for _ in range(2_000):  # every source that may start has started
            await asyncio.sleep(0)
        world.gate.set()
        await task

    asyncio.run(run())
    assert world.most == dm.MINING_CONCURRENCY and len(world.mined) == len(world.sources)


def test_no_document_is_started_with_too_little_of_the_pass_left(world: _World) -> None:
    _known(world)
    world.write("u1")
    world.run(deadline_s=80.0)  # 50 s of read time: less than a document is started with
    assert world.mined == [] and world.table.of("u1").state == "pending"
    world.run(deadline_s=100.0)
    assert world.uris_mined() == ["u1"]


def test_a_document_out_of_a_whole_pass_s_read_time_is_given_up_at_once(world: _World) -> None:
    _known(world)
    world.write("u1")
    world.answer = lambda uri: ExtractReport(uri, False, out_of_time=True)
    result = world.run()
    row = world.table.of("u1")
    assert (row.state, row.reason, result.given_up) == ("failed", "too_large_for_pass", 1)


@pytest.mark.parametrize("waits", [False, True])
@pytest.mark.parametrize("behind", ["row", "source"])
def test_a_document_out_of_time_from_a_late_start_goes_first_and_is_not_given_up(
    world: _World, monkeypatch: pytest.MonkeyPatch, behind: str, waits: bool
) -> None:
    """Fails when a document that ran out of read time because it started late, behind a
    newer document of its source or behind another source, keeps that place, or goes
    back to it once a pass over the cost cap made it wait: it starts late again and is
    given up after its tries, though no run had the read time it needs."""
    real = time.monotonic
    elapsed = [0.0]
    monkeypatch.setattr(
        dm, "time", SimpleNamespace(monotonic=lambda: real() + elapsed[0], time_ns=time.time_ns)
    )
    big_src = world.sources[0]
    if behind == "source":
        monkeypatch.setattr(dm, "MINING_CONCURRENCY", 1)
        big_src = _drive("notes", NOTES)
        world.sources.append(big_src)
    _known(world)
    world.write("big", src=big_src, said=NOW - timedelta(days=30))
    late = [False]

    def answer(uri: str) -> ExtractReport | None:
        if uri == "big":
            ran_out = ExtractReport(uri, False, error="out of read time", out_of_time=True)
            return ran_out if late[0] else None
        elapsed[0] += 200.0  # a newer document takes most of the pass's read time
        late[0] = True
        return None

    world.answer = answer
    for n in range(failures.GIVE_UP_PASSES):
        late[0] = False
        world.write(f"new{n}", said=NOW - timedelta(hours=n))
        world.run()
        if waits:
            world.over_cap = {(ORG, NS)}
            world.run()
            world.over_cap = set()
    assert world.uris_mined() == ["new0", "big", "big", "new1", "new2"]
    big = world.table.of("big", big_src.source_id)
    assert (big.state, big.mined_revision) == ("mined", "r1")


def test_a_switch_turned_off_mid_pass_mines_no_later_document(world: _World) -> None:
    _known(world)
    world.write("u1", said=NOW - timedelta(hours=1))
    world.write("u2", said=NOW - timedelta(hours=2))

    def flip(uri: str) -> None:
        world.sources = [dataclasses.replace(world.sources[0], mine_decisions=False)]

    world.answer = flip
    world.run()
    assert world.uris_mined() == ["u1"] and world.table.of("u2").state == "pending"


def test_a_source_another_process_mines_is_left_to_it(world: _World) -> None:
    _known(world)
    world.write("u1")
    world.busy.add(dm.lease_name(ORG, DECKS))
    world.run()
    assert world.mined == [] and world.table.of("u1").state == "pending"


def test_a_batch_chosen_before_the_lease_is_mined_once_whichever_process_holds_it(
    world: _World,
) -> None:
    """Fails when the rows chosen before a source's lease are mined as they were read: a
    process whose choice trailed another's run, or read a replica behind on it, takes the
    lease once the other lets it go and mines the same documents again, a second paid
    model call each."""
    _known(world)
    world.write("u1")
    world.busy.add(dm.lease_name(ORG, DECKS))
    world.run()  # discovered, and left pending by the busy lease
    world.busy.clear()
    m = dm.Mining(world.sources[0], 0)

    async def two_processes() -> None:
        rows = await world.table.ripe_batch(ORG, [DECKS], datetime.now(UTC), dm.BATCH)
        heads = await dm._heads(ORG, rows)
        for _ in range(2):  # one after the other, on the same batch
            clock = dm.PassClock.starting(600.0)
            await dm._mine_source(m, None, {}, rows, heads, clock, dm.MiningPassResult())

    asyncio.run(two_processes())
    assert world.uris_mined() == ["u1"] and world.table.of("u1").state == "mined"


def test_a_revision_written_while_its_document_is_mined_stays_pending(world: _World) -> None:
    """Fails when the outcome of a run overwrites the row the scan made pending at a newer
    revision: the newer text would never be mined."""
    _known(world)
    world.write("u1")

    def rewritten(uri: str) -> None:
        # The scan, meanwhile, made the row pending at the document's next revision.
        row = world.table.of("u1")
        newer = dataclasses.replace(row, revision="r2", version=row.version + 1)
        world.table.rows[(ORG, DECKS, NS, "u1")] = newer

    world.answer = rewritten
    world.run()
    row = world.table.of("u1")
    assert (row.state, row.revision, row.mined_revision) == ("pending", "r2", "r1")


def test_a_row_whose_document_went_while_it_was_mined_is_not_brought_back(
    world: _World,
) -> None:
    _known(world)
    world.write("u1")

    def removed(uri: str) -> None:
        del world.table.rows[(ORG, DECKS, NS, "u1")]

    world.answer = removed
    world.run()
    assert world.table.rows == {}


def test_a_document_mined_while_another_write_touched_its_row_is_not_mined_again(
    world: _World,
) -> None:
    """Fails when the outcome of a run is dropped because another write reached its row
    at the revision it mined (another process recorded a wait, or the scan wrote the row
    again): the row would stay open and the document be mined again."""
    _known(world)
    world.write("u1")

    def touched(uri: str) -> None:
        row = world.table.of("u1")
        waiting = dataclasses.replace(row, state="waiting", reason="held", version=row.version + 1)
        world.table.rows[(ORG, DECKS, NS, "u1")] = waiting

    world.answer = touched
    world.run()
    row = world.table.of("u1")
    assert (row.state, row.reason, row.mined_revision) == ("mined", "", "r1")
    world.answer = None
    world.run()
    assert world.uris_mined() == ["u1"]


def test_a_mined_outcome_is_recorded_whatever_replica_its_row_s_read_reaches(
    world: _World,
) -> None:
    """Fails when a run's outcome is settled on a read of its row from a replica behind on
    the pass's write of it: the row reads as gone, the outcome is dropped, and the
    document is mined and paid for again."""
    _known(world)
    world.write("u1")
    world.lag("rows")
    world.run()
    world.run()
    assert world.uris_mined() == ["u1"] and world.table.of("u1").state == "mined"


def test_a_backfill_keeps_where_it_stands_in_the_source_s_namespace_never_in_the_org_cursor(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an address a backfill paged is kept in the org's cursor, which the
    namespace's erasure does not reach, or a backfill does not resume where it stood."""
    monkeypatch.setattr(dm, "BACKFILL_PAGE", 2)
    monkeypatch.setattr(dm, "BACKFILL_PAGES", 1)
    for i in range(5):
        world.write(f"u{i}")
    key = (ORG, NS, f"decision_mining/backfill/{DECKS}")
    world.run()
    world.run()
    cursor = world.cursor[f"discovery/{ORG}"]
    assert cursor.keys() == {"version", "mining", "backfill"}
    assert cursor["mining"] == cursor["backfill"] == [DECKS]
    assert world.state[key] == "u3"
    assert world.pages == [("source:decks", ""), ("source:decks", "u1")]
    world.run()
    assert world.pages[-1] == ("source:decks", "u3")
    assert world.state[key] == "u3" and world.cursor[f"discovery/{ORG}"]["backfill"] == []


def test_a_pass_cut_mid_backfill_resumes_it_where_it_stands(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a backfill the pass's deadline cut short starts again at its first
    address: the source is taken as starting again, or its position is kept only once its
    pages end, so a backfill longer than a pass never ends and the source never mines."""
    monkeypatch.setattr(dm, "BACKFILL_PAGE", 2)
    monkeypatch.setattr(dm, "BACKFILL_PAGES", 3)
    for i in range(7):
        world.write(f"u{i}", said=NOW - timedelta(days=7 - i))
    page_addresses = dm.source_store.page_addresses

    async def cut() -> None:
        reached = asyncio.Event()

        async def outlasting(org: str, ns: str, tag: str, after: str, page: int) -> list[str]:
            found = await page_addresses(org, ns, tag, after, page)
            if after == "u3":  # the third page outlasts the pass
                reached.set()
                await asyncio.Event().wait()
            return found

        monkeypatch.setattr(dm.source_store, "page_addresses", outlasting)
        task = asyncio.create_task(dm.run_pass(deadline_s=600.0))
        await reached.wait()
        task.cancel()  # the supervisor's deadline
        with contextlib.suppress(asyncio.CancelledError):
            await task

    asyncio.run(cut())
    assert world.cursor[f"discovery/{ORG}"]["backfill"] == [DECKS] and world.mined == []
    monkeypatch.setattr(dm.source_store, "page_addresses", page_addresses)
    world.pages.clear()
    world.run()
    assert world.pages == [("source:decks", "u3"), ("source:decks", "u5")]
    assert world.uris_mined() == [f"u{i}" for i in range(6, -1, -1)]


def test_a_backfill_stops_paging_once_the_pass_s_discovery_share_is_spent(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an org's backfills page on past the pass's discovery share, which would
    leave its mining no time, or a source left unpaged leaves the backfill."""
    monkeypatch.setattr(dm, "BACKFILL_PAGE", 2)
    world.sources.append(_drive("notes", NOTES))
    for i in range(3):
        world.write(f"d{i}")
        world.write(f"n{i}", src=world.sources[1])
    # The pass's check before the org's scan and the first source's before its first page.
    checks = iter([True, True])
    with monkeypatch.context() as m:
        m.setattr(dm.PassClock, "time_to_scan", lambda self: next(checks, False))
        world.run()
    assert world.pages == [("source:decks", "")] and world.mined == []
    assert world.cursor[f"discovery/{ORG}"]["backfill"] == [DECKS, NOTES]
    world.run()
    assert world.pages[1:] == [
        ("source:decks", "d1"),
        ("source:notes", ""),
        ("source:notes", "n1"),
    ]
    assert sorted(world.uris_mined()) == ["d0", "d1", "d2", "n0", "n1", "n2"]


def test_the_org_s_last_source_mining_again_is_backfilled_again(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the org's last mining source, switched off for a pass and on again, is
    mined before its backlog is known again: no scan ran while none of the org's sources
    mined."""
    monkeypatch.setattr(dm, "BACKFILL_PAGE", 2)
    monkeypatch.setattr(dm, "BACKFILL_PAGES", 1)
    _known(world)
    world.sources = [_drive(mine_decisions=False)]
    world.run()
    assert world.cursor[f"discovery/{ORG}"] == ""
    for i in range(3):
        world.write(f"u{i}", said=NOW - timedelta(days=3 - i))
    world.sources = [_drive()]
    world.run()
    assert world.pages == [("source:decks", "")] and world.mined == []
    world.run()
    assert world.uris_mined() == ["u2", "u1", "u0"]


def test_a_source_mining_again_backfills_from_its_first_address(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a source that mines again reads back where its backfill stands right
    after resetting it: a replica that has not seen the reset answers where its last
    backfill ended, and a document changed while the source did not mine is never mined."""
    monkeypatch.setattr(dm, "BACKFILL_PAGE", 2)
    world.sources.append(_drive("notes", NOTES))  # it keeps the org's scan going
    for i in range(5):
        world.write(f"u{i}")
    _known(world)
    assert world.state[(ORG, NS, f"decision_mining/backfill/{DECKS}")] == "u3"
    world.sources[0] = _drive(mine_decisions=False)
    world.run()
    world.write("u0", revision="r2")
    world.run()  # the scan reads the write, which no mining source holds
    world.lag("state")
    world.sources[0] = _drive()
    world.pages.clear()
    world.run()
    assert world.pages[0] == ("source:decks", "") and world.uris_mined() == ["u0"]


def test_a_later_pass_carries_a_backfill_on_from_where_it_stands_whatever_replica_it_reads(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a pass that carries on a backfill an earlier pass, maybe another
    process's, started again reads where it stands, or the org's discovery state, from a
    replica behind on those writes: it resumes where the source's last backfill ended, or
    takes the source for one whose backlog is known, and a document changed while the
    source did not mine is never mined."""
    monkeypatch.setattr(dm, "BACKFILL_PAGE", 2)
    world.sources.append(_drive("notes", NOTES))  # it keeps the org's scan going
    for i in range(5):
        world.write(f"u{i}")
    _known(world)
    world.lag("state", "cursor")
    world.sources[0] = _drive(mine_decisions=False)
    world.run()
    world.write("u0", revision="r2")
    world.run()  # the scan reads the write, which no mining source holds
    world.sources[0] = _drive()
    # The pass that finds it mining again resets where its backfill stands, and runs out
    # of its discovery share before the first page.
    checks = iter([True])
    with monkeypatch.context() as m:
        m.setattr(dm.PassClock, "time_to_scan", lambda self: next(checks, False))
        world.run()
    assert world.cursor[f"discovery/{ORG}"]["backfill"] == [DECKS] and world.pages == []
    world.run()
    assert world.pages[0] == ("source:decks", "") and world.uris_mined() == ["u0"]


def test_an_org_s_state_stays_while_another_process_scans_it(world: _World) -> None:
    _known(world)
    world.sources = [_drive(mine_decisions=False)]
    world.busy.add(f"decision_mining:discovery:{ORG}")
    world.run()
    assert world.cursor[f"discovery/{ORG}"]["mining"] == [DECKS]


def test_an_org_s_state_left_uncleared_stops_neither_the_other_orgs_nor_the_mining(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an org whose discovery state cannot be cleared stops the orgs after it
    or the pass's mining, or goes uncounted."""
    _known(world)
    world.write("u1")
    stale = {"version": 1, "mining": [NOTES], "backfill": []}
    world.cursor.update({f"discovery/{OTHER}": stale, "discovery/initech": stale})
    cursor = dm._cursor

    class _Refusing:
        async def clear(self) -> None:
            raise RuntimeError("replica unavailable")

    monkeypatch.setattr(dm, "_cursor", lambda org: _Refusing() if org == OTHER else cursor(org))
    result = world.run()
    assert world.cursor[f"discovery/{OTHER}"] == stale and world.cursor["discovery/initech"] == ""
    assert result.errors == [f"{OTHER}: discovery state RuntimeError"]
    assert world.uris_mined() == ["u1"]


def test_no_org_s_scan_starts_past_the_pass_s_discovery_share(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the orgs' scans may take the whole pass: an org reached after the share
    is not scanned, and mines the sources its last scan left ready."""
    world.sources = [_drive(), _other("g", NOTES)]
    _known(world)
    world.write("u1")
    world.write("g1", src=world.sources[1])
    world.off = frozenset({OTHER})  # its document waits for this pass
    world.run()
    world.off = frozenset()
    world.write("g2", src=world.sources[1])
    scans = iter([True])
    monkeypatch.setattr(dm.PassClock, "time_to_scan", lambda self: next(scans, False))
    monkeypatch.setattr(dm, "_turns", itertools.count())
    world.scans.clear()
    world.run()
    assert [s["org"] for s in world.scans] == [ORG]
    assert world.uris_mined() == ["u1", "g1"]
    assert (OTHER, NOTES, f"{OTHER}-docs", "g2") not in world.table.rows


def test_a_stop_ends_discovery_between_orgs(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    world.sources = [_drive(), _other("g", NOTES)]
    _known(world)
    world.write("u1")
    monkeypatch.setattr(dm.pass_context, "stop_requested", lambda: bool(world.scans))
    world.scans.clear()
    result = world.run()
    assert len(world.scans) == 1 and world.mined == [] and result.orgs == 0


def test_every_org_s_sources_mine_at_once_up_to_the_pass_s_bound(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when one org's sources take the pass in turn before another org's start, or
    more sources mine at once than the pass's bound."""
    per = dm.MINING_CONCURRENCY
    world.sources = [
        *(_drive(f"a{i}", f"00000000-0000-4000-8000-0000000002{i:02d}") for i in range(per)),
        *(_other(f"g{i}", f"00000000-0000-4000-8000-0000000003{i:02d}") for i in range(per)),
    ]
    _known(world)

    def most_at_once() -> int:
        world.most = 0
        for src in world.sources:
            world.write(f"{src.name}-doc-{world.clock}", src=src)

        async def run() -> None:
            world.gate = asyncio.Event()
            task = asyncio.create_task(dm.run_pass(deadline_s=600.0))
            for _ in range(5_000):  # every source that may start has started
                await asyncio.sleep(0)
            world.gate.set()
            await task

        asyncio.run(run())
        return world.most

    assert most_at_once() == 2 * per
    monkeypatch.setattr(dm, "PASS_CONCURRENCY", per + 1)
    assert most_at_once() == per + 1


def test_a_stop_in_one_source_ends_every_other_source_s_mining_inside_the_pass(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a pass stopped in one source's mining returns while another source's
    mining still runs: the pass would no longer own its work, which holds a source lease."""
    world.sources = [_drive(), _drive("notes", NOTES)]
    _known(world)
    world.write("d1")
    world.write("n1", src=world.sources[1])
    checks = itertools.count()

    def check_stop() -> None:
        if next(checks):  # the second source's document: the first one's is being mined
            raise pass_context.PassStopped

    monkeypatch.setattr(dm.pass_context, "check_stop", check_stop)

    async def run() -> None:
        world.gate = asyncio.Event()
        with pytest.raises(pass_context.PassStopped):
            await dm.run_pass(deadline_s=600.0)
        assert world.uris_mined() == ["d1"] and world.running == 0

    asyncio.run(run())


# --- Counts ---


def test_the_process_that_scanned_an_org_keeps_its_counts_once_it_has_mined(
    world: _World,
) -> None:
    """Fails when the counts the list reads are not kept after the mining that changed
    them, leave out a source with no row, are kept by a process that did not scan the
    org, or are written again with no count changed."""
    world.sources.append(_drive("notes", NOTES))
    _known(world)
    world.write("u1")
    world.write("u2", searchable=False)
    world.run()
    kept = asyncio.run(dm.kept_counts(ORG, world.sources))
    assert kept[NOTES] == mining_store.Counts()
    decks = kept[DECKS]
    assert (decks.pending, decks.mined, decks.reason) == (1, 1, "not_searchable")
    assert decks.last_mined_at == world.table.of("u1").mined_at
    writes = world.state_writes
    world.run()  # u2 waits: no count changed
    assert world.state_writes == writes
    world.docs[(NS, "u2")]["live"] = True
    row = world.table.of("u2")
    world.table.rows[(ORG, DECKS, NS, "u2")] = dataclasses.replace(row, ripe_at=NOW)
    world.busy.add(f"decision_mining:discovery:{ORG}")  # another process scans the org
    world.run()
    assert world.uris_mined() == ["u1", "u2"] and world.state_writes == writes


def test_counts_that_cannot_be_kept_are_noted_and_the_pass_still_mines(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def down(*_: Any, **__: Any) -> Any:
        raise RuntimeError("replica unavailable")

    _known(world)
    world.write("u1")
    monkeypatch.setattr(mining_store, "counts", down)
    result = world.run()
    assert world.uris_mined() == ["u1"] and result.errors == [f"{ORG}: counts RuntimeError"]


def test_only_the_process_that_runs_the_deployment_part_exports_the_held_counts(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when every workers pod exports the org-wide counts, which a sum over the pods
    would multiply, or a pod that stopped leading keeps exporting its last counts."""
    world.sources = [_chat()]
    world.follow[CHAT] = {"slack_channels": {}}
    _known(world)
    world.write("slack://T0ACME01/C9/1765700000.000100", item_type="slack_thread")
    world.run()
    assert world.gauge[-1] == (0, 1)

    async def unread(*_: Any, **__: Any) -> Any:
        raise AssertionError("the counts are read by the leading process alone")

    monkeypatch.setattr(dm.leader, "runs_deployment_part", lambda: False)
    monkeypatch.setattr(mining_store, "held_counts", unread)
    world.run()
    assert world.gauge[-1] == (0, 0)


def test_the_held_counts_of_every_org_are_one_read_after_the_mining(world: _World) -> None:
    """Fails when the gauge reads each org's counts in turn, which after a pass's mining
    could outlast its deadline."""
    other = KnowledgeSource(
        org=OTHER, namespace=f"{OTHER}-docs", name="chat", kind="slack", source_id=NOTES
    )
    world.sources = [_chat(), other]
    world.follow = {CHAT: {"slack_channels": {}}, NOTES: {"slack_channels": {}}}
    _known(world)
    world.write("slack://T0ACME01/C9/1765700000.000100", item_type="slack_thread")
    world.write("slack://T0GLOBEX/C9/1765700000.000100", item_type="slack_thread", src=other)
    world.table.held_reads = 0
    world.run()
    assert world.gauge[-1] == (0, 2) and world.table.held_reads == 1


def test_a_chat_document_waits_for_its_channel_s_notice(world: _World) -> None:
    """Fails when a document of a channel whose members were not told that a model reads
    it is mined, or the gauge counts something other than the documents waiting now."""
    world.sources = [_chat()]
    told = {"read_from": "2026-12-01T00:00:00+00:00", "status": "ok", "mining_notice": "named"}
    world.follow[CHAT] = {
        "slack_channels": {"C1": told, "C2": {**told, "mining_notice": "pending"}}
    }
    _known(world)
    said = NOW - timedelta(days=1)
    for channel in ("C1", "C2", "C3"):
        world.write(
            f"slack://T0ACME01/{channel}/1765700000.000100", item_type="slack_thread", said=said
        )
    world.run()
    assert world.uris_mined() == ["slack://T0ACME01/C1/1765700000.000100"]
    reasons = sorted(r.reason for r in world.table.rows.values() if r.state == "waiting")
    assert reasons == ["no_entry", "pending_notice"]
    assert world.gauge[-1] == (1, 1)


def test_a_per_item_chat_source_mines_its_mirror_copies_once_told_and_the_fleet_reads_them(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a copy of a chat source kept for its channels' members, which lives in
    its namespace's mirror, is mined by the switch its registration row holds rather than
    the one in its controls, before its channel's members were told by a notice that names
    mining, or before every live build reads a decision there through its item's list, or
    when its run's ledger row is not marked."""
    from server.memory.app import decision_gates

    ready = False

    async def per_item_ready() -> bool:
        return ready

    monkeypatch.setattr(decision_gates, "per_item_ready", per_item_ready)
    src = dataclasses.replace(
        _chat(),
        access=MIRRORED_ACCESS,
        mirror=MIRROR,
        kind_options={"private_channels": {"access": "members"}},
        mine_decisions=True,
    )
    world.sources = [src]
    told = {"read_from": "2026-12-01T00:00:00+00:00", "status": "ok", "mining_notice": "named"}
    world.follow[CHAT] = {
        "slack_channels": {"G1": told, "G2": {**told, "mining_notice": "pending"}}
    }
    copies = [f"slack://T0ACME01/{c}/1765700000.000100#{CHAT}" for c in ("G1", "G2", "G3")]
    for uri in copies:
        world.write(
            uri,
            src=dataclasses.replace(src, namespace=MIRROR),
            item_type="slack_thread",
            said=NOW - timedelta(days=1),
        )
    world.run()
    assert world.mined == []  # its row's switch is no admin's choice
    world.controls_of(src, '{"mine_decisions": true}')
    world.run()
    assert world.mined == []
    waits = {r.source_uri: r.reason for r in world.table.rows.values() if r.state == "waiting"}
    assert waits == dict(zip(copies, ["rollout", "pending_notice", "no_entry"], strict=True))
    ready = True
    world.shift = timedelta(seconds=mining.LAST_WAIT_S)
    world.run()
    assert world.uris_mined() == [copies[0]]
    assert {r.doc_namespace for r in world.table.rows.values()} == {MIRROR}
    # Its run read a copy only some readers may read: its row, in the source's namespace,
    # is marked.
    assert [(r["namespace"], r["operation"], r.get("marked")) for r in world.cost_rows] == [
        (src.namespace, "worker.decision_mining", True)
    ]


# --- Uploads ---

UPLOADS = mining.uploads_source_id(ORG, NS)


def test_a_namespace_s_uploads_mine_as_one_source_of_their_own(world: _World) -> None:
    """Fails when a namespace with `mine_uploads` on does not mine its uploads with no
    source registered, mines a source's copy as an upload, or books the work, the spend or
    the row anywhere but the namespace's uploads id."""
    world.sources = []
    world.uploads = {ORG: [NS]}
    world.upload("standup.vtt", tags=("meeting",))
    world.write("copy", src=_drive())  # a copy whose source does not mine
    world.doc_usd = 0.25
    result = world.run()
    # Backfilled over the namespace's uploads, then mined in the same pass.
    assert world.pages == [("uploads", "")]
    [(uri, actor, attribution)] = world.mined
    assert (uri, actor) == ("standup.vtt", SYNC_WORKER_ACTOR)
    assert (attribution.org, attribution.namespace) == (ORG, NS)
    row = world.table.of("standup.vtt", UPLOADS)
    # Ripe at once: a meeting is no thread. Mined at the upload's stored text.
    assert (row.namespace, row.origin, row.state, row.mined_revision) == (
        NS,
        "meeting",
        "mined",
        world.docs[(NS, "standup.vtt")]["content_sha256"],
    )
    assert [k[1] for k in world.table.rows] == [UPLOADS]
    assert {(ns, sid) for _o, ns, sid, *_rest in world.spend} == {(NS, UPLOADS)}
    assert [(r["namespace"], r["operation"], r.get("marked")) for r in world.cost_rows] == [
        (NS, "worker.decision_mining", None)
    ]
    assert result.mined == 1
    # Where the backfill stands is kept in the namespace, which its erasure reaches, and no
    # counts are kept for the uploads: no source row lists them.
    assert world.state[(ORG, NS, f"decision_mining/backfill/{UPLOADS}")] == ""
    assert asyncio.run(dm.kept_counts(ORG, [mining.uploads_source(ORG, NS)])) == {}


def test_an_org_whose_only_mining_is_its_uploads_is_backfilled_again_once_on_again(
    world: _World,
) -> None:
    """Fails when the discovery state of an org whose only mining is a namespace's uploads
    is cleared while they mine, so each pass backfills them again, or outlives the switch
    going off, so uploads turned on again mine before their backlog is known again."""
    world.sources = []
    world.uploads = {ORG: [NS]}
    world.upload("a.vtt")
    world.run()
    world.run()
    assert world.pages == [("uploads", "")]
    world.uploads = {}
    world.run()
    assert world.cursor[f"discovery/{ORG}"] == ""
    world.upload("b.vtt")
    world.uploads = {ORG: [NS]}
    world.pages.clear()
    world.run()
    assert world.pages == [("uploads", "")]
    assert world.uris_mined() == ["a.vtt", "b.vtt"]


@pytest.mark.parametrize("refused", [[ORG], None], ids=["org_refused", "nothing_picked"])
def test_an_org_whose_only_mining_is_its_uploads_keeps_its_state_while_refused(
    world: _World, refused: list[str] | None
) -> None:
    """Fails when a pass that may not act on an org whose only mining is its uploads (the
    org suspended or deleting, or this process picking nothing) clears its discovery state,
    so the uploads are backfilled again from their first address once it takes work."""
    world.sources = []
    world.uploads = {ORG: [NS]}
    world.upload("a.vtt")
    world.run()
    known = world.cursor[f"discovery/{ORG}"]
    world.refused = refused
    world.run()
    assert world.cursor[f"discovery/{ORG}"] == known
    world.refused = []
    world.upload("b.vtt")
    world.run()
    assert world.pages == [("uploads", "")]
    assert world.uris_mined() == ["a.vtt", "b.vtt"]


def test_a_machine_authored_upload_takes_no_row(world: _World) -> None:
    """Fails when an agent's, a bot's or a summary's write with no `source:` tag, found by
    the backfill or by the scan, becomes a row of the uploads, which would take a person's
    upload's place in the batch a pass chooses."""
    world.sources = []
    world.uploads = {ORG: [NS]}
    world.upload("agent.md", author_kind="agent")
    world.upload("standup.vtt")
    world.run()
    world.upload("bot.md", author_kind="bot")
    world.upload("summary.md", ingested_format=SUMMARY_FORMAT)
    result = world.run()
    assert world.uris_mined() == ["standup.vtt"]
    assert [k[3] for k in world.table.rows] == ["standup.vtt"]
    assert (result.discovered, result.skipped) == (0, 0)


def test_an_upload_written_again_with_new_text_is_mined_again(world: _World) -> None:
    """Fails when an upload, which records no source revision, is never mined again after a
    new text, or is mined again by a rewrite of its tags alone or by its same text stored at
    a new revision (a rechunk, a reindex or the file sent again)."""
    world.sources = []
    world.uploads = {ORG: [NS]}
    _known(world)
    world.upload("standup.vtt")
    world.run()
    d = world.docs[(NS, "standup.vtt")]
    world.clock = max(world.clock + 1, time.time_ns())
    world.docs[(NS, "standup.vtt")] = {**d, "version": world.clock, "tags": ["reviewed"]}
    world.run()
    world.upload("standup.vtt")
    world.run()
    assert world.uris_mined() == ["standup.vtt"]
    world.upload("standup.vtt", text="standup, corrected")
    world.run()
    assert world.uris_mined() == ["standup.vtt", "standup.vtt"]
    assert world.table.of("standup.vtt", UPLOADS).mined_revision == sha256_document_text(
        "standup.vtt\nstandup, corrected"
    )


def test_uploads_mine_beside_a_source_of_the_same_namespace(world: _World) -> None:
    """Fails when the scan gives a source's copy to the uploads or an upload to the
    source, or one lease covers both."""
    world.uploads = {ORG: [NS]}
    _known(world)
    world.write("u1")
    world.upload("standup.vtt")
    world.run()
    assert sorted(world.uris_mined()) == ["standup.vtt", "u1"]
    assert world.table.of("u1").state == "mined"
    assert world.table.of("standup.vtt", UPLOADS).state == "mined"
    world.busy.add(dm.lease_name(ORG, UPLOADS))
    world.upload("standup.vtt", text="standup, corrected")
    world.write("u1", revision="r2")
    world.run()
    assert world.uris_mined()[2:] == ["u1"]
    assert world.table.of("standup.vtt", UPLOADS).state == "pending"


def test_a_repository_file_or_a_schema_card_is_no_upload(world: _World) -> None:
    """Fails when the backfill or the scan takes a document the code index wrote from a
    repository's Markdown file, or a live source's schema card, for an upload: neither
    carries a `source:` tag."""
    world.sources = []
    world.uploads = {ORG: [NS]}
    repo_file = ("source-kind:repo_file", "repo:r1")
    world.upload("repo/r1/README.md", tags=repo_file, actor=REPO_DOCUMENTS_ACTOR)
    world.upload("live-card:sales:db.orders", actor=LIVE_CARDS_ACTOR)
    world.upload("standup.vtt")
    world.run()
    world.upload("repo/r1/README.md", tags=repo_file, actor=REPO_DOCUMENTS_ACTOR)
    world.upload("live-card:sales:db.orders", actor=LIVE_CARDS_ACTOR)
    world.run()
    assert world.uris_mined() == ["standup.vtt"]
    assert [k[3] for k in world.table.rows] == ["standup.vtt"]


def test_a_namespace_without_the_switch_mines_no_upload(world: _World) -> None:
    _known(world)
    world.upload("standup.vtt")
    world.run()
    assert world.mined == [] and world.table.rows == {}


def test_turning_the_switch_off_stops_the_uploads_and_on_again_backfills_them(
    world: _World,
) -> None:
    """Fails when a namespace whose switch went off mid-pass mines its next upload, or one
    turned on again is not backfilled again."""
    world.uploads = {ORG: [NS]}
    _known(world)
    world.upload("a.vtt", source_modified_at=(NOW - timedelta(hours=1)).isoformat())
    world.upload("b.vtt", source_modified_at=(NOW - timedelta(hours=2)).isoformat())

    def flip(uri: str) -> None:
        world.uploads = {}

    world.answer = flip
    world.run()
    assert world.uris_mined() == ["a.vtt"]
    assert world.table.of("b.vtt", UPLOADS).state == "pending"
    world.answer = None
    world.run()
    assert world.uris_mined() == ["a.vtt"]
    world.uploads = {ORG: [NS]}
    world.pages.clear()
    world.run()
    assert world.pages == [("uploads", "")]
    assert world.uris_mined() == ["a.vtt", "b.vtt"]


# --- Rolling sources ---


# --- Documents stored apart ---


def test_a_document_stored_apart_alone_is_counted_and_never_mined(world: _World) -> None:
    """Fails when a pass says nothing of a document of a mining source stored in its home's
    derived shadow alone, under a label that names a namespace, a person or items: no
    decision is mined from one, since a decision's record is kept only in the namespace
    itself, and the pass's outcome counts it (`stored_apart`), naming no address. Or when
    such a document takes a row or is mined, or the count takes in one whose address holds
    a live document in the home, which is mined, a document of no mining source or a
    machine's upload. A document moved into the shadow leaves its row and is counted."""
    world.uploads = {ORG: [NS]}
    _known(world)
    world.write("shared.md")
    world.write("apart.md", apart=True)
    world.write("both.md")
    world.write("both.md", apart=True)  # a person's kept version beside the shared copy
    world.write("person.md", apart=True, actor="human:ana@acme.com")
    world.write("other.md", apart=True, src=_drive("other", "00000000-0000-4000-8000-0000000000ff"))
    world.upload("standup.vtt", apart=True)
    world.upload("agent.md", apart=True, author_kind="agent")
    result = world.run()
    assert result.stored_apart == {(ORG, APART, "apart.md"), (ORG, APART, "standup.vtt")}
    assert outcome(result)["stored_apart"] == 2
    assert sorted(world.uris_mined()) == ["both.md", "shared.md"]
    assert sorted(k[3] for k in world.table.rows) == ["both.md", "shared.md"]
    assert result.discovered == 2
    # Moved into the shadow: the home's copy goes, and its row with it. (The scan reads
    # again the writes within its clock margin, which are counted again.)
    world.remove("shared.md")
    world.write("shared.md", apart=True)
    result = world.run()
    assert (ORG, APART, "shared.md") in result.stored_apart and result.forgotten == 1
    assert outcome(result)["stored_apart"] == len(result.stored_apart)
    assert sorted(k[3] for k in world.table.rows) == ["both.md"]
    assert sorted(world.uris_mined()) == ["both.md", "shared.md"]


def test_a_backfill_counts_the_documents_stored_apart_beside_its_pages(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a source that starts mining says nothing of the documents already stored
    apart in its home's derived shadow, which no later scan finds until they are written
    again, or takes one for a pending row. The shadow is paged beside the home over the
    same addresses: a page ends at the first full read's last address, so neither name's
    addresses past it are skipped, and the backfill ends once neither read is full."""
    monkeypatch.setattr(dm, "BACKFILL_PAGE", 2)
    monkeypatch.setattr(dm, "BACKFILL_PAGES", 1)
    for i in range(3):
        world.write(f"u{i}", said=NOW - timedelta(days=3 - i))
    for i in range(4):
        # Written before the source mined: only its backfill finds them.
        world.write(f"a{i}", apart=True, version=i + 1)
    counted = [outcome(world.run())["stored_apart"] for _ in range(4)]
    assert counted == [2, 2, 0, 0]
    assert world.pages == [
        ("source:decks", ""),
        ("source:decks", "a1"),
        ("source:decks", "a3"),
        ("source:decks", "u1"),
    ]
    assert world.apart_pages == world.pages
    assert world.cursor[f"discovery/{ORG}"]["backfill"] == []
    assert sorted(k[3] for k in world.table.rows) == ["u0", "u1", "u2"]
    assert world.uris_mined() == ["u2", "u1", "u0"]


def _rolling() -> KnowledgeSource:
    """A rolling Drive source, under the default window, an admin turned mining on for."""
    return _drive(kind_options={}, mining_enabled_at=NOW.isoformat())


def _mined_ranges(world: _World) -> Any:
    return json.loads(world.states["decks"]["detail"]).get(rolling.MINED_KEY)


def test_a_rolling_source_records_each_revision_before_any_copy_is_mined(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a rolling source an admin turned mining on for mines a copy before the
    copy's revision and derivation time are kept, which the governance pass stamps the
    decisions mined from it by; when they take a write per copy; or when the extractor is
    not held to the revision recorded, which a copy derived again since would leave with
    no range."""
    world.sources = [_rolling()]
    fresh = (NOW - timedelta(days=1)).isoformat()
    world.write("u1", derived_at=fresh)
    world.write("u2", derived_at=fresh)
    recorded: list[tuple[Any, list[str]]] = []
    entries: list[list[str]] = []
    write, read = dm.source_store.write_state, dm.source_store.read_states

    async def _write(*a: Any, **kw: Any) -> None:
        if rolling.MINED_KEY in kw["detail"]:
            recorded.append((kw["detail"][rolling.MINED_KEY], sorted(world.uris_mined())))
        await write(*a, **kw)

    async def _read(*a: Any, **kw: Any) -> Any:
        if "entries" in kw:
            entries.append(sorted(kw["entries"]["decks"][rolling.MINED_KEY]))
        return await read(*a, **kw)

    monkeypatch.setattr(dm.source_store, "write_state", _write)
    monkeypatch.setattr(dm.source_store, "read_states", _read)
    world.run()
    assert sorted(world.uris_mined()) == ["u1", "u2"]
    ranges = {"u1": [[1, 1, fresh]], "u2": [[1, 1, fresh]]}
    # One write before the first copy is mined holds both, after a read of their ranges
    # alone.
    assert recorded == [(ranges, [])]
    assert entries == [["u1", "u2"]]
    window = rolling.rolling_of(world.sources[0])
    assert window is not None
    copy = rolling.Recorded.of(1, datetime.fromisoformat(fresh), window)
    assert sorted(world.rolling_copies) == [("u1", copy), ("u2", copy)]
    # A copy written again at a new revision is recorded at its own time before it is
    # mined, beside the revision before it.
    again = NOW.isoformat()
    world.write("u1", revision="r2", derived_at=again)
    recorded.clear()
    world.run()
    ranges["u1"] = [[1, 1, fresh], [2, 2, again]]
    assert recorded == [(ranges, ["u1", "u2"])]
    assert world.rolling_copies[-1] == ("u1", rolling.Recorded.of(2, NOW, window))
    assert _mined_ranges(world) == ranges


def test_a_worker_fed_source_under_bounded_terms_mines_its_recorded_copies(
    world: _World,
) -> None:
    """Fails when a source a worker feeds, whose terms in force bound its copies to 7 days,
    hands a copy to the extractor with no recorded revision, which the extractor refuses
    as a rolling copy, or is not mined once an admin turned mining on; or when a switch
    its origin's default set mines it under the window."""
    src = _assigned()
    world.sources = [src]
    terms = json.dumps({"storage": "bounded", "bounded_days": 7})
    world.cards[(src.namespace, src.name, src.source_id)] = {"terms_override": terms}
    fresh = NOW - timedelta(days=1)
    world.write("w1", src=src, derived_at=fresh.isoformat())
    world.controls_of(src, json.dumps({"mine_decisions": True, "default_reason": "origin_listed"}))
    world.run()
    assert world.mined == [] and world.table.rows == {}
    world.controls_of(src, json.dumps({"mine_decisions": True, "default_reason": "set_by_admin"}))
    world.run()
    window = rolling.worker_window(Terms("bounded", 7))
    assert window is not None
    assert world.uris_mined() == ["w1"]
    assert world.rolling_copies == [("w1", rolling.Recorded.of(1, fresh, window))]
    assert world.mined_for == [("w1", (src, window))]
    detail = json.loads(world.states[src.name]["detail"])
    assert detail[rolling.MINED_KEY] == {"w1": [[1, 1, fresh.isoformat()]]}


def test_a_mirrored_worker_fed_source_under_bounded_terms_mines_nothing(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a per-item source a worker feeds, whose terms in force bound its copies,
    is mined on a switch an admin set (`mining.window_refuses`). With no bound on its
    copies it mines."""
    from server.memory.app import decision_gates

    async def per_item_ready() -> bool:
        return True

    monkeypatch.setattr(decision_gates, "per_item_ready", per_item_ready)
    src = dataclasses.replace(_assigned(), access=MIRRORED_ACCESS, mirror=MIRROR)
    world.sources = [src]
    terms = json.dumps({"storage": "bounded", "bounded_days": 7})
    world.cards[(src.namespace, src.name, src.source_id)] = {"terms_override": terms}
    world.write(
        "w1",
        src=dataclasses.replace(src, namespace=MIRROR),
        derived_at=(NOW - timedelta(days=1)).isoformat(),
    )
    world.controls_of(src, json.dumps({"mine_decisions": True, "default_reason": "set_by_admin"}))
    world.run()
    assert world.mined == [] and world.table.rows == {}
    del world.cards[(src.namespace, src.name, src.source_id)]
    world.run()
    assert world.uris_mined() == ["w1"]


def test_a_rolling_copy_is_mined_only_while_its_decisions_can_live(world: _World) -> None:
    """Fails when the worker spends model calls on a rolling copy whose decisions the
    governance pass would stamp at once, or within `rolling.MINING_MARGIN`, before the
    cascade's backfill could write an edge the extractor's write left out: one near its
    expire age, one with no derivation time and no clock, or a legacy one counted from a
    clock that started long ago. Each waits for its next derivation, recording nothing; a
    clock that started lately counts one derived before it, or naming no time, from it."""
    src = _rolling()
    window = rolling.rolling_of(src)
    assert window is not None
    world.sources = [src]
    fresh = NOW - timedelta(days=1)
    due_now = NOW - window.expire_age + rolling.DECISION_LEAD
    world.write("fresh", derived_at=fresh.isoformat())
    world.write("old", derived_at=due_now.isoformat())
    world.write("near", derived_at=(due_now + rolling.MINING_MARGIN).isoformat())
    world.write("legacy")

    def clock(since: datetime) -> None:
        detail = {
            **json.loads(world.states["decks"]["detail"]),
            rolling.SINCE_KEY: since.isoformat(),
        }
        world.states["decks"] = {"state_value": "", "detail": json.dumps(detail)}

    world.run()
    assert world.uris_mined() == ["fresh"]
    assert list(_mined_ranges(world)) == ["fresh"]
    for uri in ("old", "near", "legacy"):
        assert (world.table.of(uri).state, world.table.of(uri).reason) == ("waiting", "rolling_due")
        # Only a new derivation or a new clock moves its due time: no shorter wait.
        assert world.table.of(uri).ripe_at == NOW + timedelta(seconds=mining.LAST_WAIT_S)
    clock(NOW - timedelta(days=40))
    world.shift = timedelta(hours=1)
    world.run()
    assert world.uris_mined() == ["fresh"]
    clock(fresh)
    world.shift = timedelta(hours=2)
    world.run()
    assert sorted(world.uris_mined()) == ["fresh", "legacy", "near", "old"]
    assert sorted(_mined_ranges(world)) == ["fresh", "legacy", "near", "old"]


def test_a_rolling_copy_coming_due_during_its_turn_waits_before_its_model_calls(
    world: _World,
) -> None:
    """Fails when a turn mines a copy whose decisions came due within `rolling.MINING_MARGIN`
    while the turn mined the copies before it: the time between recording a copy and
    mining it is the pass's length, which the margin does not hold."""
    src = _rolling()
    window = rolling.rolling_of(src)
    assert window is not None
    world.sources = [src]
    # Its decisions come due half an hour past the margin when the turn records it.
    due_now = NOW - window.expire_age + rolling.DECISION_LEAD
    derived = due_now + rolling.MINING_MARGIN + timedelta(minutes=30)
    world.write("u1", derived_at=derived.isoformat())
    world.write("u2", derived_at=derived.isoformat())

    def slow(uri: str) -> ExtractReport:
        world.shift = timedelta(hours=1)  # the first copy's model calls take an hour
        return ExtractReport(uri, False)

    world.answer = slow
    world.run()
    (mined,) = world.uris_mined()
    late = world.table.of("u2" if mined == "u1" else "u1")
    assert (late.state, late.reason) == ("waiting", "rolling_due")
    assert late.ripe_at == NOW + world.shift + timedelta(seconds=mining.LAST_WAIT_S)


def test_a_rolling_copy_its_turn_could_not_record_waits_for_the_next_turn(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a copy the read of the live revisions missed, which a later turn records
    and mines, waits as one whose decisions would come due too soon (`rolling_due`), and
    for the longest wait."""
    world.sources = [_rolling()]
    fresh = (NOW - timedelta(days=1)).isoformat()
    world.write("u1", derived_at=fresh)
    world.write("u2", derived_at=fresh)
    read = dm.source_store.revisions_at

    async def lagging(org: str, ns: str, tag: str, uris: Any, **kw: Any) -> list[Any]:
        return [d for d in await read(org, ns, tag, uris, **kw) if d["source_uri"] != "u2"]

    monkeypatch.setattr(dm.source_store, "revisions_at", lagging)
    world.run()
    assert world.uris_mined() == ["u1"]
    row = world.table.of("u2")
    assert (row.state, row.reason) == ("waiting", "rolling_unrecorded")
    assert row.ripe_at == NOW + timedelta(seconds=mining.FIRST_WAIT_S)
    monkeypatch.setattr(dm.source_store, "revisions_at", read)
    world.shift = timedelta(seconds=mining.FIRST_WAIT_S)
    world.run()
    assert world.uris_mined() == ["u1", "u2"]
    assert list(_mined_ranges(world)) == ["u1", "u2"]


def test_a_rolling_source_records_only_the_copies_its_turn_mines(world: _World) -> None:
    """Fails when a rolling source records the range of a copy its turn settles unmined: a
    machine-authored one, one waiting for its chunks or one waiting for every live build
    to keep its label. The range would come due with no decision to stamp and have the
    governance pass read every edge of the source for it."""
    world.sources = [_rolling()]
    fresh = (NOW - timedelta(days=1)).isoformat()
    world.write("person", derived_at=fresh)
    world.write("bot", derived_at=fresh, author_kind="bot")
    world.write("labelled", derived_at=fresh, searchable=False)
    world.run()
    assert world.uris_mined() == ["person"]
    assert world.table.of("bot").reason == "machine_authored"
    assert world.table.of("labelled").reason == "not_searchable"
    assert list(_mined_ranges(world)) == ["person"]
    world.docs[(NS, "labelled")]["live"] = True
    row = world.table.of("labelled")
    world.table.rows[(ORG, DECKS, NS, "labelled")] = dataclasses.replace(
        row, reason=dm._ROLLOUT_WAIT, ripe_at=NOW
    )
    world.removals_ready = False
    world.run()
    assert world.uris_mined() == ["person"]
    assert world.table.of("labelled").reason == dm._ROLLOUT_WAIT
    assert list(_mined_ranges(world)) == ["person"]


def test_a_rolling_turn_yields_its_lease_to_the_governance_pass_that_asked(
    world: _World,
) -> None:
    """Fails when a turn of a rolling source mines on past a fresh ask of the governance
    pass for its mining lease (`rolling.STAMP_WANTED_KEY`), which then waits for it pass
    after pass and stamps late, when a turn that starts after the ask still records its
    copies, or when a stale ask still stops it: the rows it leaves are chosen again, and
    the next turn mines them."""
    world.sources = [_rolling()]
    fresh = (NOW - timedelta(days=1)).isoformat()
    world.write("u1", derived_at=fresh)
    world.write("u2", derived_at=fresh)

    def ask(at: datetime) -> None:
        detail = json.loads(world.states.get("decks", {}).get("detail", "{}"))
        detail[rolling.STAMP_WANTED_KEY] = at.isoformat()
        world.states["decks"] = {"state_value": "", "detail": json.dumps(detail)}

    ask(NOW - timedelta(minutes=1))
    world.run()
    assert world.uris_mined() == [] and _mined_ranges(world) is None
    assert {world.table.of(u).state for u in ("u1", "u2")} == {"pending"}
    ask(NOW - rolling.STAMP_WAIT)
    world.run()
    assert sorted(world.uris_mined()) == ["u1", "u2"]


def test_a_rolling_turn_judges_each_row_once(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a rolling source's turn judges a row it recorded or settled when it read
    the copies (`dm._settle_as`, which reads the label rollout gate) again before mining or
    settling it."""
    world.sources = [_rolling()]
    fresh = (NOW - timedelta(days=1)).isoformat()
    world.write("person", derived_at=fresh)
    world.write("bot", derived_at=fresh, author_kind="bot")
    judged: list[str] = []
    settle_as = dm._settle_as

    async def counted(turn: Any, row: Any, head: Any, revision: str) -> Any:
        judged.append(row.source_uri)
        return await settle_as(turn, row, head, revision)

    monkeypatch.setattr(dm, "_settle_as", counted)
    world.run()
    assert world.uris_mined() == ["person"]
    assert world.table.of("bot").reason == "machine_authored"
    assert sorted(judged) == ["bot", "person"]
