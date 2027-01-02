"""A person erasure's derived rows (docs/architecture/speaker-erasure.md, "Derived rows"):
the documents, memories and shadow rows built from the person's items, found only through
the provenance they record (`derived_rows`), never by their text or a run's reads.

**Preview.** Each page of a namespace block hands its listed items to the block's
`PreviewFinder`, which finds the rows built from them and judges each one's current text
against the person's words in those of its sources the page read (`basis_of`): a memory's
stored JSON decoded, and every stored version of a row its writer deleted, whose text is
judged and never shown. So does each page of the person's copies behind one of the block's
mirror lines: the documents whose `derived_from` names one
(`PreviewFinder.mirrored_documents`), and the shadow rows whose label set carries one,
found once a block (`PreviewFinder.mirrored_items`, then `mirrored_shadows`). A copy
counts as a listed item, since a confirmation that includes its line erases it (the
preview cannot know which lines a request will include). Once every block has ended,
`finish_blocks` drops the person's own listed documents, their copies behind a mirror
line in reach and the decisions wherever found, merges a row several blocks found, and
writes every row found to the preview record (`preview_derived`) with the items it
records as its sources, whatever its state: `listed`, `past_cap`, `hidden` (in the
erasure's reach, where the caller may not read it: a namespace it does not administer, or
a shadow row whose label it cannot read), `outside` the erasure's reach, `per_item`
(stored in a mirror, with a label that carries items, or built from one of the person's
copies behind a mirror line, and not admitted by the request's per-item check: in no
figure but its mirror line's) or `kept` (no basis on its sources, neither quoting the
person's words there nor naming them now). A document linked to a mirror whose copies the
search read only up to its bound, other than to a copy it matched, is per-item by that
mirror with no address (`_past_bound`). A `per_item` row covers no added row of its key
(`speaker_added`), nor does one whose basis rests on copies (`FROM_COPIES`), which a
confirmation that leaves their lines keeps, or a `mirrored` one an earlier build recorded
(`MIRRORED`). The extractor's decisions are their own kind and never a derived row here.

**Confirmation** (`speaker.derived`, after `speaker.decisions`). Each recorded row is
judged against the person's words in those of its sources the confirmation erases (a
listed item under the labels it erases there, or one of their copies behind a mirror line
its request includes), as the preview recorded them and as they read now, never another
item of the person's, a left-out one, a label the narrowing left or a copy behind a line
the request leaves: a row whose sources are only such items is kept. A row is erased with
every version while its current text quotes them, or names them with
`include_naming_decisions`, and a row its writer deleted while any stored version does; a
kept row's earlier versions that meet the same test are scrubbed. Each decision is
recorded (`derived` items) before any write, and the writes are applied from the record,
so a resume or a replay repeats them. An erase names the head it was judged on and acts
only on that head and the versions below it: a row a write superseded since is judged
again. A row outside the erasure's reach that meets the test is counted and left, recorded
with the hashes of the person's words it holds (`speaker_outside`); the rows earlier
erasures left that this reach holds are judged the same way against the runs they recorded
too, and marked once the step's writes are done. A held document is left for its hold: a
wait row (`speaker_derived` with the judged revision, or `speaker_derived_scrub` with the
revisions to delete) that the release leg runs here. A per-item row is judged and erased
as any other, and counted only on its mirror line (`LINE_COUNT`).
"""

from __future__ import annotations

import dataclasses
import logging
from collections import defaultdict
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Collection,
    Iterable,
    Mapping,
    Sequence,
)
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final, cast

from server.auth import namespace_labels
from server.core import label_scope, pg
from server.core.ch import decision_reads
from server.core.error_summary import error_summary
from server.core.label_scope import RETIRED_ITEM, ItemRef
from server.core.logging_config import log_value
from server.core.naming import is_mirror_name, is_shadow, target_of
from server.erasure.api.models_speaker import SpeakerDerivedRow
from server.erasure.app import hold_waits, speaker_outside
from server.erasure.app import speaker_saga as saga
from server.erasure.app.speaker_saga import Source
from server.erasure.domain import per_item_rows, scopes
from server.erasure.domain import speaker_match as sm
from server.erasure.domain.held_scope import (
    DERIVED_ERASE,
    DERIVED_SCRUB,
    REVISION_KEY,
    named_revisions,
)
from server.erasure.domain.person_hash import Needles
from server.erasure.domain.speaker_match import Basis, DerivedKind
from server.erasure.store import derived_rows, outside_rows, speaker_items
from server.erasure.store import hold_waits as waits_store
from server.erasure.store.derived_rows import MemoryHead
from server.erasure.store.speaker_items import Item, dumps, key_text, loads
from server.knowledge.app import legal_holds
from server.knowledge.app import speaker_documents as docs
from server.knowledge.domain.legal_holds import HeldSet
from server.knowledge.domain.speaker_text import SPEAKER_ERASURE_ACTOR
from server.memory.app import derived_erasure, graph_holders
from server.memory.app import labels as label_state
from server.memory.domain.lineage import MemoryKey
from server.memory.domain.sensitivity import reads_high

if TYPE_CHECKING:
    from server.core.content_directory import Entry

log = logging.getLogger(__name__)

LISTED_MAX: Final = 500  # not a setting: derived rows listed of each kind, as decisions
SUMMARY_CHARS: Final = 200  # not a setting: wire contract of a listed row's summary
# not a setting: the start of a text read for a high shape before its summary is cut from
# it, so no shape that reaches into the summary is cut through
HIGH_SCAN_CHARS: Final = 4_096
# not a setting: recorded rows one judgement or apply takes, and found rows one per-item
# check of a preview takes
BATCH: Final = 200
# not a setting: how many times one run judges a row again while writes keep superseding
# the head judged; a later run takes it up again
REJUDGE_TRIES: Final = 3
ITEM: Final = "derived"  # the saga's item kind of each judged row
# The census key of the documents on content shards the step still ends a version of.
SHARD_RESIDUE: Final = "derived:content.heads"
# The key a judged document's value sets true when it was judged on its content shard's
# copy, main holding no row of it: the step ends it on the shard alone (`_apply_shards`).
SHARD_MARK: Final = "on_shard"
# The key a recorded or judged row's value sets true when the row is per-item, whatever
# its state, beside its mirror line (`LINE`, '' for none).
PER_ITEM_MARK: Final = "per_item"
LINE: Final = "line"
# The state of a recorded row the request's per-item check hides, in no figure but its
# mirror line's: one value of `state`, not the mark above, though it reads the same.
HIDDEN_PER_ITEM: Final = "per_item"
# The state of a recorded row its preview judged on the words of the person's copies
# behind a mirror line, built only from those copies and with no basis recorded in a
# listed item, so no per-item check ran for it: a record a build before
# PERSON_PER_ITEM_MIGRATION wrote may hold one, which a confirmation judges as any row
# built from copies. This build's preview judges a copy as a listed item and records no
# row in this state.
MIRRORED: Final = "mirrored"
# The key a recorded row's value sets true when its basis rests on the person's copies
# behind a mirror line (`_Found.from_copies`), whatever its state: a confirmation that
# leaves their lines keeps it, so it covers no added row of its key (`speaker_added`).
FROM_COPIES: Final = "from_copies"
# The states of a recorded row that covers no added row of its key, which reads then as a
# key the preview never recorded: the requester learns nothing of a row the per-item check
# hides, and a row built only from copies (`mirrored`, whose basis rests on copies as that
# of a row marked FROM_COPIES does) leaves the requester's added row to be erased whatever
# lines the confirmation includes.
NOT_COVERING: Final = (HIDDEN_PER_ITEM, MIRRORED)
# On a done erase wait row: its document was revised during the hold, so the release
# deleted only the revisions up to the one judged and the receipt counts it nowhere.
KEPT_KEY: Final = "kept"
# On a wait row of a per-item document: this prefix and its mirror line ('' for none).
# The receipt neither names it nor counts its release in a derived figure; the release
# counts on its line alone.
PER_ITEM_KEY: Final = "per_item:"
# A saga count of the per-item rows erased, scrubbed or left outside on one mirror line:
# this prefix and the mirror's code.
LINE_COUNT: Final = "mirror_derived:"


def _path(sources: Collection[Source]) -> str:
    """How a row links to the person's items: the relation and the first item it names
    outside a mirror. A copy's address is no part of it: only a requester whom the copy's
    list admits may learn it exists."""
    first = min((uri for ns, uri in sources if not is_mirror_name(ns)), default="")
    return f"derived_from {first}" if first else "derived_from"


def _summary(texts: Sequence[str], *, withheld: bool = False) -> str:
    """The start of a row's first text with words, or nothing for a row whose text the
    preview withholds (labelled high, or deleted by its writer: its stored versions are
    judged, never shown) or a text holding a high shape (`sensitivity.reads_high`, the
    rule for copied text): a preview is no audited read of the row."""
    if withheld:
        return ""
    text = next((t for t in texts if t.strip()), "")
    return "" if reads_high(text[:HIGH_SCAN_CHARS]) else text[:SUMMARY_CHARS]


async def _heads_now(org: str, heads: Iterable[MemoryHead]) -> list[MemoryHead]:
    """`heads` (ClickHouse's) as the memory authority holds them: under Postgres, each
    key's head there, which ClickHouse may not hold yet."""
    heads = list(heads)
    now = await derived_erasure.authority_heads(org, [h.key for h in heads])
    out: list[MemoryHead] = []
    for h in heads:
        n = now.get(h.key)
        out.append(
            h
            if n is None
            else dataclasses.replace(
                h,
                memory_id=n.memory_id,
                version=n.version,
                value=n.value,
                label_set_id=n.label_set_id,
                gone=n.tombstoned or n.redacted,
                tombstoned=n.tombstoned,
                sensitivity=n.sensitivity,
            )
        )
    return out


# ============================================================
# The preview
# ============================================================


@dataclass
class _Found:
    """A derived row the blocks found, merged across their pages and blocks."""

    kind: DerivedKind
    namespace: str  # as stored: a shadow row's shadow
    address: str  # a document's address, a memory's key
    memory_id: str
    identity: MemoryKey | None
    label_set_id: int
    summary: str
    # it quotes the person's words in one of its sources: a listed item, or one of their
    # copies behind a mirror line, which a confirmation that includes the line erases
    quoting: bool = False
    # it quotes their words in a listed item: a basis whatever lines a confirmation includes
    quoting_listed: bool = False
    naming: bool = False
    sources: set[Source] = field(default_factory=set)
    # The items whose lists decide who sees it (`per_item_rows.row_items`): none unless
    # it is per-item.
    per_item: tuple[ItemRef, ...] = ()

    @property
    def from_copies(self) -> bool:
        """Whether its basis rests on the person's copies behind a mirror line, which only
        a confirmation that includes their lines erases: every source is one, or it quotes
        their words in one and in none of its listed items. A name of theirs holds on a
        listed item whatever lines the confirmation includes. A row with no recorded source
        rests on no copy."""
        only_copies = bool(self.sources) and not self.has_listed_source
        return (self.quoting and not self.quoting_listed) or only_copies

    @property
    def has_listed_source(self) -> bool:
        """Whether one of its sources is a listed item, outside a mirror."""
        return any(not is_mirror_name(ns) for ns, _uri in self.sources)

    @property
    def basis(self) -> Basis | None:
        """Why the confirmation that erases its sources erases it, if it does."""
        return "quotes" if self.quoting else "names" if self.naming else None

    def merge(self, other: _Found) -> None:
        self.quoting |= other.quoting
        self.quoting_listed |= other.quoting_listed
        self.naming |= other.naming
        self.sources |= other.sources


@dataclass
class BlockRows:
    """What a block answers and records of its derived rows."""

    listed: list[SpeakerDerivedRow] = field(default_factory=list)
    more: int = 0
    outside: int = 0
    record: list[Item] = field(default_factory=list)
    # mirror code -> the per-item rows the caller may not see counted on its line
    lines: dict[str, int] = field(default_factory=dict)


@dataclass
class PreviewFinder:
    """One namespace block's derived rows as its pages find them, the decisions the block
    found, which are no derived row, and the person's copies behind its mirror lines, which
    are no derived row either."""

    org: str
    namespace: str
    needles: Needles
    found: dict[str, _Found] = field(default_factory=dict)  # record key ->
    decisions: set[MemoryKey] = field(default_factory=set)
    # the person's copies the bounded search from the block's mirror lines matched
    # (`speaker_preview._mirrored`)
    mirrored: set[Source] = field(default_factory=set)
    # one of the person's copies behind a mirror line -> the shadow rows whose label set
    # carries it (`mirrored_items`)
    carriers: dict[Source, set[MemoryKey]] = field(default_factory=dict)
    # The mirrors whose copies of the person the search read only up to its bound: a
    # document linked to one is hidden (`_past_bound`), and the answer says it is cut to a
    # requester who sees the line's count.
    cut: set[str] = field(default_factory=set)
    # Under the Postgres authority, the directory rows of the org's namespaces on content
    # shards, read once a preview: the documents built there from the person's items
    # (`_links`).
    shard_entries: Sequence[Entry] = ()

    async def page(self, runs: Mapping[str, set[tuple[str, ...]]], listed: Iterable[str]) -> None:
        """The rows built from the page's listed items (`listed`), each judged against
        the person's runs of words in those of its sources (`runs`, address -> runs)."""
        uris = sorted(set(listed))
        if not uris:
            return
        hashes = {
            (self.namespace, u): sm.quote_run_hashes(self.org, runs.get(u, set())) for u in uris
        }
        await self._documents(hashes)
        edges = await derived_rows.memory_edges(self.org, uris)
        sources: dict[tuple[str, str], set[Source]] = defaultdict(set)
        for e in edges:
            sources[(e.namespace, e.memory_key)].add((self.namespace, e.item_uri))
        await self._memories(
            await derived_rows.memory_heads(self.org, edges),
            lambda h: sources[(target_of(h.namespace), h.memory_key)],
            hashes,
        )

    async def mirrored_documents(self, mirror: str, hashes: Mapping[str, frozenset[str]]) -> None:
        """The documents built from a page of the person's copies in `mirror`, behind one
        of the block's mirror lines (address -> the keyed runs of their words there): those
        whose `derived_from` names one, each judged against the words in the copies it
        names."""
        items = {(mirror, u): h for u, h in hashes.items()}
        self.mirrored.update(items)
        if items:
            await self._documents(items)

    def documents_in(self, mirrors: Collection[str]) -> set[Source]:
        """The documents found stored in one of `mirrors`, whoever their turn maps name."""
        return {
            (f.namespace, f.address)
            for f in self.found.values()
            if f.kind == "document" and f.namespace in mirrors
        }

    async def mirrored_items(self, items: Collection[Source]) -> list[Source]:
        """The shadow rows whose label set carries one of `items`, the person's copies
        behind the block's mirror lines that name them, each kept with the copies it
        carries (`carriers`): read from their addresses alone, once a block
        (`label_state.sets_carrying`, then `derived_rows.labelled_keys`), so a shadow's
        range is read once however many pages its rows' copies span. Answers the copies
        some row carries, sorted."""
        if not items:
            return []
        carried = await label_state.sets_carrying(self.org, [ItemRef(*i) for i in items])
        if not carried:
            return []
        for key, label_set_id in await derived_rows.labelled_keys(self.org, sorted(carried)):
            for i in carried[(key[0], label_set_id)]:
                self.carriers.setdefault((i.mirror, i.source_uri), set()).add(key)
        return sorted(self.carriers)

    async def mirrored_shadows(self, mirror: str, hashes: Mapping[str, frozenset[str]]) -> None:
        """The shadow rows `mirrored_items` found carrying one of a page of the person's
        copies in `mirror` (address -> the keyed runs of their words there), each judged
        against the words in the page's copies its label carries."""
        items = {(mirror, u): h for u, h in hashes.items()}
        sources: dict[MemoryKey, set[Source]] = defaultdict(set)
        for item in items:
            for key in self.carriers.get(item, ()):
                sources[key].add(item)
        if sources:
            heads = await derived_rows.memory_heads_at(self.org, sorted(sources))
            await self._memories(heads.values(), lambda h: sources[h.key], items)

    def _judge(self, row: _Found, texts: Sequence[str], runs: frozenset[str]) -> bool:
        """`row`'s basis widened by `texts` against `runs`, the person's words in its
        sources, which are a page's listed items or a page's copies, never both; whether
        it quotes those words now."""
        basis = sm.basis_of(self.org, texts, runs, self.needles)
        row.naming |= basis == "names"
        if basis == "quotes":
            row.quoting = True
            row.quoting_listed |= row.has_listed_source
        return row.quoting

    async def _documents(self, hashes: Mapping[Source, frozenset[str]]) -> None:
        """The documents whose `derived_from` names one of the items of `hashes`, the
        person's listed items or their copies behind a mirror line, under the Postgres
        authority those on content shards too (`_links`): their heads read a `saga.PAGE` at
        a time (`saga.derived_heads`), a shard's in place of main's where it moved on, each
        judged before the next page's texts are read."""
        by_doc: dict[tuple[str, str], set[Source]] = defaultdict(set)
        for ns, uri, item_ns, item_uri in await _links(
            self.org, sorted(hashes), self.shard_entries
        ):
            by_doc[(ns, uri)].add((item_ns, item_uri))
        by_ns: dict[str, list[str]] = defaultdict(list)
        for ns, uri in by_doc:
            by_ns[ns].append(uri)
        for ns, uris in sorted(by_ns.items()):
            rows: dict[str, tuple[_Found, frozenset[str]]] = {}
            deleted: dict[str, int] = {}  # address -> its head revision, read below it
            on_shard: set[str] = set()
            for i in range(0, len(uris), saga.PAGE):
                main, shard = await saga.derived_heads(self.org, ns, uris[i : i + saga.PAGE])
                on_shard |= set(shard)
                for uri, head in (main | shard).items():
                    row = _Found(
                        kind="document",
                        namespace=ns,
                        address=uri,
                        memory_id="",
                        identity=None,
                        label_set_id=int(head.label_set_id or 0),
                        summary=_summary(
                            [head.title, head.content], withheld=head.superseded_at is not None
                        ),
                        sources=set(by_doc[(ns, uri)]),
                    )
                    runs = saga.runs_of(row.sources, hashes)
                    rows[uri] = row, runs
                    quoting = self._judge(row, [head.title, head.content], runs)
                    if head.superseded_at is not None and not quoting:
                        deleted[uri] = head.revision
            async for found in _revisions_below(self.org, ns, deleted, on_shard):
                for uri, v in found:
                    if self._judge(rows[uri][0], v.texts, rows[uri][1]):
                        deleted.pop(uri, None)
            for uri, (row, _runs) in rows.items():
                self._take(derived_rows.document_key(ns, uri), row)

    async def _memories(
        self,
        found: Iterable[MemoryHead],
        sources_of: Callable[[MemoryHead], Iterable[Source]],
        hashes: Mapping[Source, frozenset[str]],
    ) -> None:
        """The memory and shadow rows of `found` (their heads), each built from the items
        `sources_of` names: listed items, or copies behind a mirror line."""
        heads = await _heads_now(self.org, found)
        rows: dict[MemoryKey, tuple[_Found, frozenset[str]]] = {}
        gone: set[MemoryKey] = set()  # judged on every stored version
        for h in heads:
            text = graph_holders.as_text(h.value)
            row = _Found(
                kind="shadow" if is_shadow(h.namespace) else "memory",
                namespace=h.namespace,
                address=h.memory_key,
                memory_id=h.memory_id,
                identity=h.key,
                label_set_id=h.label_set_id,
                # A credential's `"key": value` pair reads high in the stored JSON alone.
                summary=_summary(
                    [text],
                    withheld=h.gone
                    or h.sensitivity == "high"
                    or reads_high(h.value[:HIGH_SCAN_CHARS]),
                ),
                sources=set(sources_of(h)),
            )
            rows[h.key] = row, saga.runs_of(row.sources, hashes)
            if h.gone:
                gone.add(h.key)
            else:
                self._judge(row, [text], rows[h.key][1])
        async for versions in derived_rows.stored_versions(self.org, gone):
            for key, v in versions:
                text = graph_holders.as_text(v.value)
                if self._judge(rows[key][0], [text], rows[key][1]):
                    gone.discard(key)
        for key, (row, _runs) in rows.items():
            self._take(derived_rows.memory_key_text(row.kind, key), row)

    def _take(self, key: str, row: _Found) -> None:
        found = self.found.get(key)
        if found is None:
            self.found[key] = row
        else:
            found.merge(row)


async def _links(
    org: str, items: Sequence[Source], entries: Sequence[Entry]
) -> list[tuple[str, str, str, str]]:
    """(namespace, address, item namespace, item address) of every document built from one
    of `items` (`derived_rows.documents_from`), and of every one on the content shards of
    the namespaces of `entries`, which only the Postgres authority has
    (`content_speaker.documents_from`)."""
    found = [
        (link.namespace, link.source_uri, link.item_namespace, link.item_uri)
        for link in await derived_rows.documents_from(org, items)
    ]
    if not entries or not items:
        return found
    from server.knowledge.app import content_speaker  # Postgres mode only

    return sorted({*found, *await content_speaker.documents_from(org, items, entries)})


async def _revisions_below(
    org: str, ns: str, below: dict[str, int], on_shard: Collection[str]
) -> AsyncIterator[list[tuple[str, derived_rows.Version]]]:
    """`derived_rows.revisions_below` of the addresses of `below` main holds, then those of
    `on_shard`, read on its content shard (`content_speaker.revisions_below`). An address
    the caller drops from `below` between pages is read no further."""
    main = {u: r for u, r in below.items() if u not in on_shard}
    async for page in derived_rows.revisions_below(org, ns, main):
        yield page
        for uri in [u for u in main if u not in below]:
            del main[uri]
    shard = {u: r for u, r in below.items() if u in on_shard}
    if not shard:
        return
    from server.knowledge.app import content_speaker  # Postgres mode only

    entries = await content_speaker.placed(org, [ns])
    if not entries:  # dropped since its heads were read
        return
    async for found in content_speaker.revisions_below(entries[0], shard):
        yield [(uri, derived_rows.Version(rev, texts)) for uri, rev, texts in found]
        for uri in [u for u in shard if u not in below]:
            del shard[uri]


def _labelled(f: _Found) -> bool:
    """Whether `f` is a shadow row with a label outside a mirror: one whose label set may
    carry items."""
    return (
        is_shadow(f.namespace)
        and bool(f.label_set_id)
        and not is_mirror_name(target_of(f.namespace))
    )


async def _label_sets(
    org: str, rows: Sequence[_Found]
) -> dict[tuple[str, int], namespace_labels.ShadowSet]:
    """(shadow, label set id) -> the label set of each labelled row of `rows`. This
    process's copy of a shadow's sets may predate a set another replica added since, so
    the shadows a row's set is missing from are read again, once, without the copy. Label
    sets that cannot be read answer none, as a read serves no shadow row then."""
    wanted = {(f.namespace, f.label_set_id) for f in rows if _labelled(f)}
    if not wanted:
        return {}

    async def read(shadows: Iterable[str]) -> dict[tuple[str, int], namespace_labels.ShadowSet]:
        held = await namespace_labels.shadow_sets(org, sorted(shadows))
        return {(shadow, s.label_set_id): s for shadow, of in held.items() for s in of.sets}

    try:
        found = await read({shadow for shadow, _id in wanted})
        if missed := {shadow for shadow, i in wanted if (shadow, i) not in found}:
            for shadow in missed:
                namespace_labels.drop_shadow_sets(org, shadow)
            found |= await read(missed)
    except Exception as e:  # noqa: BLE001 — unread label sets hide their rows, never the preview
        log.warning("label sets of org %s unread: %s", log_value(org), error_summary(e))
        return {}
    return found


async def _set_per_item(org: str, rows: Sequence[_Found]) -> None:
    """Set the items of each of `rows` that is per-item (`_Found.per_item`), a page of rows
    (`BATCH`) at a time: one load of the page's item sets, within the item rows the request
    may load (`namespace_labels.load_item_sets`, the bound its label scope reads share). A
    row stored in a mirror has its mirror; any other row has the person's copies behind a
    mirror line among its sources, and a shadow row whose label set carries an item set
    has that set's items too. A set that loads short or holds the retired marker, one not
    loaded (past the bound, or unread), and a label set not found carry the retired
    marker: no list admits them, so the row is hidden."""
    sets = await _label_sets(org, rows)
    for start in range(0, len(rows), BATCH):
        page = rows[start : start + BATCH]
        of_page = {k: sets[k] for f in page if (k := (f.namespace, f.label_set_id)) in sets}
        loaded = await namespace_labels.load_item_sets(org, list(of_page.values()))
        for f in page:
            items = per_item_rows.copies(f.sources)
            if _labelled(f):
                s = sets.get((f.namespace, f.label_set_id))
                if s is None:
                    items += (RETIRED_ITEM,)
                elif s.item_set_id:
                    items += loaded.get(s.item_set_id, (RETIRED_ITEM,))
            if per_item_rows.is_per_item(f.namespace, items):
                f.per_item = per_item_rows.row_items(f.namespace, items)


async def _per_item_admitted(org: str, rows: Sequence[_Found]) -> frozenset[ItemRef]:
    """The items (`_set_per_item`) of those of `rows` with a basis that the request's
    per-item check admits: one check of a page of rows' (`BATCH`) distinct items, none
    under a `none` ceiling, where no item is checked."""
    if not label_scope.lets_in_per_item():
        return frozenset()
    admitted: set[ItemRef] = set()
    for start in range(0, len(rows), BATCH):
        page = rows[start : start + BATCH]
        wanted = per_item_rows.distinct_items(f.per_item for f in page if f.basis is not None)
        if wanted:
            admitted |= await namespace_labels.items_admitted(org, wanted)
    return frozenset(admitted)


async def _past_bound(org: str, finders: Sequence[PreviewFinder], rows: Iterable[_Found]) -> None:
    """Each document of `rows` stored outside a mirror whose `derived_from` link names a
    document of a mirror the search read only up to its bound (`PreviewFinder.cut`) that
    the search did not match: it may be built from a copy of the person's past the bound,
    so that mirror with no address joins its sources, an item no list admits
    (`per_item_rows.admitted`). The row is hidden and counted on the mirror's line, and
    the export leaves it out. One read of the documents' links into those mirrors."""
    cut = sorted(set().union(*(f.cut for f in finders)))
    found = {
        (f.namespace, f.address): f
        for f in rows
        if f.kind == "document" and not is_mirror_name(f.namespace)
    }
    if not cut or not found:
        return
    matched = set().union(*(f.mirrored for f in finders))
    for link in await derived_rows.links_into(org, sorted(found), cut):
        if (link.item_namespace, link.item_uri) not in matched:
            found[(link.namespace, link.source_uri)].sources.add((link.item_namespace, ""))


async def finish_blocks(
    org: str,
    finders: Sequence[PreviewFinder],
    own: Collection[Source],
    *,
    in_reach: Callable[[str], bool],
    may_admin: Callable[[str], Awaitable[bool]],
    mirror_codes: Collection[str] = (),
) -> dict[str, BlockRows]:
    """Every block's derived rows, once every block has ended, by block namespace. A
    document that is one of the person's listed items in any block is rewritten, never
    erased as derived, one of their copies behind a mirror line in reach (a document there
    that ties them by an email or an id) goes with its line, and a decision any block found
    is left to the decision step: all are dropped. `own` holds the listed documents and the
    copies found as derived rows, and the copies each block's search from its lines matched
    (`PreviewFinder.mirrored`) join them. A document linked past a search's bound is
    per-item by its mirror (`_past_bound`). A row several blocks found is judged on all
    their sources, listed and counted in the first of them by namespace, and recorded in
    each, so a confirmation that leaves one of their namespaces out still judges it. A row's
    basis counts the person's copies behind a mirror line among its sources as listed items,
    since a confirmation that includes their line erases them; one with no basis is `kept`,
    in no figure. A per-item row (`_set_per_item`) with a basis that the request's per-item
    check does not admit (`_per_item_admitted`, a page of rows at a time; one stored in a
    mirror never is) is `per_item`: in no figure of a block, counted only on the mirror line
    `line_of` picks of `mirror_codes` (those of the lines in reach), and on none when none
    holds its items. Any other row with a basis is `outside` when its namespace, a shadow
    row's target, is outside the erasure's reach (`in_reach`, the widest the request may
    carry, as `_in_reach` reads the request's), `hidden` (counted in `more`) where the
    caller may not read it, and listed up to LISTED_MAX of each kind a block, the rest
    `past_cap`. Every row is recorded with its basis, which the export serves, every
    per-item row with its line, and one whose basis rests on copies (`_Found.from_copies`)
    with FROM_COPIES, which covers no added row of its key."""
    decisions = set().union(*(f.decisions for f in finders))
    own = set(own).union(*(f.mirrored for f in finders))
    merged: dict[str, _Found] = {}
    blocks_of: dict[str, list[str]] = defaultdict(list)  # record key -> block namespaces
    for finder in sorted(finders, key=lambda f: f.namespace):
        for key, f in finder.found.items():
            if f.identity in decisions or (
                f.kind == "document" and (f.namespace, f.address) in own
            ):
                continue
            blocks_of[key].append(finder.namespace)
            if key in merged:
                merged[key].merge(f)
            else:
                merged[key] = dataclasses.replace(f, sources=set(f.sources))
    await _past_bound(org, finders, merged.values())
    ordered = sorted(merged.items())
    rows = [f for _key, f in ordered]
    await _set_per_item(org, rows)
    checked = await _per_item_admitted(org, rows)
    codes = sorted(mirror_codes)
    labels = speaker_outside.ReadableLabels(org)
    out = {f.namespace: BlockRows() for f in finders}
    per_kind: dict[tuple[str, str], int] = defaultdict(int)
    for key, f in ordered:
        first = out[blocks_of[key][0]]
        target = target_of(f.namespace)
        reach = in_reach(target)
        basis = f.basis
        line = per_item_rows.line_of(f.per_item, codes)
        if basis is None:
            state = "kept"
        elif f.per_item and not per_item_rows.admitted(f.per_item, checked):
            state = HIDDEN_PER_ITEM
            if line:
                first.lines[line] = first.lines.get(line, 0) + 1
        elif not reach:
            state = "outside"
            first.outside += 1
        elif not await may_admin(target) or (
            is_shadow(f.namespace) and not await labels.reads(target, f.label_set_id)
        ):
            state = "hidden"
            first.more += 1
        elif per_kind[(blocks_of[key][0], f.kind)] < LISTED_MAX:
            state = "listed"
            per_kind[(blocks_of[key][0], f.kind)] += 1
            first.listed.append(
                SpeakerDerivedRow(
                    kind=f.kind,
                    namespace=target,
                    key=f.address,
                    memory_id=f.memory_id,
                    basis=basis,
                    path=_path(f.sources),
                    summary=f.summary,
                )
            )
        else:
            state = "past_cap"
            first.more += 1
        value = _recorded(f, state, reach, line)
        for ns in blocks_of[key]:
            out[ns].record.append((speaker_items.PREVIEW_DERIVED, ns, key, value))
    return out


def _recorded(f: _Found, state: str, reach: bool, line: str) -> str:
    """The preview record's value of a found row in `state`: its kind, basis, reach, the
    namespace that stores it, its sources and path, a per-item row's mark and `line`, and
    FROM_COPIES when its basis rests on copies."""
    recorded: dict[str, Any] = {
        "kind": f.kind,
        "basis": f.basis or "",
        "state": state,
        "reach": reach,
        "namespace": f.namespace,
        "sources": sorted(f.sources),
        "path": _path(f.sources),
    }
    if f.per_item:
        recorded |= {PER_ITEM_MARK: True, LINE: line}
    if f.from_copies:
        recorded[FROM_COPIES] = True
    return dumps(recorded)


# ============================================================
# The rollout gate
# ============================================================


async def holds_derived(org: str, scope: scopes.SpeakerScope) -> bool:
    """Whether the preview record of `scope` holds a derived row other than a decision, in
    any state, in any of its namespaces: one statement. A kept or outside row counts too:
    the step scrubs a kept row's earlier versions and counts an outside one. A decision
    statement: a short answer lets a replica without the step run the saga."""
    with decision_reads():
        return await speaker_items.preview_holds(
            org, scope.preview_id, speaker_items.PREVIEW_DERIVED, scope.namespaces, sm.DERIVED_KINDS
        )


async def holds_per_item(org: str, scope: scopes.SpeakerScope) -> bool:
    """Whether the preview record of `scope` holds a per-item derived row, in any state, in
    any of its namespaces, or a copy of the person's behind one of the mirror lines it
    includes (`MIRROR_STATE`), which a build before PERSON_PER_ITEM_MIGRATION never takes
    as a source of the rows built from it: two statements at most. A copy behind a line
    the request leaves is no source on either build. Decision statements, as
    `holds_derived`."""
    with decision_reads():
        return await speaker_items.preview_holds(
            org,
            scope.preview_id,
            speaker_items.PREVIEW_DERIVED,
            scope.namespaces,
            sm.DERIVED_KINDS,
            flag=PER_ITEM_MARK,
        ) or await speaker_items.preview_holds_copies(org, scope.preview_id, scope.included_mirrors)


# ============================================================
# speaker.derived
# ============================================================


@dataclass
class _Pending:
    """A derived row to judge: one the preview recorded, with the items it records as its
    sources, or one an earlier erasure left outside its reach and recorded (`held`), with
    the hashes of the person's words it recorded the row with (`runs`); a row may be both.
    Whether it is per-item, and the mirror line it counts on ('' for none)."""

    kind: DerivedKind
    namespace: str
    key: str
    sources: set[Source]
    held: bool = False
    runs: frozenset[str] = frozenset()
    per_item: bool = False
    line: str = ""

    def marks(self) -> dict[str, Any]:
        """What a judged value of the row records of it being per-item: nothing unless
        it is."""
        return {PER_ITEM_MARK: True, LINE: self.line} if self.per_item else {}


def _marked(
    kind: DerivedKind,
    ns: str,
    key: str,
    v: Mapping[str, Any],
    *,
    held: bool = False,
    runs: frozenset[str] = frozenset(),
) -> _Pending:
    """A row as a recorded value (`v`) names it, per-item or not, judged against `runs`
    (`held`: an earlier erasure recorded them). A row stored in a mirror is per-item
    whatever its flag, as in `_held`: a build before the flag records none."""
    sources = {(str(n), str(u)) for n, u in v.get("sources") or ()}
    per_item = bool(v.get(PER_ITEM_MARK)) or is_mirror_name(target_of(ns))
    line = str(v.get(LINE) or "") if per_item else ""
    return _Pending(kind, ns, key, sources, held, runs, per_item=per_item, line=line)


def _pending(rows: Iterable[Item]) -> dict[str, list[_Pending]]:
    """A page of the preview record's derived rows, by the namespace that stores each;
    the decisions left out."""
    out: dict[str, list[_Pending]] = defaultdict(list)
    for _k, _ns, key, value in rows:
        v = loads(value)
        kind = str(v.get("kind") or "")
        if kind not in sm.DERIVED_KINDS:
            continue
        stored = str(v.get("namespace") or "")
        out[stored].append(_marked(kind, stored, key, v))
    return out


async def _held(run: saga.SpeakerRun) -> dict[tuple[str, str], _Pending]:
    """(stored namespace, record key) -> each derived row earlier erasures left of the
    person that this confirmation's reach holds, with the runs every one of them recorded,
    and per-item with its mirror line when recorded so: each recorded as judged as it is
    read (`speaker_outside.held`). A row stored in a mirror is per-item whatever its flag:
    a build before the flag records it with 0 and no line."""
    out: dict[tuple[str, str], _Pending] = {}
    async for page in speaker_outside.held(run, sm.DERIVED_KINDS):
        for r in page:
            stored = derived_rows.parse_key(r.row_key)[1][0]
            kind = cast(DerivedKind, r.kind)
            p = out.setdefault((stored, r.row_key), _Pending(kind, stored, r.row_key, set()))
            p.held, p.runs = True, p.runs | frozenset(r.runs_sha256)
            p.per_item |= r.per_item or is_mirror_name(target_of(stored))
            p.line = p.line or r.mirror_line
    return out


def _in_reach(run: saga.SpeakerRun, namespace: str) -> bool:
    """Whether the erasure reaches a derived row of `namespace`, a shadow row in its
    target's: as a decision's reach, which the preview reads as `finish_blocks` does."""
    return scopes.in_reach(run.scope, target_of(namespace))


async def step(run: saga.SpeakerRun) -> int:
    """`speaker.derived`: each derived row the preview recorded, and each one earlier
    erasures left that its reach holds, judged and its decision recorded (not under
    replay: a recompute cannot see purged rows), then every recorded decision applied,
    held documents left to their holds, the cached answers of each namespace it changed
    dropped, and the rows of earlier erasures it judged marked; the counts read from the
    record. Under replay, the rows it left outside its reach are written again from its
    items. Answers the rows erased. SpeakerPurgeIncomplete, once every other row is
    applied and the cached answers dropped, while a row waits for a later run: one still
    being rewritten after it was judged again REJUDGE_TRIES times, or a document its purge
    left. Decision statements: a short read keeps a row that quotes the person, or counts
    it erased with a version left."""
    with decision_reads():
        if run.replay:
            await speaker_outside.restore(run, sm.DERIVED_KINDS)
        else:
            await _judge(run)
            await speaker_outside.note_recorded(run, STEP, sm.DERIVED_KINDS)
        namespaces, waiting = await _apply(run)
        namespaces |= await _apply_shards(run)
        await saga.drop_answer_caches(run.org, namespaces)
        if waiting:
            raise saga.SpeakerPurgeIncomplete(
                f"{waiting} derived rows wait for a later run: a purge left them, or a"
                " write superseded them at each judgement"
            )
        await speaker_outside.mark(run, sm.DERIVED_KINDS)
        counts, reached = await _counts(run)
    if not run.replay:
        run.counts.update(counts)
    speaker_outside.note_reached(run, reached)
    await run.save()
    return sum(n for k, n in counts.items() if k.startswith("derived_erased_"))


async def _judge(run: saga.SpeakerRun) -> None:
    """Each recorded row not judged yet, a page of the record at a time in each of the
    scope's namespaces: a row several blocks recorded is judged at its first, and one an
    earlier erasure left is judged with it on the runs that erasure recorded too. Then the
    rows earlier erasures left that the preview did not record, BATCH at a time."""
    test = speaker_outside.basis_test(run)
    held = await _held(run)
    for ns in run.scope.namespaces:
        async for rows in run.recorded(speaker_items.PREVIEW_DERIVED, ns, limit=BATCH):
            todo: dict[str, list[_Pending]] = {}
            for stored, pending in sorted(_pending(rows).items()):
                for p in pending:
                    if (h := held.pop((stored, p.key), None)) is not None:
                        p.held, p.runs = True, h.runs
                        p.per_item, p.line = p.per_item or h.per_item, p.line or h.line
                done = await run.values(ITEM, stored, [p.key for p in pending])
                todo[stored] = [p for p in pending if p.key not in done]
            await _judge_page(run, todo, test)
    by_ns: dict[str, list[_Pending]] = defaultdict(list)
    for (stored, _key), p in sorted(held.items()):
        by_ns[stored].append(p)
    for stored, left in by_ns.items():
        for i in range(0, len(left), BATCH):
            page = left[i : i + BATCH]
            done = await run.values(ITEM, stored, [p.key for p in page])
            await _judge_page(run, {stored: [p for p in page if p.key not in done]}, test)


async def _judge_page(
    run: saga.SpeakerRun, todo: Mapping[str, Sequence[_Pending]], test: speaker_outside.Test
) -> None:
    """One page's rows not judged yet, by the namespace that stores each, judged and their
    decisions recorded, the page's sources read once. The rows a namespace leaves outside
    the reach are recorded first (`speaker_outside.record`): a resume judges the rows its
    items hold again."""
    todo = {stored: rows for stored, rows in todo.items() if rows}
    if not todo:
        return
    sources = saga.Runs(run)
    await sources.load(s for rows in todo.values() for p in rows for s in p.sources)
    for stored, rows in todo.items():
        items, left = await _judged(run, stored, rows, sources, test)
        await speaker_outside.record(run, left)
        await run.record(items)


def _runs(p: _Pending, sources: saga.Runs) -> frozenset[str] | None:
    """The hashes a row is judged against: the runs of its sources the request erases,
    and those an earlier erasure recorded with it. None when it has neither an erased
    source nor such a record: the row is kept."""
    erased = sources.erased(p.sources)
    return sources.of(erased) | p.runs if erased or p.held else None


async def _judged(
    run: saga.SpeakerRun,
    ns: str,
    rows: Sequence[_Pending],
    sources: saga.Runs,
    test: speaker_outside.Test,
) -> tuple[list[Item], list[outside_rows.Left]]:
    """The decision on each row of one stored namespace, as items: `erase` (with the head
    it was judged on and its sources, so a row a write supersedes is judged again),
    `scrub` (with what goes), `keep`, `outside`, `gone` (no row stored) or `decision`; and
    the rows left `outside`, each with the hashes of the person's words it holds and its
    label set. A row its writer deleted is judged on every stored version: erased whole
    when one meets the test, as the delete left them restorable, else kept. A row an
    earlier erasure recorded is judged even with no runs: one it found only naming the
    person. The stored versions and revisions the page's rows are judged on are read
    together."""
    judge = _Judge(run, ns, _in_reach(run, ns), test, {p.key: _runs(p, sources) for p in rows})
    values = {
        **await judge.documents([p for p in rows if p.kind == "document"]),
        **await judge.memories([p for p in rows if p.kind != "document"]),
    }
    return [(ITEM, ns, p.key, dumps(values[p.key] | p.marks())) for p in rows], judge.left


@dataclass(slots=True)
class _Judge:
    """The judgement of one page's rows of one stored namespace: whether the erasure
    reaches it, the test, the runs each row (by record key) is judged against, and the
    rows it leaves outside the reach."""

    run: saga.SpeakerRun
    ns: str
    reach: bool
    test: speaker_outside.Test
    runs: Mapping[str, frozenset[str] | None]
    left: list[outside_rows.Left] = field(default_factory=list)

    def erase(
        self, p: _Pending, texts: Sequence[str], label_set_id: int, **head: int
    ) -> dict[str, Any]:
        """A row in reach erased, with the head it was judged on and its sources (and the
        runs an earlier erasure recorded with it, `outside_runs`), against which a write
        since is judged again; else `outside` the reach, and left with the hashes of the
        person's words in `texts`, those that met the test, and its label set."""
        runs = self.runs[p.key] or frozenset()
        if not self.reach:
            basis = self.test(texts, runs) or "names"
            matched = sm.matched_hashes(self.run.org, texts, runs)
            key = (target_of(self.ns), p.key, p.kind)
            self.left.append(
                outside_rows.Left(
                    *key, basis, matched, label_set_id, per_item=p.per_item, mirror_line=p.line
                )
            )
            return {"action": "outside"}
        value: dict[str, Any] = {"action": "erase", **head, "sources": sorted(p.sources)}
        if p.held:
            value["outside_runs"] = sorted(p.runs)
        return value

    def quotes(self, p: _Pending, texts: Sequence[str]) -> bool:
        return self.test(texts, self.runs[p.key] or frozenset()) is not None

    async def documents(self, rows: Sequence[_Pending]) -> dict[str, dict[str, Any]]:
        """Each document's decision, by record key (`_documents`). Under the Postgres
        authority one in reach whose content shard's head moved on from main's is judged
        again on the shard's copy, that decision recorded beside main's
        (`saga.SHARD_COPY`) for the shard's writes."""
        out, moved = await self._documents(rows, shard_only=False)
        if moved and self.reach:
            apart = [p for p in rows if out[p.key].get("uri") in moved]
            for key, value in (await self._documents(apart, shard_only=True))[0].items():
                out[key][saga.SHARD_COPY] = value
        return out

    async def _heads(
        self, uris: Sequence[str], *, shard_only: bool
    ) -> tuple[dict[str, docs.DocumentRow], set[str], set[str]]:
        """The heads a page of `_documents` judges, those of them read on a content shard,
        and the documents whose shard head moved on from main's: main's, and a shard's of
        one main holds no head of; with `shard_only` a shard's alone."""
        if shard_only:
            read = await saga.shard_heads(self.run.org, self.ns, uris)
            return read, set(read), set()
        main, copies = await saga.derived_heads(self.run.org, self.ns, uris)
        return copies | main, set(copies) - set(main), set(copies) & set(main)

    async def _documents(
        self, rows: Sequence[_Pending], *, shard_only: bool
    ) -> tuple[dict[str, dict[str, Any]], set[str]]:
        """Each document's decision, by record key, judged on main's copy and on a content
        shard's for one main holds no head of, or with `shard_only` on the shard's copy
        alone; and the documents whose shard head moved on from main's. One of the
        person's own listed documents is kept: the rewrite takes their words from it. A
        deleted one is judged on its revisions too, and a kept one in reach loses those
        that meet the test. The heads are read and judged `saga.PAGE` at a time; of one the
        revisions below decide, only its revision, label set and whether it is deleted are
        kept."""
        run, ns = self.run, self.ns
        by_uri = _by_address(rows)
        wanted = sorted(by_uri)
        own = (
            set(await run.values(speaker_items.PREVIEW_DOC, ns, wanted))
            if ns in run.scope.namespaces and wanted
            else set()
        )
        out: dict[str, dict[str, Any]] = {}
        below: dict[str, _Pending] = {}  # judged on the revisions below its head
        heads: dict[str, tuple[int, int]] = {}  # its head's revision and label set
        deleted: set[str] = set()
        on_shard: set[str] = set()  # read on a content shard: its step ends it there alone
        moved: set[str] = set()  # main's copy judged here, the shard's apart
        for i in range(0, len(wanted), saga.PAGE):
            chunk = wanted[i : i + saga.PAGE]
            read, shard, apart = await self._heads(chunk, shard_only=shard_only)
            moved |= apart
            on_shard |= shard
            for uri, p in ((u, p) for u in chunk for p in by_uri[u]):
                head = read.get(uri)
                value = out[p.key] = _document_value(uri, on_shard=uri in shard)
                if head is None:
                    value["action"] = "gone"
                elif self.runs[p.key] is None or uri in own:
                    value["action"] = "keep"
                elif self.quotes(p, texts := [head.title, head.content]):
                    value |= self.erase(p, texts, head.label_set_id, revision=head.revision)
                elif head.superseded_at is not None or self.reach:
                    below[uri], heads[uri] = p, (head.revision, head.label_set_id)
                    if head.superseded_at is not None:
                        deleted.add(uri)
                else:
                    value["action"] = "keep"
        pending = {u: heads[u][0] for u in below}
        named: dict[str, list[int]] = defaultdict(list)
        quoting: dict[str, Sequence[str]] = {}  # a deleted one's first quoting revision
        async for page in _revisions_below(run.org, ns, pending, on_shard):
            for uri, v in page:
                if uri in pending and self.quotes(below[uri], v.texts):
                    named[uri].append(v.revision)
                    if uri in deleted:  # one quoting revision decides it
                        quoting[uri] = v.texts
                        del pending[uri]
        kept = {u: rs for u, rs in named.items() if u not in deleted and u not in on_shard}
        plan = await docs.revision_plan(run.org, ns, kept)  # no read when none is kept
        # A shard's versions hold no rows of main's to name: its scrub ends them by revision.
        revisions = _by_uri(plan.pairs) | {
            u: sorted(rs) for u, rs in named.items() if u in on_shard and u not in deleted
        }
        versions, parses = _by_uri(plan.vpairs), _by_uri(plan.ppairs)
        for uri, p in below.items():
            value = out[p.key]
            revision, label_set_id = heads[uri]
            if uri in deleted:
                value |= (
                    self.erase(p, quoting[uri], label_set_id, revision=revision)
                    if uri in quoting
                    else {"action": "keep"}
                )
            elif uri in revisions:
                value |= {
                    "action": "scrub",
                    "revisions": revisions[uri],
                    "versions": versions.get(uri, []),
                    "parses": parses.get(uri, []),
                }
            else:
                value["action"] = "keep"
        return out, moved

    async def memories(self, rows: Sequence[_Pending]) -> dict[str, dict[str, Any]]:
        """Each memory's or shadow row's decision, by record key, judged on its value
        decoded. A decision `speaker.decisions` purges is left to it. A deleted one is
        judged on every stored version, and a kept one in reach loses the versions below
        its head that meet the test."""
        run, ns = self.run, self.ns
        keys = {p.key: cast(MemoryKey, derived_rows.parse_key(p.key)[1]) for p in rows}
        decisions = set(await run.values("decision", ns, [key_text(k) for k in keys.values()]))
        heads = {
            h.key: h
            for h in await _heads_now(
                run.org, (await derived_rows.memory_heads_at(run.org, list(keys.values()))).values()
            )
        }
        out: dict[str, dict[str, Any]] = {}
        below: dict[MemoryKey, _Pending] = {}  # judged on its stored versions
        for p in rows:
            key = keys[p.key]
            head = heads.get(key)
            value = out[p.key] = {"kind": p.kind}
            if key_text(key) in decisions:
                value["action"] = "decision"
            elif head is None:
                value["action"] = "gone"
            elif self.runs[p.key] is None:
                value["action"] = "keep"
            elif not head.gone and self.quotes(p, texts := [graph_holders.as_text(head.value)]):
                value |= self.erase(p, texts, head.label_set_id, head=head.version)
            elif head.gone or self.reach:
                below[key] = p
            else:
                value["action"] = "keep"
        gone = {k for k in below if heads[k].gone}
        pending = set(below)
        named: dict[MemoryKey, list[list[Any]]] = defaultdict(list)
        quoting: dict[MemoryKey, list[str]] = {}  # a deleted one's first quoting version
        async for page in derived_rows.stored_versions(run.org, pending):
            for key, v in page:
                if key not in pending or (key not in gone and v.version >= heads[key].version):
                    continue
                if self.quotes(below[key], texts := [graph_holders.as_text(v.value)]):
                    named[key].append([v.memory_id, v.version])
                    if key in gone:  # one quoting version decides it
                        quoting[key] = texts
                        pending.discard(key)
        for key, p in below.items():
            head = heads[key]
            if key in gone:
                out[p.key] |= (
                    self.erase(p, quoting[key], head.label_set_id, head=head.version)
                    if key in quoting
                    else {"action": "keep"}
                )
            else:
                out[p.key] |= {"action": "scrub" if named[key] else "keep", "versions": named[key]}
        return out


def _document_value(uri: str, *, on_shard: bool) -> dict[str, Any]:
    """A document's judged value before its decision, marked when it is judged on its
    content shard's copy (`SHARD_MARK`)."""
    value: dict[str, Any] = {"kind": "document", "uri": uri}
    if on_shard:
        value[SHARD_MARK] = True
    return value


def _by_uri(pairs: Iterable[tuple[str, int]]) -> dict[str, list[int]]:
    out: dict[str, list[int]] = defaultdict(list)
    for uri, n in pairs:
        out[uri].append(int(n))
    return out


async def _apply(run: saga.SpeakerRun) -> tuple[set[str], int]:
    """Every recorded decision applied, a page of items at a time, held documents waited
    for: idempotent, so a resume or a replay applies them again. Answers the namespaces
    whose documents or memories it erased or scrubbed, and the number of rows that wait
    for a later run (`_apply_judged`), the rest of the record applied first."""
    touched: set[str] = set()
    waiting = 0
    async for rows in run.recorded(ITEM, None, limit=BATCH):
        by_ns: dict[str, list[tuple[str, dict[str, Any]]]] = defaultdict(list)
        for _k, ns, key, value in rows:
            by_ns[ns].append((key, loads(value)))
        for ns, items in sorted(by_ns.items()):
            changed, left = await _apply_judged(run, ns, items)
            if changed:
                touched.add(target_of(ns))
            waiting += left
    return touched, waiting


async def _apply_judged(
    run: saga.SpeakerRun, ns: str, items: Sequence[tuple[str, dict[str, Any]]]
) -> tuple[bool, int]:
    """`items` applied; each erased row a write superseded since its judgement judged
    again against the same sources and its new decision applied, REJUDGE_TRIES times at
    most in a run. Answers whether it erased or scrubbed a row, and the number of rows
    that wait for a later run: documents a purge left, and rows whose last judgement
    still asks for a write."""
    changed, left = False, 0
    for _ in range(REJUDGE_TRIES):
        applied, moved, purge_left = await _apply_namespace(run, ns, items)
        changed |= applied
        left += purge_left
        if not moved:
            return changed, left
        items = await _rejudge(run, ns, moved)
    return changed, left + sum(1 for _k, v in items if v.get("action") in ("erase", "scrub"))


async def _rejudge(
    run: saga.SpeakerRun, ns: str, moved: Sequence[tuple[str, dict[str, Any]]]
) -> list[tuple[str, dict[str, Any]]]:
    """The rows of `moved` judged again as stored now, against the sources their erase
    named and the runs an earlier erasure recorded with them, and the new decisions
    recorded before any write. A row in reach stays in it: none is left outside."""
    pending = [
        _marked(
            cast(DerivedKind, v["kind"]),
            ns,
            key,
            v,
            held="outside_runs" in v,
            runs=frozenset(str(h) for h in v.get("outside_runs") or ()),
        )
        for key, v in moved
    ]
    sources = saga.Runs(run)
    await sources.load(s for p in pending for s in p.sources)
    items, _left = await _judged(run, ns, pending, sources, speaker_outside.basis_test(run))
    await run.record(items)
    return [(key, loads(value)) for _k, _ns, key, value in items]


async def _apply_namespace(
    run: saga.SpeakerRun, ns: str, items: Sequence[tuple[str, dict[str, Any]]]
) -> tuple[bool, list[tuple[str, dict[str, Any]]], int]:
    """`items` of one stored namespace applied, and for a shadow the turns the captures of
    its erased rows stored beside them deleted, all of them at once
    (`derived_erasure.purge_turns`). Answers whether it erased or scrubbed a row, the
    erased rows whose judged head a write superseded, left untouched, and the number of
    documents a purge left."""
    reason = f"person erasure {run.erasure_id}"
    erase_docs = [
        (k, v) for k, v in items if v.get("kind") == "document" and v.get("action") == "erase"
    ]
    scrub_docs = [
        (k, v) for k, v in items if v.get("kind") == "document" and v.get("action") == "scrub"
    ]
    changed, moved, left = await _apply_documents(run, ns, erase_docs, scrub_docs)
    erased: list[tuple[MemoryKey, int]] = []
    for key, v in items:
        if v.get("kind") == "document" or v.get("action") not in ("erase", "scrub"):
            continue
        if v["action"] == "erase":
            end = await _erase_memory(run, ns, key, v, reason)
            if end is None:
                moved.append((key, v))
                continue
            erased.append(end)
        else:
            await derived_erasure.redact(
                run.org,
                [(str(m), int(n)) for m, n in v.get("versions") or ()],
                reason=reason,
                redacted_by=SPEAKER_ERASURE_ACTOR,
            )
        changed = True
    if erased and is_shadow(ns):
        await derived_erasure.purge_turns(run.org, erased)
    return changed, moved, left


async def _erase_memory(
    run: saga.SpeakerRun, ns: str, key: str, v: dict[str, Any], reason: str
) -> tuple[MemoryKey, int] | None:
    """One erased memory: the version that ends the head it was judged on, recorded
    (`through`) once written, then every version up to it redacted, oldest first, so a
    version's redaction scrubs its later copies with it. A version above it is a later
    write the erasure never judged. Answers the memory's key and that version; None,
    nothing written, when a write superseded the judged head."""
    mkey = cast(MemoryKey, derived_rows.parse_key(key)[1])
    through = await _end_head(run.org, mkey, int(v["head"]), reason)
    if through is None:
        return None
    if v.get("through") != through:
        v["through"] = through
        await run.record([(ITEM, ns, key, dumps(v))])
    async for page in derived_rows.memory_versions(run.org, mkey):
        await derived_erasure.redact(
            run.org,
            [(x.memory_id, x.version) for x in page if x.version <= through and not x.redacted],
            reason=reason,
            redacted_by=SPEAKER_ERASURE_ACTOR,
        )
        if page[-1].version > through:
            break
    return mkey, through


async def _end_head(org: str, key: MemoryKey, head: int, reason: str) -> int | None:
    """The version that ends the judged head `head` of the memory at `key`: a tombstone
    written exactly over it while it is the live head, the head itself once deleted, or
    the tombstone right above it (an earlier run's, or its writer's delete, which
    carries its text forward). None while a later write superseded it."""
    ended = await derived_erasure.tombstone(org, key, at=head, trace=reason)
    if ended is not None:
        return ended
    above = await derived_rows.version_above(org, key, head)
    return above.version if above is not None and above.tombstoned else None


async def _apply_documents(
    run: saga.SpeakerRun,
    ns: str,
    erase: Sequence[tuple[str, dict[str, Any]]],
    scrub: Sequence[tuple[str, dict[str, Any]]],
) -> tuple[bool, list[tuple[str, dict[str, Any]]], int]:
    """The namespace's erased and scrubbed documents. One a hold covers now gets a wait
    row, then its item is rewritten `held`, so a later run leaves it to the release leg;
    one already `held` is left. The rest are erased whole while their head is the one
    judged, or lose their named revisions. Answers whether any was erased or scrubbed
    (again, on a resume), the erased ones whose head a write moved past the judged
    revision, left untouched, and the number of erased ones a purge left."""
    # One judged on its content shard's copy has no row here.
    erase = [(k, v) for k, v in erase if not v.get(SHARD_MARK)]
    scrub = [(k, v) for k, v in scrub if not v.get(SHARD_MARK)]
    if not (erase or scrub):
        return False, [], 0
    todo = [(k, v) for k, v in (*erase, *scrub) if not v.get("held")]
    uris = sorted({str(v.get("uri") or "") for _k, v in todo} - {""})
    held, on_hold = await legal_holds.held_now(run.org, ns, uris)
    moved: list[tuple[str, dict[str, Any]]] = []
    changed, left = False, 0
    for scope_type, group in (
        (DERIVED_ERASE, erase),
        (DERIVED_SCRUB, scrub),
    ):
        now_held = [(k, v) for k, v in group if not v.get("held") and str(v["uri"]) in on_hold]
        await _wait(run, ns, scope_type, now_held, on_hold)
        await run.record([(ITEM, ns, k, dumps({**v, "held": True})) for k, v in now_held])
        free = [(k, v) for k, v in group if not v.get("held") and str(v["uri"]) not in on_hold]
        if scope_type == DERIVED_ERASE:
            revised, left = await _erase_documents(
                run, ns, {str(v["uri"]): int(v["revision"]) for _k, v in free}, held
            )
            moved += [(k, v) for k, v in free if str(v["uri"]) in revised]
            changed |= len(free) > len(revised)
        else:
            await _purge_revisions(
                run.org,
                ns,
                {str(v["uri"]): [int(r) for r in v.get("revisions") or ()] for _k, v in free},
                erasure_id=run.erasure_id,
            )
            changed |= bool(free)
    return changed, moved, left


def _by_address(rows: Sequence[_Pending]) -> dict[str, list[_Pending]]:
    """Each document address of `rows`' record keys -> its rows."""
    by_uri: dict[str, list[_Pending]] = defaultdict(list)
    for p in rows:
        by_uri[derived_rows.parse_key(p.key)[1][1]].append(p)
    return by_uri


def _shard_picks(rows: Iterable[Item]) -> saga.ShardPicks:
    """What each recorded erase and scrub of a document ends of its copy on a content shard,
    by wait scope: an erase the versions up to the revision judged, a scrub those at the
    revisions it deletes, the head kept. A copy judged apart follows that decision
    (`saga.SHARD_COPY`)."""
    out: saga.ShardPicks = {DERIVED_ERASE: {}, DERIVED_SCRUB: {}}
    for _k, ns, _key, value in rows:
        v = loads(value)
        v = v.get(saga.SHARD_COPY) or v
        uri = str(v.get("uri") or "")
        if v.get("kind") != "document":
            continue
        if v.get("action") == "erase":
            out[DERIVED_ERASE].setdefault(ns, {})[uri] = _through(int(v["revision"]))
        elif v.get("action") == "scrub":
            revisions = frozenset(int(r) for r in v.get("revisions") or ())
            out[DERIVED_SCRUB].setdefault(ns, {})[uri] = _at(revisions)
    return out


def _through(revision: int) -> saga.ShardPick:
    return lambda d: d.ends_through(revision)


def _at(revisions: frozenset[int]) -> saga.ShardPick:
    return lambda d: d.ends_at(revisions)


async def _apply_shards(run: saga.SpeakerRun) -> set[str]:
    """Under the Postgres authority, every recorded erase and scrub of a document done on
    its copy on a content shard (`_shard_picks`), whatever main's copy was judged, and each
    one judged on its shard's copy alone that a hold keeps recorded `held`, as
    `_apply_documents` records main's. The namespaces it changed."""
    if not pg.enabled():
        return set()
    changed: set[str] = set()
    async for rows in run.recorded(ITEM, None, limit=BATCH):
        for scope_type, picks in _shard_picks(rows).items():
            changed |= await saga.end_shard_documents(run, scope_type, picks)
        await _note_shard_held(run, rows)
    return changed


async def _note_shard_held(run: saga.SpeakerRun, rows: Iterable[Item]) -> None:
    """Each erase and scrub of a page judged on a content shard's copy alone (`SHARD_MARK`)
    that a wait of the erasure keeps there, recorded again `held`: the receipt counts it at
    its hold's release (`status_fields`), and the census leaves it to its hold."""
    todo: dict[str, dict[str, tuple[str, dict[str, Any]]]] = defaultdict(dict)
    for _k, ns, key, value in rows:
        v = loads(value)
        if v.get(SHARD_MARK) and not v.get("held") and v.get("action") in ("erase", "scrub"):
            todo[ns][str(v.get("uri") or "")] = (key, v)
    if not todo:
        return
    from server.knowledge.app import content_speaker  # Postgres mode only

    for entry in await content_speaker.placed(run.org, sorted(todo)):
        by_uri = todo[entry.namespace]
        kept = await content_speaker.waited(entry, run.erasure_id, by_uri)
        await run.record(
            [
                (ITEM, entry.namespace, key, dumps({**v, "held": True}))
                for u, (key, v) in sorted(by_uri.items())
                if u in kept
            ]
        )


def _wait_revisions(v: Mapping[str, Any]) -> list[int]:
    """The revisions a document's wait row names: those a kept one's release deletes, or
    the head an erase was judged on, which its release erases only while it is the
    head."""
    if v.get("action") == "scrub":
        return [int(r) for r in v.get("revisions") or ()]
    return [int(v["revision"])]


async def _wait(
    run: saga.SpeakerRun,
    ns: str,
    scope_type: str,
    group: Sequence[tuple[str, dict[str, Any]]],
    on_hold: Mapping[str, tuple[int, ...]],
) -> None:
    """The wait rows of `group`'s documents, each with the holds covering it now and the
    revisions its release reads (`_wait_revisions`); a row already done stays done."""
    if not group:
        return
    uris = [str(v["uri"]) for _k, v in group]
    await hold_waits.record_waits(
        run.org,
        ns,
        run.erasure_id,
        scope_type,
        {u: on_hold[u] for u in uris},
        reference=run.reference,
        decision_keys={
            str(v["uri"]): [
                *(f"{REVISION_KEY}{r}" for r in _wait_revisions(v)),
                *([f"{PER_ITEM_KEY}{v.get(LINE) or ''}"] if v.get(PER_ITEM_MARK) else []),
            ]
            for _k, v in group
        },
    )


async def _erase_documents(
    run: saga.SpeakerRun, ns: str, revisions: Mapping[str, int], held: HeldSet
) -> tuple[set[str], int]:
    """The documents of `revisions` (address -> the revision judged) erased whole while
    that is their head. Answers those a write revised since, left untouched, and the
    number the purge left (its back-pressure), which a later run erases again."""
    revised: set[str] = set()
    left = 0
    for page in saga.pages(sorted(revisions)):
        res, moved = await docs.erase_derived(
            run.org, ns, {u: revisions[u] for u in page}, erasure_id=run.erasure_id, held=held
        )
        left += len(res.left)
        revised.update(moved)
    return revised, left


async def _purge_revisions(
    org: str, ns: str, revisions: Mapping[str, Sequence[int]], *, erasure_id: str
) -> None:
    """The named revisions of each document (address -> revisions) purged, `saga.PAGE`
    documents a call."""
    for page in saga.pages(sorted(u for u, rs in revisions.items() if rs)):
        await docs.purge_revisions(
            org,
            ns,
            {u: revisions[u] for u in page},
            pass_id=erasure_id,
            actor=SPEAKER_ERASURE_ACTOR,
        )


async def _counts(run: saga.SpeakerRun) -> tuple[dict[str, int], set[str]]:
    """The step's counts, read from its record: rows erased and scrubbed by kind (a held
    document is counted erased only at its release, by `status_fields`), and those outside
    the reach; and the namespaces where it erased or scrubbed a row, held ones included. A
    per-item row is in none of them: one erased, scrubbed or left outside is counted on
    its mirror line alone (`LINE_COUNT`), a held document only at its release, and on
    none when it has none."""
    out = dict.fromkeys(sm.DERIVED_COUNT_KEYS, 0)
    reached: set[str] = set()
    async for rows in run.recorded(ITEM, None, limit=BATCH):
        for _k, ns, _key, value in rows:
            v = loads(value)
            action, kind = v.get("action"), str(v.get("kind") or "")
            if v.get(PER_ITEM_MARK):
                line = str(v.get(LINE) or "")
                if line and action in ("erase", "scrub", "outside") and not v.get("held"):
                    out[LINE_COUNT + line] = out.get(LINE_COUNT + line, 0) + 1
                continue
            if action == "outside":
                out["derived_outside_scope"] += 1
            elif action in ("erase", "scrub"):
                reached.add(target_of(ns))
                if not v.get("held"):
                    out[f"derived_{'erased' if action == 'erase' else 'scrubbed'}_{kind}"] += 1
    return out, reached


# ============================================================
# The census
# ============================================================


async def residue(run: saga.SpeakerRun) -> dict[str, int]:
    """What the recorded decisions left, per census key `derived:<table>`, a page of the
    record at a time: an erased memory's versions up to the one that ended its judged
    head still holding text, and the key while that one is no tombstone (a later write is
    not the erasure's), an erased shadow row's turns stored beside it
    (`derived_erasure.turns_left`), a scrubbed one's named versions, an erased document's rows
    (`derived_residue`, by the removal that took it) and a scrubbed one's named
    revisions; under the Postgres authority, an erased or scrubbed memory's rows there
    too (`derived:pg:<table>`), and the documents whose copies on content shards
    `_apply_shards` left (`derived:content.heads`). Held documents are skipped: their hold
    keeps them until its release."""
    out: dict[str, int] = defaultdict(int)
    async for rows in run.recorded(ITEM, None, limit=BATCH):
        erased_docs: dict[str, list[str]] = defaultdict(list)
        scrubbed_docs: dict[str, dict[str, dict[str, Any]]] = defaultdict(dict)
        ends: list[tuple[MemoryKey, int]] = []
        scrubbed: list[tuple[MemoryKey, str, int]] = []
        for _k, ns, key, value in rows:
            v = loads(value)
            action = v.get("action")
            if action not in ("erase", "scrub") or v.get("held"):
                continue
            if v.get("kind") == "document":
                uri = str(v.get("uri") or "")
                if v.get(SHARD_MARK):  # on its content shard alone: `_shard_picks` below
                    continue
                if action == "erase":
                    erased_docs[ns].append(uri)
                else:
                    scrubbed_docs[ns][uri] = v
                continue
            mkey = cast(MemoryKey, derived_rows.parse_key(key)[1])
            if action == "erase":
                # Not ended yet: the judged head itself, which must not be live.
                ends.append((mkey, int(v.get("through") or v.get("head") or 0)))
            else:
                scrubbed += [(mkey, str(m), int(n)) for m, n in v.get("versions") or ()]
        left = await derived_rows.erased_left(run.org, ends)
        out["derived:loom.memory"] += left + await derived_rows.versions_left(run.org, scrubbed)
        turns = await derived_erasure.turns_left(
            run.org, [(k, end) for k, end in ends if is_shadow(k[0])]
        )
        for table, n in turns.items():
            out[f"derived:{table}"] += n
        for table, n in (await derived_erasure.authority_left(run.org, ends, scrubbed)).items():
            out[f"derived:pg:{table}"] += n
        for ns, uris in sorted(erased_docs.items()):
            found = await docs.derived_residue(run.org, ns, uris, erasure_id=run.erasure_id)
            for table, n in found.items():
                out[f"derived:{table.removeprefix('versions:')}"] += n
        if pg.enabled():
            for picks in _shard_picks(rows).values():
                out[SHARD_RESIDUE] += await saga.shard_documents_left(run, picks)
        for ns, by_uri in sorted(scrubbed_docs.items()):
            for page in saga.pages(sorted(by_uri)):
                plan = docs.revision_plan_of(
                    {u: by_uri[u].get("revisions") or () for u in page},
                    {u: by_uri[u].get("versions") or () for u in page},
                    {u: by_uri[u].get("parses") or () for u in page},
                )
                for table, n in (await docs.revision_residue(run.org, ns, plan)).items():
                    out[f"derived:{table}"] += n
    return {k: n for k, n in out.items() if n}


# ============================================================
# The receipt
# ============================================================


STEP: Final = "speaker.derived"


def line_counts(counts: Mapping[str, int]) -> dict[str, int]:
    """mirror code -> the per-item rows a saga's `counts` count on its line, with the
    decisions stored behind it (`speaker_saga.DECISION_LINE`)."""
    out: dict[str, int] = defaultdict(int)
    for k, n in counts.items():
        for prefix in (LINE_COUNT, saga.DECISION_LINE):
            if k.startswith(prefix):
                out[k.removeprefix(prefix)] += int(n)
    return dict(out)


def ran(steps_completed: Collection[str]) -> bool:
    """Whether a person saga ran `speaker.derived`: one a build before the step ran, or
    one that has not reached it yet, answers no derived field."""
    return STEP in steps_completed


@dataclass(frozen=True, slots=True)
class DerivedFields:
    erased: dict[str, int]
    scrubbed: dict[str, int]
    outside: int
    # (namespace, address) still waiting, where readable: the first LISTED_MAX, when named
    held: list[tuple[str, str]]
    # mirror code -> the per-item rows counted on its line, released documents and the
    # decisions stored behind it included
    lines: dict[str, int] = field(default_factory=dict)
    held_total: int = 0  # every document still waiting, where readable, named or not

    @classmethod
    def of(
        cls,
        counts: Mapping[str, int],
        held: list[tuple[str, str]],
        *,
        held_total: int = 0,
        released: int = 0,
        released_lines: Mapping[str, int] | None = None,
    ) -> DerivedFields:
        """The saga's counts by kind, with `released` held documents erased at their
        release, and `held` of the `held_total` still waiting; its mirror lines' counts,
        with the per-item documents `released_lines` erased at their release on each
        line."""
        erased: dict[str, int] = {
            k: int(counts.get(f"derived_erased_{k}", 0)) for k in sm.DERIVED_KINDS
        }
        erased["document"] += released
        lines = line_counts(counts)
        for code, n in (released_lines or {}).items():
            lines[code] = lines.get(code, 0) + n
        return cls(
            erased=erased,
            scrubbed={k: int(counts.get(f"derived_scrubbed_{k}", 0)) for k in sm.DERIVED_KINDS},
            outside=int(counts.get("derived_outside_scope", 0)),
            held=held,
            lines=lines,
            held_total=held_total,
        )


async def status_fields(
    org: str, counts: Mapping[str, Mapping[str, int]], *, named: bool = False
) -> dict[str, DerivedFields]:
    """The receipt's derived fields of each person erasure of `counts` (erasure id -> its
    saga's counts), its wait rows counted with every other's: the saga's counts, plus each
    held document erased at its hold's release and the held documents still waiting,
    both only in namespaces the caller administers (`hold_waits.admin_namespaces`), and
    with `named` the first LISTED_MAX of those still waiting by (namespace, address), as
    `erasure.status` answers them; `erasure.list` counts them alone. A held document the
    caller cannot read is neither named nor counted, before or after its release, and
    neither is a kept one the release scrubs or one revised during its hold (`KEPT_KEY`).
    A per-item document is neither named nor counted in a derived figure: its release
    counts on its mirror line alone (`PER_ITEM_KEY`), whatever the caller administers,
    since only a platform admin is answered the lines. A done wait row outlives the
    receipt (`DONE_KEPT_DAYS`). Under the Postgres authority a content shard's waits of
    documents erased whole count too, but where main's rows count the document
    (`hold_waits.shard_waits`), unnamed: such a wait keeps a document key, not its address.
    One main's row counts done while its shard's wait still waits counts as waiting, and
    not as erased. A shard's wait records no mirror line, so a per-item document there
    counts on none."""
    shard = await hold_waits.shard_waits(org, sorted(counts), derived=True)
    groups = await waits_store.derived_wait_counts(
        org,
        sorted(counts),
        kept=KEPT_KEY,
        per_item=PER_ITEM_KEY,
        held_apart=[(w.namespace, k) for w in shard for k in w.settled],
    )
    waiting: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    released: dict[str, int] = defaultdict(int)
    lines: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    if groups or shard:
        readable = await hold_waits.admin_namespaces(
            org, [str(g["namespace"]) for g in groups] + [w.namespace for w in shard]
        )
        for w in shard:
            if is_mirror_name(w.namespace) or readable is None or w.namespace not in readable:
                continue
            if w.waiting:
                waiting[w.erasure_id][w.namespace] += w.documents
            else:
                released[w.erasure_id] += w.documents
        for g in groups:
            eid, ns, n = str(g["erasure_id"]), str(g["namespace"]), int(g["n"])
            erased = bool(g["done"]) and not g["kept"]
            if per_item := str(g["per_item"]):  # a per-item document counts on its line alone
                if (line := per_item.removeprefix(PER_ITEM_KEY)) and erased:
                    lines[eid][line] += n
                continue
            if readable is None or ns not in readable:
                continue
            if not g["done"]:
                waiting[eid][ns] += n
            elif erased:
                released[eid] += n
    held: dict[str, list[tuple[str, str]]] = defaultdict(list)
    if named:
        for eid, by_ns in waiting.items():
            held[eid] = await waits_store.derived_waiting(
                org, eid, sorted(by_ns), per_item=PER_ITEM_KEY, limit=LISTED_MAX
            )
    return {
        eid: DerivedFields.of(
            c,
            held[eid],
            held_total=sum(waiting[eid].values()),
            released=released[eid],
            released_lines=lines[eid],
        )
        for eid, c in counts.items()
    }


# ============================================================
# The release of a held derived document
# ============================================================


def _named_revisions(rows: Sequence[Mapping[str, Any]]) -> dict[str, list[int]]:
    """address -> the revisions each wait row of `rows` names (`named_revisions`)."""
    return {str(r["source_uri"]): named_revisions(r) for r in rows}


async def release_erase(
    org: str,
    namespace: str,
    docs_: Sequence[str],
    *,
    erasure_id: str,
    rows: Sequence[Mapping[str, Any]],
) -> None:
    """A released hold's derived documents the erasure erases: each one no hold covers
    now erased whole while its head is the revision its wait row names, the one judged.
    One a writer revised during the hold loses only the revisions up to that one, since
    the release cannot judge the newer text, and its row is marked `KEPT_KEY`, so the
    receipt counts it nowhere. The namespace's cached answers go with them. No index
    rebuild of the release's own: each purge asks for the vector purge, and a rebuild's
    count of the vectors left would read a kept document's and keep its row waiting.
    ReleaseLeft for those still held or left by the purge. Decision statements: a short
    read erases a document a hold still keeps."""
    judged = {u: max(rs, default=-1) for u, rs in _named_revisions(rows).items()}
    with decision_reads():
        held, on_hold = await legal_holds.held_now(org, namespace, docs_)
        left = set(on_hold)
        free = sorted(u for u in docs_ if u not in left)
        revised: list[str] = []
        for page in saga.pages(free):
            res, moved = await docs.erase_derived(
                org,
                namespace,
                {u: judged.get(u, -1) for u in page},
                erasure_id=erasure_id,
                held=held,
            )
            left |= set(res.left)
            revised += moved
        if revised:
            for r in rows:
                if r["source_uri"] in revised:
                    await hold_waits.note_decision_keys(cast(dict[str, Any], r), [KEPT_KEY])
            through = await derived_rows.revision_numbers_below(
                org, namespace, {u: judged.get(u, -1) + 1 for u in revised}
            )
            await _purge_revisions(org, namespace, through, erasure_id=erasure_id)
        if free:
            await saga.drop_answer_caches(org, {namespace})
    if left:
        raise hold_waits.ReleaseLeft(sorted(left))


async def release_scrub(
    org: str,
    namespace: str,
    docs_: Sequence[str],
    *,
    erasure_id: str,
    rows: Sequence[Mapping[str, Any]],
) -> None:
    """A released hold's derived documents the erasure keeps: the revisions its wait row
    names deleted from each one no hold covers now, and the namespace's cached answers
    with them, again on a retry; no index rebuild, as `release_erase`. ReleaseLeft for
    those still held. Decision statements, as `release_erase`."""
    revisions = _named_revisions(rows)
    with decision_reads():
        _held, left = await legal_holds.held_now(org, namespace, docs_)
        free = [u for u in docs_ if u not in left]
        await _purge_revisions(
            org, namespace, {u: revisions.get(u, []) for u in free}, erasure_id=erasure_id
        )
        if free:
            await saga.drop_answer_caches(org, {namespace})
    if left:
        raise hold_waits.ReleaseLeft(sorted(left))


hold_waits.RELEASE_RUNNERS[DERIVED_ERASE] = hold_waits.ReleaseRunner(run=release_erase)
hold_waits.RELEASE_RUNNERS[DERIVED_SCRUB] = hold_waits.ReleaseRunner(run=release_scrub)


__all__ = [
    "FROM_COPIES",
    "HIDDEN_PER_ITEM",
    "ITEM",
    "KEPT_KEY",
    "LINE",
    "LISTED_MAX",
    "MIRRORED",
    "NOT_COVERING",
    "PER_ITEM_MARK",
    "PER_ITEM_KEY",
    "STEP",
    "BlockRows",
    "DerivedFields",
    "PreviewFinder",
    "finish_blocks",
    "holds_derived",
    "holds_per_item",
    "line_counts",
    "ran",
    "release_erase",
    "release_scrub",
    "residue",
    "status_fields",
    "step",
]
