"""Checked list families, bounded selection and a final permission barrier."""

from __future__ import annotations

import heapq
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any

from server.core import pg, request_work
from server.core.ch import sequential_reads, set_query_tag
from server.core.datetimes import to_naive_utc_second
from server.core.diagnostics import private_work
from server.knowledge.api.models_knowledge import KnowledgeListInput
from server.knowledge.app.source_access import Admitted, ReadPlan
from server.knowledge.app.source_corpus import LostCorpus
from server.knowledge.app.source_list_proofs import ListProofs
from server.knowledge.domain import list_order
from server.knowledge.domain.date_range import date_range
from server.knowledge.domain.document_access import public_tags, source_id
from server.knowledge.domain.list_order import Position
from server.knowledge.store import document_parses
from server.knowledge.store import source_documents as store
from server.observability import degradations

if TYPE_CHECKING:
    from server.knowledge.store.documents import DocumentListRow

type Family = tuple[str, str]
# The reads of the mirror's stream a page makes at most: the first, and the reads again
# from the same place for the copies the sources drop (`select`). Each reads the whole
# stream, and the last picks up to eight times the page's copies, each of which its
# source may be asked about.
READS_MAX = 4  # not a setting: a bound on one page's stream reads and source asks
# Whether a copy served at (namespace, source_uri) is kept: `knowledge.list protected`'s
# rule for a copy, which only a protected prefix covers.
type Covered = Callable[[str, str], bool]


@dataclass(frozen=True)
class Listing:
    rows: list[DocumentListRow]
    proofs: ListProofs
    # Where the mirror was read down to when its rechecks left the page short after its
    # last read (`select`): the list's page serves no row below it, and its next page
    # starts after the page's last row, or there when the page holds none.
    stop: Position | None = None


def _family(item: Admitted) -> Family:
    return item.namespace, item.candidate["source_uri"].rsplit("#", 1)[0]


def _stored(item: Admitted) -> tuple[str, str]:
    """The copy's own address, where its parse record is."""
    return item.candidate["namespace"], item.candidate["source_uri"]


def _position(item: Admitted, order: str = "ingested") -> Position:
    """The copy's place in a list in `order`, under the address it is served at."""
    return list_order.position(order, item.document, *_family(item))


def _preference(item: Admitted) -> tuple[Position, str, str]:
    """The order an address picks its copy by, in either list order: the last written
    first."""
    return _position(item), *_stored(item)


def _same(before: Admitted, after: Admitted) -> bool:
    return (
        before.namespace == after.namespace
        and (before.candidate["namespace"], before.candidate["source_uri"])
        == (after.candidate["namespace"], after.candidate["source_uri"])
        and all(
            before.document[k] == after.document[k] for k in ("version", "revision", "ingested_at")
        )
        and before.serving == after.serving
    )


def _matches(item: Admitted, input: KnowledgeListInput, cursor: Position | None) -> bool:
    if cursor and _position(item, input.order) >= (to_naive_utc_second(cursor[0]), *cursor[1:]):
        return False
    uri = _family(item)[1]
    prefixes = [prefix for prefix in input.uri_prefix if prefix]
    if prefixes and not any(uri.startswith(prefix) for prefix in prefixes):
        return False
    if input.uri_contains and input.uri_contains.casefold() not in uri.casefold():
        return False
    dated = date_range(input.since, input.until)
    if dated is not None and not dated.holds(item.document["dated_at"]):
        return False
    served = public_tags(item.document["tags"])
    if not set(served).isdisjoint(tag for tag in input.tags_none if tag):
        return False
    asked = {tag.lower() for tag in input.tags if tag}
    tags = {tag.lower() for tag in served}
    return not asked or (asked <= tags if input.tags_every else bool(asked & tags))


# A place an address may be listed at: the copy it would serve there, and the copies its
# address prefers, each of which must be dropped for it to serve that copy (`_Selection`).
type Place = tuple[Admitted, tuple[Admitted, ...]]


@dataclass
class _Selection:
    """One pass of the mirror's stream: the first `size` places after `cursor`. An address
    serves its last written copy its source admits, so each of its copies is a place it
    may be listed at, with the copies ahead of it, down to the first copy the plan keeps
    with no ask (`ReadPlan.serves_unasked`). Each place is held with whether that copy
    ends its address's places with other copies behind it."""

    plan: ReadPlan
    input: KnowledgeListInput
    cursor: Position | None
    sources: dict[tuple[str, str], str]
    size: int
    source_id: str | None = None
    covered: Covered | None = None
    heap: list[tuple[Position, int, Admitted, tuple[Admitted, ...], bool]] = field(
        default_factory=list
    )
    pending: list[tuple[Admitted, tuple[Admitted, ...], bool]] = field(default_factory=list)
    family: Family | None = None
    copies: list[Admitted] = field(default_factory=list)
    previous: tuple[str, ...] = ()

    @property
    def contested(self) -> set[Family]:
        """The families whose last place is a copy the plan keeps with no ask and other
        copies behind it: when a recheck drops that copy after all, a next pass serves the
        next (`select`)."""
        return {_family(item) for *_, item, _, rival in self.heap if rival}

    async def place(self) -> None:
        """Stage the places of the family read last: each copy, the preferred first, with
        the copies ahead of it, until a copy the plan keeps with no ask. A copy above the
        cursor is staged at no place, but stays ahead of the copies behind it: while its
        source admits it, the address is listed above the cursor, not below it."""
        copies, self.copies = self.copies, []
        try:
            ranked = sorted(copies, key=_preference, reverse=True)
            for depth, item in enumerate(ranked):
                last = self.plan.serves_unasked(item)
                await self.stage(item, tuple(ranked[:depth]), last and depth + 1 < len(ranked))
                if last:
                    return
        except Exception:  # noqa: BLE001 — invalid admitted metadata is a conditional leg failure
            self.plan.failed = True

    async def stage(self, item: Admitted, ahead: tuple[Admitted, ...], rival: bool) -> None:
        try:
            if _matches(item, self.input, self.cursor) and self._covers(item):
                self.pending.append((item, ahead, rival))
        except Exception:  # noqa: BLE001 — invalid admitted metadata is a conditional leg failure
            self.plan.failed = True
        if len(self.pending) == 64:
            await self.flush()

    def _covers(self, item: Admitted) -> bool:
        return self.covered is None or self.covered(*_family(item))

    async def flush(self) -> None:
        batch, self.pending = self.pending, []
        if not batch or self.plan.failed or self.plan.unread:
            return
        try:
            held = {_stored(item): (ahead, rival) for item, ahead, rival in batch}
            matching = await self._matching_property_filter([item for item, _, _ in batch])
            shadows = (
                await store.ordinary_families(
                    self.plan.org,
                    [_family(item) for item in matching],
                    include_superseded=self.input.include_superseded,
                )
                if self.source_id is None
                else set()
            )
            for item in matching:
                if _family(item) not in shadows:
                    ahead, rival = held[_stored(item)]
                    # Two places of an address at one position sort the preferred first.
                    position = _position(item, self.input.order)
                    heapq.heappush(self.heap, (position, -len(ahead), item, ahead, rival))
                    if len(self.heap) > self.size:
                        heapq.heappop(self.heap)
        except Exception:  # noqa: BLE001 — a failed property or shadow read invalidates the mirror leg
            self.plan.failed = True

    async def _matching_property_filter(self, batch: list[Admitted]) -> list[Admitted]:
        """The copies of `batch` whose current parse holds every `property_equals` pair."""
        wanted = self.input.property_equals
        if not wanted:
            return batch
        heads = {
            _stored(item): (item.document["content_sha256"], int(item.document["version"]))
            for item in batch
        }
        held = (await document_parses.page_parses(self.plan.org, heads, warnings=False)).properties
        return [item for item in batch if wanted.items() <= held.get(_stored(item), {}).items()]

    async def take(self, batch: list[dict[str, Any]]) -> None:
        admitted = {}
        if not self.plan.failed and not self.plan.unread:
            try:
                # A copy search and listing leave out is never staged; a fetch by address
                # still serves it. A copy no source can answer a recheck for, or one its
                # source dropped on an earlier pass, is settled before an address's places
                # are staged, as a fetch confirms before it does; the sources of the copies
                # picked are asked once the stream is closed (`select`).
                checked = await self.plan.check(batch, live=False)
                selected = await self.plan.settle([p for p in checked if self.plan.discoverable(p)])
                wanted = {(row["namespace"], row["source_uri"]) for row in batch}
                for proof in selected:
                    key = (proof.candidate["namespace"], proof.candidate["source_uri"])
                    if key not in wanted or key in admitted:
                        raise ValueError("unexpected list admission identity")
                    admitted[key] = proof
            except Exception:  # noqa: BLE001 — candidate checks cannot change unconditional discovery
                self.plan.failed = True
        for row in batch:
            namespace, uri = row["namespace"], row["source_uri"]
            base, _separator, source = uri.rpartition("#")
            family = (self.sources.get((namespace, source), ""), base)
            position = (*family, namespace, uri)
            if (
                not family[0]
                or not base
                or family != (row["public_namespace"], row["public_uri"])
                or position <= self.previous
            ):
                raise ValueError("invalid list discovery family order")
            self.previous = position
            if family != self.family:
                await self.place()
                self.family = family
            item = admitted.get((namespace, uri))
            try:
                if item is not None and _family(item) != family:
                    self.plan.failed = True
                elif item is not None:
                    self.copies.append(item)
            except Exception:  # noqa: BLE001 — invalid admitted metadata cannot affect unread status
                self.plan.failed = True

    async def read(self, coarse: list[str] | None) -> list[Place]:
        """The first `size` places after `cursor`, in the list's order, from one pass of
        the stream; none when the pass fails, which fails the plan."""
        # Set on every pass: each batch's check tags the task `knowledge.mirror.check`.
        set_query_tag("knowledge.mirror.select")
        try:
            async with store.list_candidates(
                self.plan.org, self.sources, coarse, self.plan.discovery_tags()
            ) as stream:
                batch = []
                async for row in stream:
                    batch.append(row)
                    if len(batch) == 64:
                        await self.take(batch)
                        batch = []
                if batch:
                    await self.take(batch)
            await self.place()
            await self.flush()
        except Exception:  # noqa: BLE001 — fixed metadata discovery failure discloses no partial list
            degradations.partial("knowledge", "mirror_unread")
            self.plan.failed = self.plan.unread = True
            request_work.mark_mirrored()
        if self.plan.failed or self.plan.unread:
            return []
        return [(item, ahead) for _, _, item, ahead, _ in sorted(self.heap, reverse=True)]


async def _served(plan: ReadPlan, places: list[Place]) -> tuple[list[Admitted], set[Family]]:
    """The copies `places` serves, in their order, and the families a copy ahead of one of
    its places serves. A place serves its copy when its copy is kept and every copy ahead
    of it is dropped; the copies ahead are asked about first, so no copy behind one its
    source admits is asked about."""
    ahead = {_stored(copy): copy for _, copies in places for copy in copies}
    admitted = (
        {_stored(copy) for copy in await plan.confirm(list(ahead.values()))} if ahead else set()
    )
    served_ahead = {
        _family(item) for item, copies in places if admitted & {_stored(c) for c in copies}
    }
    standing = [item for item, copies in places if not admitted & {_stored(c) for c in copies}]
    return await plan.confirm(standing), served_ahead


async def select(
    plan: ReadPlan,
    input: KnowledgeListInput,
    cursor: Position | None,
    *,
    namespaces: list[str],
    source_id: str | None = None,
    covered: Covered | None = None,
) -> tuple[list[Admitted], Position | None]:
    """Select metadata families, and the position the mirror was read down to when the
    page ends short of copies it did not read; a source inspection selects only its own
    copies, and `covered`, when given, keeps a copy by its served address. The copies
    picked are confirmed once the pass's stream is closed (`ReadPlan.confirm`), with the
    copies their addresses prefer (`_Selection`): an address is placed by and served from
    the copy its sources admit, as a fetch serves it. When that leaves a full pass short,
    or a copy the plan kept with no ask is dropped after all, another pass from the same
    place leaves the dropped copies out. Each pass picks the places kept and twice as many
    others as the pass before lost, until the page and the copy past it are kept, a pass
    reads every copy below the place, or `READS_MAX` passes were made. So a dropped copy
    shortens no page and places no page's end, but for a page the last pass leaves short
    with copies below it unread: the position is where that pass stopped."""
    sources = {
        key: original for key, original in plan.discovery_sources.items() if original in namespaces
    }
    if source_id is not None:
        sources = {key: value for key, value in sources.items() if key[1] == source_id}
    if not sources:
        return [], None
    coarse = None if pg.enabled() else plan.discovery_keys()
    # The page and the copy past it, which tells whether a next page exists.
    want = size = input.limit + 1
    for _ in range(READS_MAX):
        selection = _Selection(
            plan, input, cursor, sources, size, source_id=source_id, covered=covered
        )
        places = await selection.read(coarse)
        kept, served_ahead = await _served(plan, places)
        if plan.failed or plan.unread:
            return [], None
        picked = {_family(item) for item, _ in places}
        lost = picked - served_ahead - {_family(item) for item in kept}
        full = len(places) == size
        if not lost & selection.contested and (len(kept) >= want or not full):
            return kept[:want], None
        size = 2 * size - len(kept)
    # Still short after the last pass: a full one left copies below it unread, so the page
    # serves nothing below where it stopped.
    short = full and len(kept) < want
    return kept[:want], (_position(places[-1][0], input.order) if short else None)


async def renew(plan: ReadPlan, items: list[Admitted]) -> list[Admitted] | None:
    set_query_tag("knowledge.mirror.renew")
    refreshed = []
    for start in range(0, len(items), 64):
        batch = items[start : start + 64]
        current = await plan.check([item.candidate for item in batch])
        by_key = {
            (item.candidate["namespace"], item.candidate["source_uri"]): item for item in current
        }
        if plan.failed or plan.unread or len(current) != len(batch) or len(by_key) != len(batch):
            return None
        for item in batch:
            now = by_key.get((item.candidate["namespace"], item.candidate["source_uri"]))
            if now is None or not _same(item, now):
                return None
            refreshed.append(now)
    # As `take` stages them: current, and shown by search and listing.
    shown = all(plan.current(item) and plan.discoverable(item) for item in refreshed)
    return refreshed if shown else None


async def finish(
    plan: ReadPlan,
    input: KnowledgeListInput,
    items: list[Admitted],
    *,
    source_id: str | None = None,
) -> list[Admitted] | None:
    """Refresh selected copies after all projection and catalog-shadow reads."""
    set_query_tag("knowledge.mirror.list_proof")
    if plan.failed or plan.unread:
        return None
    if source_id is None:
        for start in range(0, len(items), 64):
            if await store.ordinary_families(
                plan.org,
                [_family(item) for item in items[start : start + 64]],
                include_superseded=input.include_superseded,
            ):
                return None
    return await renew(plan, items)


async def _materialize(plan: ReadPlan, items: list[Admitted], input: KnowledgeListInput) -> Listing:
    # served: hidden_text.served
    out = []
    for item in items:
        fresh = await renew(plan, [item])
        if fresh is None:
            raise LostCorpus()
        item = fresh[0]
        namespace, uri = item.candidate["namespace"], item.candidate["source_uri"]
        version, revision = int(item.document["version"]), int(item.document["revision"])
        row = await store.list_projection(plan.org, namespace, uri, version, revision)
        if row is None or (
            row["org"],
            row["namespace"],
            row["source_uri"],
            row["version"],
            row["revision"],
            row["ingested_at"],
            row["superseded_at"],
        ) != (plan.org, namespace, uri, version, revision, item.document["ingested_at"], None):
            raise LostCorpus()
        row["chunk_count"] = await store.list_chunk_count(plan.org, namespace, uri, revision)
        out.append(row)
    proofs = ListProofs(plan, input.include_superseded, tuple(items))
    await proofs.check()
    return Listing([_public(row, item) for row, item in zip(out, items, strict=True)], proofs)


def _public(row: dict[str, Any], item: Admitted) -> DocumentListRow:
    return {
        "namespace": item.namespace,
        "source_uri": _family(item)[1],
        "title": row["title"] or "",
        "source_class": row["source_class"],
        "description": row.get("description") or "",
        "tags": public_tags(row["tags"]),
        "ingested_at": row["ingested_at"],
        # The date the selection placed the copy by, so the merge places it the same.
        "dated_at": item.document["dated_at"],
        "superseded_at": None,
        "chunk_count": int(row["chunk_count"]),
        "blob_path": row.get("blob_path") or "",
        "blob_size": int(row.get("blob_size") or 0),
        "blob_content_type": row.get("blob_content_type") or "",
        "original_filename": row.get("original_filename") or "",
        "content_preview": row.get("content_preview") or "",
        "hidden_json": row.get("hidden_json") or "",  # `list_entries` cuts the preview
        "hidden_checked": int(row.get("hidden_checked") or 0),
        "hidden_visible": list(row.get("hidden_visible") or []),
        "hidden_visible_by": row.get("hidden_visible_by") or "",
        "hidden_reviewed": list(row.get("hidden_reviewed") or []),
        "ingested_format": "",  # a copy reads as text no extraction checks
        # Its stored revision and format: a transcript's topic is read from its map there.
        "stored_format": row.get("ingested_format") or "",
        "revision": int(item.document["revision"]),
        "source_link": row.get("source_link") or "",
        "source_modified_at": row.get("source_modified_at") or "",
        "version": int(item.document["version"]),
        "content_sha256": item.document["content_sha256"] or "",
        # What decides where the copy's text is changed (`text_owner`): the served address
        # names no source, so a source's copy is told by the sync's actor and its name.
        "actor": row.get("actor") or "",
        "format": row.get("format") or "",
        "ingestion_id": row.get("ingestion_id") or "",
        "source_name": row.get("source_name") or "",
        "repo_path": row.get("repo_path") or "",
        "code_doc_meta": "",  # a copy's text is fixed at its source, never redrafted
        "stored_at": (item.candidate["namespace"], item.candidate["source_uri"]),
        "source_id": source_id(item.candidate["source_uri"], row["tags"]),
        # A mirrored copy stores no protection of its own.
        "protected_by": "",
        "protected_at": None,
    }


async def collect(
    plan: ReadPlan,
    input: KnowledgeListInput,
    *,
    namespaces: list[str],
    cursor: Position | None,
    covered: Covered | None = None,
) -> Listing:
    """Return at most limit+1 complete admitted families, or an empty mirror leg."""
    set_query_tag("knowledge.mirror.list")
    with private_work(), sequential_reads():
        items, stop = await select(plan, input, cursor, namespaces=namespaces, covered=covered)
        if not items or plan.failed or plan.unread:
            return Listing([], ListProofs(plan, input.include_superseded, ()), stop)
        try:
            return replace(await _materialize(plan, items, input), stop=stop)
        except LostCorpus:
            pass
        except Exception:  # noqa: BLE001 — selected fields, counts and final proofs fail closed together
            plan.failed = True
        return Listing([], ListProofs(plan, input.include_superseded, ()))
