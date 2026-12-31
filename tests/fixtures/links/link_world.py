"""An org's links, documents and reader in memory, for the unit tests of the links read.

`LinkWorld` stands in for the stores a links read calls: the rows of `item_link_ends`
(one per end of each link, as its view writes them, the newest version of each key
alone, as FINAL reads, a retracted one with the time it was retracted), the aliases, the
document heads, the reader's reach, the label sets of each derived shadow it may read,
the mirrored sources it is admitted to, the source kinds and the extractor versions the
reader's scope serves strong (none unless a test sets `downgraded`), every other
`extractor:` row served as a lead. Its reach refuses a reserved name as the gate does, so
a shadow row is readable only through its target. `install` patches them in, and
`install_cause_read` the bisect's cause read too.
`end_rows` keeps each key's order, its position and its `as_of` terms as the statement
does (with `last_first`, it sends each page's rows last first, an order a `UNION ALL` may
send them in), and records every page it answers; `head_columns` records the addresses of
each read, and `source_kinds` the names and ids of each. The plan admits a copy for as
long as it is in `admitted`, so a proof checked after it leaves fails; search and listing
show the reader every admitted copy but those in `unlisted`, and `confirmed` records the
copies the plan was asked to confirm.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth.fanout import Split
from server.core import naming, per_item_scope, request_work
from server.core.label_scope import LabelScope
from server.identity.domain import relations
from server.knowledge.api.models_knowledge import KnowledgeGetInput
from server.knowledge.app import item_links_read, link_audits
from server.knowledge.app.item_links_read import Downgraded, StrongOnly
from server.knowledge.app.source_access import Admitted
from server.knowledge.domain.addresses import canonical, key, parse_decision_address
from server.knowledge.domain.item_links import (
    DIRECTION_CODE,
    EPOCH,
    STATED_ASSERTER,
    AuthorityTerms,
    EndRow,
    LinkPosition,
    RowPosition,
)
from server.knowledge.store.documents import DocumentRow
from server.memory.app.decision_ends import DecisionEnd

ORG = "acme"
AT = datetime(2026, 12, 1, 12, 0)
FOLLOW_MAX = 200  # the pages `LinkWorld.follow` reads before it fails as never ending


async def _every_replica(_migration: int) -> bool:
    """The fleet gate with every replica past the migration."""
    return True


@dataclass
class Head:
    """A document's newest row, as a head read answers it."""

    namespace: str
    source_uri: str
    title: str = ""
    tags: tuple[str, ...] = ()
    revision: int = 1
    deleted: bool = False
    reach_removed: tuple[str, ...] = ()
    # A writer's own document, unless a case gives it another class or none.
    source_class: str = "asserted"
    actor: str = ""
    # A labelled document's set, stored in its target's derived shadow; 0 for none.
    label_set_id: int = 0
    # the entries of that set, which a capped shadow's rows are judged by
    input_namespaces: tuple[str, ...] = ()

    def row(self) -> dict[str, Any]:
        return {
            "namespace": self.namespace,
            "source_uri": self.source_uri,
            "version": 1,
            "superseded_at": AT if self.deleted else None,
            "ingested_at": AT,
            "title": self.title,
            "tags": list(self.tags),
            "revision": self.revision,
            "source_class": self.source_class,
            "actor": self.actor,
            "access_json": "",
            "label_set_id": self.label_set_id,
            "input_namespaces": list(self.input_namespaces),
            "reach_removed": list(self.reach_removed),
        }


@dataclass
class Page:
    """One `end_rows` call: the keys it read, the position each read past, the rows and
    the time it read at."""

    keys: list[int]
    after: dict[int, LinkPosition | RowPosition]
    per_end: int
    rows: int
    at: datetime | None = None


@dataclass
class LinkWorld:
    """The stores of one org. `reach` holds the namespaces the reader reads, `withheld`
    the documents there it may not read, `shadows` the label sets of each derived shadow
    the reader may read, `admitted` the mirrored copies `(mirror, source_uri)` its plan
    admits, and `unlisted` those of them search and listing do not show the reader."""

    reach: set[str] = field(default_factory=lambda: {"pub"})
    shadows: dict[str, tuple[int, ...]] = field(default_factory=dict)
    withheld: set[tuple[str, str]] = field(default_factory=set)
    skipped: list[str] = field(default_factory=list)
    heads: dict[tuple[str, str], Head] = field(default_factory=dict)
    ends: dict[tuple[Any, ...], EndRow] = field(default_factory=dict)
    # the retraction time of each retracted row, the row kept as FINAL keeps it
    removed: dict[tuple[Any, ...], datetime] = field(default_factory=dict)
    aliases: list[dict[str, Any]] = field(default_factory=list)
    mirror_sources: dict[tuple[str, str], str] = field(default_factory=dict)
    admitted: set[tuple[str, str]] = field(default_factory=set)
    unlisted: set[tuple[str, str]] = field(default_factory=set)
    # the copies the plan was asked to confirm, in order
    confirmed: list[tuple[str, str]] = field(default_factory=list)
    marked: bool = False
    last_first: bool = False
    kinds: list[tuple[str, str, str, str]] = field(default_factory=list)
    pages: list[Page] = field(default_factory=list)
    head_reads: list[tuple[str, list[str]]] = field(default_factory=list)
    kind_reads: list[tuple[list[tuple[str, str]], list[str]]] = field(default_factory=list)
    alias_reads: int = 0
    # Each namespace's relation registry; one not named here reads the seed's.
    registries: dict[str, relations.RelationIndex] = field(default_factory=dict)
    downgraded: Downgraded = StrongOnly(frozenset())
    # the owner namespaces each scope asked the extractors' serving state for
    downgrade_reads: list[list[str]] = field(default_factory=list)

    # entity address -> how it resolves; any other is unresolved
    entities: dict[str, Any] = field(default_factory=dict)
    # the mentions of each `entity_read.resolve_links` call
    entity_calls: list[list[Any]] = field(default_factory=list)
    # record address -> the namespace of the record a read of it serves the reader
    records: dict[str, str] = field(default_factory=dict)
    # record address -> the live call its kind binds; any other binds none
    live: dict[str, Any] = field(default_factory=dict)
    # the addresses of each `entity_read.live_calls` call
    live_reads: list[list[str]] = field(default_factory=list)
    # decision address -> the namespace that stores it and its title; any other names none
    decisions: dict[str, tuple[str, str]] = field(default_factory=dict)
    # stored address of a per-item decision -> its end, as the resolver answers one the list
    # of the item it governs from admits the reader to (`decision_ends.DecisionEnd.item`)
    per_item: dict[str, DecisionEnd] = field(default_factory=dict)

    # --- what the world holds ---------------------------------------------------------

    def doc(self, uri: str, *, ns: str = "pub", **kw: Any) -> Head:
        head = Head(ns, uri, title=kw.pop("title", uri), **kw)
        self.heads[(ns, uri)] = head
        return head

    def link(
        self,
        owner: str,
        source: str,
        target: str,
        *,
        ns: str = "pub",
        relation: str = "references",
        asserter: str = STATED_ASSERTER,
        authority: str = "strong",
        basis: str = "stated",
        at: datetime = AT,
        attributes: Mapping[str, str] | None = None,
        removed: bool = False,
        valid_from: datetime = EPOCH,
        valid_to: datetime = EPOCH,
    ) -> None:
        """`owner` in `ns` asserts `source -relation-> target` at `at`: its `out` row at
        the source's key and its `in` row at the target's, the newest assertion of the key
        replacing an older one. `removed` retracts it at `at` instead, the row keeping
        the time it was asserted."""
        a, b = canonical(source), canonical(target)
        ka, kb = key(ORG, a), key(ORG, b)
        for end, other, end_address, other_address, direction in (
            (ka, kb, a, b, "out"),
            (kb, ka, b, a, "in"),
        ):
            row = EndRow(
                end, relation, direction, ns, owner, asserter, other, end_address, other_address,
                basis, authority, "", dict(attributes or {}), valid_from, valid_to, at,
            )  # fmt: skip
            k = (end, relation, DIRECTION_CODE[direction], other, ns, owner, asserter)
            if removed:
                if k in self.ends:
                    self.removed[k] = at
            else:
                self.ends[k] = row
                self.removed.pop(k, None)

    def alias(
        self,
        alias_address: str,
        canonical_address: str,
        *,
        ns: str = "pub",
        reason: str,
        owner: str | None = None,
    ) -> None:
        """`owner` in `ns` asserts that `alias_address` names `canonical_address`; the
        item named owns its alias unless `owner` says otherwise ('' for a source's own
        mapping)."""
        self.aliases.append(
            {
                "alias_key": key(ORG, alias_address),
                "namespace": ns,
                "canonical_address": canonical_address,
                "alias_address": alias_address,
                "owner_uri": canonical_address if owner is None else owner,
                "reason": reason,
                "asserted_at": AT,
            }
        )

    def hub(self, seed: str, n: int, *, strong_every: int = 1, prefix: str = "t") -> list[str]:
        """`n` documents the seed references, asserted a minute apart (the last newest),
        every `strong_every`-th strong and the rest leads; their addresses."""
        targets = [f"{prefix}/{i:05d}.md" for i in range(n)]
        for i, t in enumerate(targets):
            self.doc(t)
            strong = i % strong_every == 0
            self.link(
                seed,
                seed,
                t,
                authority="strong" if strong else "lead",
                at=AT + timedelta(minutes=i),
            )
        return targets

    # --- the stores, as a links read calls them ---------------------------------------

    def _served(self, r: EndRow) -> EndRow:
        """`r` at the authority the scope's rule serves it at: a lead when an extractor
        version the scope does not let serve strong links asserts it."""
        strong = isinstance(self.downgraded, StrongOnly) and (
            (r.namespace, r.asserter) in self.downgraded.pairs
        )
        if not r.asserter.startswith("extractor:") or strong:
            return r
        return r._replace(authority="lead")

    async def end_rows(
        self,
        org: str,
        keys: Sequence[int],
        owners: Sequence[str],
        *,
        pairs: Sequence[tuple[str, str]],
        direction: str,
        terms: AuthorityTerms,
        after: Mapping[int, LinkPosition | RowPosition],
        per_end: int,
        at: datetime | None = None,
        valid_at: datetime | None = None,
        skip: Sequence[str] = (),
        ch: Any = None,
    ) -> list[EndRow]:
        # The read binds its scope's rule, by which the rows below are served.
        scope: Any = SimpleNamespace(downgraded=self.downgraded)
        strong = item_links_read.authority_terms(scope, "strong")
        assert org == ORG and terms in (strong, item_links_read.authority_terms(scope, "all"))
        out: list[EndRow] = []
        for k in keys:
            rows = sorted(
                (
                    self._served(r)
                    for rk, r in self.ends.items()
                    if r.end_key == k
                    and r.namespace in owners
                    and self._live(rk, r, at)
                    and _holds(r, valid_at)
                    and r.relation not in skip
                ),
                key=_row_key,
            )
            if pairs:
                rows = [r for r in rows if (r.relation, r.direction) in set(pairs)]
            elif direction != "both":
                rows = [r for r in rows if r.direction == direction]
            # a decision relation's row only as decision lineage asserted it
            reserved, lineage = terms.params["reserved_relations"], terms.params["lineage_asserter"]
            rows = [r for r in rows if r.relation not in reserved or r.asserter == lineage]
            if terms == strong:
                rows = [r for r in rows if r.authority == "strong"]
            past = after.get(k)
            if isinstance(past, LinkPosition):
                rows = [r for r in rows if r.link > past.link]
            elif past is not None:
                rows = [r for r in rows if _row_key(r) > _row_key(past)]
            out += rows[:per_end]
        self.pages.append(Page(list(keys), dict(after), per_end, len(out), at))
        return out[::-1] if self.last_first else out

    def _live(self, k: tuple[Any, ...], r: EndRow, at: datetime | None) -> bool:
        """Whether the row is live now (`at` None) or was at `at`: asserted by then and
        not retracted by then, its newest assertion tested."""
        gone = self.removed.get(k)
        if at is None:
            return gone is None
        when = _naive(at)
        return r.asserted_at <= when and (gone is None or gone > when)

    async def alias_rows(
        self, org: str, keys: Sequence[int], owners: Sequence[str], **_: Any
    ) -> list[dict[str, Any]]:
        return [a for a in self.aliases if a["alias_key"] in set(keys) and a["namespace"] in owners]

    async def owned_alias_addresses(
        self, org: str, owners: Mapping[tuple[str, str], Sequence[str]], **_: Any
    ) -> dict[tuple[str, str], list[str]]:
        self.alias_reads += 1
        out: dict[tuple[str, str], list[str]] = {}
        for a in self.aliases:
            owner = (a["namespace"], a["owner_uri"])
            if a["canonical_address"] in owners.get(owner, ()):
                out.setdefault(owner, []).append(a["alias_address"])
        return out

    async def head_columns(
        self, org: str, namespace: str, uris: Sequence[str], columns: Any, *, deleted: bool
    ) -> dict[str, dict[str, Any]]:
        """Each head's address, version and deletion, then the `columns` the read selects,
        as `documents.head_columns` answers them."""
        self.head_reads.append((namespace, list(uris)))
        found = {u: self.heads[(namespace, u)] for u in uris if (namespace, u) in self.heads}
        selected = {"source_uri", "version", "superseded_at", *columns}
        return {
            u: {k: v for k, v in h.row().items() if k in selected}
            for u, h in found.items()
            if deleted or not h.deleted
        }

    async def readable(self, org: str, targets: Iterable[tuple[str, str]], **_: Any) -> set:
        """`link_targets.readable` and `readable_rows`: the gate refuses a reserved name, a
        shadow's among them, whatever the reader reads."""
        return {
            t
            for t in targets
            if not naming.is_reserved_name(t[0]) and t[0] in self.reach and t not in self.withheld
        }

    def label_scope(self, targets: Iterable[str] | None) -> LabelScope:
        """The reader's label scope over `targets`: each target's shadow it may read, with
        the label sets `shadows` gives it."""
        held = tuple(sorted(set(targets or ())))
        return LabelScope(
            targets=held,
            shadows={s: ids for s, ids in self.shadows.items() if naming.target_of(s) in held},
        )

    async def source_kinds(
        self, org: str, names: Sequence[tuple[str, str]], ids: Sequence[str], **_: Any
    ) -> list[tuple[str, str, str, str]]:
        self.kind_reads.append((list(names), list(ids)))
        return [k for k in self.kinds if (k[0], k[1]) in set(names) or k[2] in set(ids)]

    async def prepare(self, org: str, namespaces: list[str], **_: Any) -> Any:
        def stored(item: Admitted) -> tuple[str, str]:
            return (item.candidate["namespace"], item.candidate["source_uri"])

        async def check(candidates: list[dict[str, Any]], *, live: bool = True) -> list[Admitted]:
            """The copies the plan admits; it confirms none itself."""
            return [
                Admitted(c["namespace"], c, self.heads[(c["namespace"], c["source_uri"])].row())
                for c in candidates
                if (c["namespace"], c["source_uri"]) in self.admitted
            ]

        async def confirm(items: list[Admitted]) -> list[Admitted]:
            self.confirmed += [stored(item) for item in items]
            return items

        if self.mirror_sources and not per_item_scope.current().checks_rows:
            # A plan that binds sources marks the request before any of its reads runs,
            # outside a check of rows' items alone (`source_access.prepare`).
            request_work.mark_mirrored()
        return SimpleNamespace(
            sources=dict(self.mirror_sources),
            check=check,
            confirm=confirm,
            discoverable=lambda item: stored(item) not in self.unlisted,
            marked=self.marked,
            failed=False,
            unread=False,
            current=lambda _item: True,
            current_evidence=lambda _evidence: True,
        )

    async def load_relations(self, org: str, namespace: str) -> relations.RelationIndex:
        return self.registries.get(namespace) or relations.index(())

    async def load_relations_of(
        self, org: str, namespaces: Iterable[str]
    ) -> dict[str, relations.RelationIndex]:
        return {ns: await self.load_relations(org, ns) for ns in namespaces}

    async def namespaces_to_search(self, org: str, namespace: str, scope: str, **_: Any) -> Split:
        return Split(sorted(self.reach), list(self.skipped))

    def install(self, monkeypatch: pytest.MonkeyPatch, *, subject: str = "ana") -> None:
        """Patch the stores and the caller of a links read with this world's."""
        read = item_links_read

        async def scope(org: str, targets: Iterable[str] | None) -> LabelScope:
            return self.label_scope(targets)

        async def downgrade_for(org: str, namespaces: Iterable[str]) -> Downgraded:
            self.downgrade_reads.append(list(namespaces))
            return self.downgraded

        async def resolve_links(org: str, links: Sequence[Any]) -> list[Any]:
            self.entity_calls.append(list(links))
            return [self.entities.get(m.address, read.entity_read.UNRESOLVED) for m in links]

        monkeypatch.setattr(read, "fleet_at_cached", _every_replica)

        async def live_calls(org: str, addresses: Sequence[str]) -> dict[str, Any]:
            self.live_reads.append(list(addresses))
            return {a: self.live[a] for a in addresses if a in self.live and a in self.records}

        async def resolve_decisions(
            org: str,
            namespaces: Collection[str],
            addresses: Iterable[str],
            *,
            mirrors: Mapping[str, str] | None = None,
        ) -> dict[str, DecisionEnd | None]:
            # The world's decisions live in their namespaces; a per-item one, in its mirror,
            # resolves as its list admits the reader.
            return {
                a: self.per_item.get(a)
                or (
                    DecisionEnd(*self.decisions[a], "derived")
                    if a in self.decisions and self.decisions[a][0] in namespaces
                    else None
                )
                for a in addresses
                if parse_decision_address(a) is not None
            }

        monkeypatch.setattr(read.entity_read, "resolve_links", resolve_links)
        monkeypatch.setattr(read.entity_read, "live_calls", live_calls)
        monkeypatch.setattr(read.decision_ends, "resolve", resolve_decisions)
        monkeypatch.setattr(read, "load_relations", self.load_relations)
        monkeypatch.setattr(link_audits, "downgrade_for", downgrade_for)
        monkeypatch.setattr(read, "namespaces_to_search", self.namespaces_to_search)
        monkeypatch.setattr(
            read,
            "current_auth",
            lambda: SimpleNamespace(subject=subject, wields_platform_admin=False),
        )
        monkeypatch.setattr(read, "is_end_user", lambda _auth: False)
        monkeypatch.setattr(read.label_scope, "scope", scope)
        monkeypatch.setattr(read.source_access, "prepare", self.prepare)
        monkeypatch.setattr(read.link_targets, "readable", self.readable)
        monkeypatch.setattr(read.link_targets, "readable_rows", self.readable)
        monkeypatch.setattr(read.documents, "head_columns", self.head_columns)
        monkeypatch.setattr(read.sources_store, "source_kinds", self.source_kinds)
        monkeypatch.setattr(read.store, "end_rows", self.end_rows)
        monkeypatch.setattr(read.store, "alias_rows", self.alias_rows)
        monkeypatch.setattr(read.store, "owned_alias_addresses", self.owned_alias_addresses)

    def install_cause_read(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """`install`, and the bisect's cause read (`bisect_causes`) on this world: the
        relation registry whose derived rule names it skips, and every replica reading the
        link tables."""
        from server.code.app import bisect_causes

        self.install(monkeypatch)
        monkeypatch.setattr(bisect_causes, "load_relations", self.load_relations)
        monkeypatch.setattr(bisect_causes, "fleet_at_cached", _every_replica)

    # --- a read -------------------------------------------------------------------------

    def seed_row(self, uri: str, *, ns: str = "pub") -> DocumentRow:
        head = self.heads[(ns, uri)]
        return DocumentRow(
            org=ORG,
            namespace=ns,
            source_uri=uri,
            doc_id="d-" + uri,
            title=head.title,
            content="text",
            tags=list(head.tags),
            version=1,
            ingested_at=AT,
            revision=head.revision,
            source_class=head.source_class,
            actor=head.actor,
            superseded_at=AT if head.deleted else None,
        )

    async def get(
        self,
        uri: str,
        *,
        ns: str = "pub",
        stored: str | None = None,
        room: Any = None,
        **links: Any,
    ) -> dict[str, Any]:
        """The graph `knowledge.get` addressed to `ns` answers for `uri` with `links`, of
        the row stored in `stored` (`ns` itself unless named: a labelled item's is its
        target's shadow), cut to `room`, dumped as on the wire, with the unread count
        beside it."""
        inp = KnowledgeGetInput(org=ORG, namespace=ns, source_uri=uri, links=links)
        row = self.seed_row(uri, ns=stored or ns)
        walk = await item_links_read.read_links(inp, row, call={})
        return _dumped(walk, room)

    async def get_many(
        self,
        items: Sequence[str | tuple[str, str]],
        *,
        ns: str = "pub",
        room: Any = None,
        **links: Any,
    ) -> dict[str, Any]:
        """The graph `knowledge.get` answers for `items` (an address, or a namespace and
        an address) with `links`, as `get` does."""
        named = [(ns, i) if isinstance(i, str) else i for i in items]
        inp = KnowledgeGetInput(
            org=ORG,
            namespace=ns,
            items=[{"namespace": n, "source_uri": u} for n, u in named],
            links=links,
        )
        readable = [(n, u) for n, u in named if n == ns or n in self.reach]
        walk = await item_links_read.read_item_links(inp, readable, call={}, records={})
        return _dumped(walk, room)

    async def call(self, arguments: Mapping[str, Any], *, room: Any = None) -> dict[str, Any]:
        """The graph a `next` call answers."""
        links = arguments["links"]
        if "items" in arguments:
            items = [(i["namespace"], i["source_uri"]) for i in arguments["items"]]
            return await self.get_many(items, ns=arguments["namespace"], room=room, **links)
        return await self.get(
            arguments["source_uri"], ns=arguments["namespace"], room=room, **links
        )

    async def follow(
        self, uri: str, *, ns: str = "pub", room: Any = None, **links: Any
    ) -> list[dict[str, Any]]:
        """Every page of a links read: the first, then each `next` until none. Fails once
        the pages pass `FOLLOW_MAX` instead of looping."""
        pages = [await self.get(uri, ns=ns, room=room, **links)]
        while (nxt := next_call(pages[-1])) is not None:
            assert len(pages) < FOLLOW_MAX, "the pages of a links read never end"
            pages.append(await self.call(nxt["arguments"], room=room))
        return pages


def _dumped(walk: item_links_read.LinkWalk, room: Any = None) -> dict[str, Any]:
    dumped = item_links_read.answer_graph(walk, room).model_dump(mode="json")
    dumped["_applied"] = [a.model_dump(exclude_none=True) for a in walk.applied]
    dumped["_unread"] = walk.skipped
    return dumped


def _naive(at: datetime) -> datetime:
    """`at` as the rows hold a time: naive, in UTC."""
    return at.astimezone(UTC).replace(tzinfo=None) if at.tzinfo else at


def _holds(r: EndRow, at: datetime | None) -> bool:
    """Whether the link holds at `at` (None: at any time); the epoch is an open end."""
    if at is None:
        return True
    when = _naive(at)
    return (r.valid_from == EPOCH or r.valid_from <= when) and (
        r.valid_to == EPOCH or r.valid_to > when
    )


def next_call(graph: Mapping[str, Any]) -> dict[str, Any] | None:
    """The `next` of a graph's cut or of its first node's, if any."""
    cut = graph.get("cut") or (graph["nodes"][0].get("cut") if graph["nodes"] else None)
    return cut["next"] if cut else None


def _row_key(r: EndRow | RowPosition) -> tuple[Any, ...]:
    direction = DIRECTION_CODE[r.direction] if isinstance(r.direction, str) else r.direction
    return (r.relation, direction, r.other_key, r.namespace, r.owner_uri, r.asserter)
