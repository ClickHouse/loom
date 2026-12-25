"""A person erasure's derived rows (docs/architecture/speaker-erasure.md, "Derived rows"):
the documents, memories and shadow rows built from the person's items, found only through
the provenance they record (`derived_rows`), never by their text or a run's reads.

**Preview.** Each page of a namespace block hands its listed items to the block's
`PreviewFinder`, and so does each page of the person's items behind one of the block's
mirror lines (`PreviewFinder.mirrored_page`, which also finds the shadow rows whose label
set carries one). It finds the rows built from them and judges each one's current text
against the person's words in those of its sources the page read (`basis_of`): a memory's
stored JSON decoded, and every stored version of a row its writer deleted, whose text is
judged and never shown. Once every block has ended, `finish_blocks` drops the person's
own listed documents and the decisions wherever found, merges a row several blocks
found, and writes every row found to the preview record (`preview_derived`) with the
items it records as its sources, whatever its state: `listed`, `past_cap`, `hidden` (in
the erasure's reach, where the caller may not read it: a namespace it does not
administer, or a shadow row whose label it cannot read), `outside` the erasure's reach,
`per_item` (stored in a mirror, or with a label that carries items, and not admitted by
the request's per-item check: in no figure but its mirror line's), or `kept` (it quotes
and names nobody now). The extractor's decisions are their own kind and never a derived
row here.

**Confirmation** (`speaker.derived`, after `speaker.decisions`). Each recorded row is
judged against the person's words in those of its sources the confirmation erases, as the
preview recorded them and as they read now, never another item of the person's, a
left-out one or one behind a mirror line, whose copies a person erasure leaves: a row
whose sources are only such items is kept. A row is erased with every version while its
current text quotes them, or names them with `include_naming_decisions`, and a row its
writer deleted while any stored version does; a kept row's earlier versions that meet the
same test are scrubbed. Each decision is recorded (`derived` items) before any write, and
the writes are applied from the record, so a resume or a replay repeats them. An erase
names the head it was judged on and acts only on that head and the versions below it: a
row a write superseded since is judged again. A row outside the erasure's reach that meets
the test is counted and left, recorded with the runs it was judged on (`speaker_outside`);
the rows earlier erasures left that this reach holds are judged the same way against the
runs they recorded, and marked once the step's writes are done. A held document is left
for its hold: a wait row (`speaker_derived` with the judged revision, or
`speaker_derived_scrub` with the revisions to delete) that the release leg runs here. A
per-item row is judged and erased as any other, and counted only on its mirror line
(`LINE_COUNT`).
"""

from __future__ import annotations

import dataclasses
import json
import logging
from collections import defaultdict
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Final, cast

from server.auth import context as auth_context
from server.auth import namespace_labels
from server.core import label_scope
from server.core.ch import decision_reads
from server.core.error_summary import error_summary
from server.core.label_scope import RETIRED_ITEM, ItemRef
from server.core.logging_config import log_value
from server.core.naming import is_mirror_name, is_shadow, shadow_of, target_of
from server.erasure.api.models_speaker import SpeakerDerivedRow
from server.erasure.app import hold_waits, speaker_outside
from server.erasure.app import speaker_saga as saga
from server.erasure.domain import per_item_rows
from server.erasure.domain import speaker_match as sm
from server.erasure.domain.person_hash import Needles
from server.erasure.domain.speaker_match import Basis, DerivedKind
from server.erasure.store import derived_rows, outside_rows, speaker_items
from server.erasure.store import hold_waits as waits_store
from server.erasure.store.derived_rows import MemoryHead
from server.erasure.store.speaker_items import Item, dumps, key_text
from server.knowledge.app import legal_holds
from server.knowledge.app import speaker_documents as docs
from server.knowledge.domain.legal_holds import HeldSet
from server.knowledge.domain.speaker_text import SPEAKER_ERASURE_ACTOR
from server.memory.app import derived_erasure, graph_holders
from server.memory.app import labels as label_state
from server.memory.domain.lineage import MemoryKey
from server.memory.domain.sensitivity import reads_high

log = logging.getLogger(__name__)

LISTED_MAX: Final = 500  # not a setting: derived rows listed of each kind, as decisions
SUMMARY_CHARS: Final = 200  # not a setting: wire contract of a listed row's summary
# not a setting: the start of a text read for a high shape before its summary is cut from
# it, so no shape that reaches into the summary is cut through
HIGH_SCAN_CHARS: Final = 4_096
# not a setting: recorded rows one judgement or apply takes, and found rows one per-item
# check of a preview takes
BATCH: Final = 200
# not a setting: judgements of a row in one run while writes keep superseding the head
# judged; a later run takes it up again
REJUDGE_TRIES: Final = 3
ITEM: Final = "derived"  # the saga's item kind of each judged row
# The key a recorded or judged row's value sets true when the row is per-item, beside its
# mirror line (`LINE`, '' for none).
PER_ITEM: Final = "per_item"
LINE: Final = "line"
WAIT_ERASE, WAIT_SCRUB = waits_store.DERIVED_SCOPES
# A wait row's revisions, in its `decision_keys`: the judged head of an erase, or the
# revisions a scrub deletes.
REVISION_KEY: Final = "revision:"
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

Source = tuple[str, str]  # (item namespace, address) of one of the person's listed items


def _path(sources: Collection[Source]) -> str:
    """How a row links to the person's items: the relation and the first item it names
    outside a mirror. A mirrored item's address is no part of it: only a requester whom
    the item's list admits may learn it exists."""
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


def _runs_of(sources: Iterable[Source], hashes: Mapping[Source, frozenset[str]]) -> frozenset[str]:
    """The keyed runs of the person's words in `sources`."""
    return frozenset().union(*(hashes.get(s, frozenset()) for s in sources))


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
    quoting: bool = False
    naming: bool = False
    sources: set[Source] = field(default_factory=set)
    # The items whose lists decide who sees it (`per_item_rows.row_items`): none unless
    # it is per-item.
    per_item: tuple[ItemRef, ...] = ()

    @property
    def basis(self) -> Basis | None:
        return "quotes" if self.quoting else "names" if self.naming else None

    def merge(self, other: _Found) -> None:
        self.quoting |= other.quoting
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
    found, which are no derived row, and the person's items behind its mirror lines, which
    are no derived row either."""

    org: str
    namespace: str
    needles: Needles
    found: dict[str, _Found] = field(default_factory=dict)  # record key ->
    decisions: set[MemoryKey] = field(default_factory=set)
    mirrored: set[Source] = field(default_factory=set)
    # (shadow, label set id) -> the rows it labels, read once: a set that carries items on
    # several pages is not read again for each.
    labelled: dict[tuple[str, int], list[MemoryKey]] = field(default_factory=dict)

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

    async def mirrored_page(self, mirror: str, hashes: Mapping[str, frozenset[str]]) -> None:
        """The rows built from a page of the person's items in `mirror`, behind one of the
        block's mirror lines (address -> the keyed runs of their words there): documents
        whose `derived_from` names one, and the shadow rows whose label set carries one
        (`label_state.sets_carrying`), each judged against the person's words in those of the
        page's items it names."""
        items = {(mirror, u): h for u, h in hashes.items()}
        if not items:
            return
        self.mirrored.update(items)
        await self._documents(items)
        carried = await label_state.sets_carrying(self.org, [ItemRef(*s) for s in items])
        unread = sorted(c for c in carried if c not in self.labelled)
        self.labelled.update((c, []) for c in unread)
        for key, label_set_id in await derived_rows.labelled_keys(self.org, unread):
            self.labelled[(key[0], label_set_id)].append(key)
        sources: dict[MemoryKey, set[Source]] = defaultdict(set)
        for c, carries in carried.items():
            for key in self.labelled[c]:
                sources[key].update((i.mirror, i.source_uri) for i in carries)
        if not sources:
            return
        heads = await derived_rows.memory_heads_at(self.org, sorted(sources))
        await self._memories(heads.values(), lambda h: sources[h.key], items)

    def _judge(self, row: _Found, texts: Sequence[str], runs: frozenset[str]) -> bool:
        """`row`'s basis widened by `texts`; whether it quotes the person now."""
        basis = sm.basis_of(self.org, texts, runs, self.needles)
        row.quoting |= basis == "quotes"
        row.naming |= basis == "names"
        return row.quoting

    async def _documents(self, hashes: Mapping[Source, frozenset[str]]) -> None:
        """The documents whose `derived_from` names one of the items of `hashes`."""
        by_doc: dict[tuple[str, str], set[Source]] = defaultdict(set)
        for link in await derived_rows.documents_from(self.org, sorted(hashes)):
            by_doc[(link.namespace, link.source_uri)].add((link.item_namespace, link.item_uri))
        by_ns: dict[str, list[str]] = defaultdict(list)
        for ns, uri in by_doc:
            by_ns[ns].append(uri)
        for ns, page in sorted(by_ns.items()):
            rows: dict[str, tuple[_Found, frozenset[str]]] = {}
            deleted: dict[str, int] = {}  # address -> its head revision, read below it
            for uri, head in (await docs.derived_heads(self.org, ns, page)).items():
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
                runs = _runs_of(row.sources, hashes)
                rows[uri] = row, runs
                quoting = self._judge(row, [head.title, head.content], runs)
                if head.superseded_at is not None and not quoting:
                    deleted[uri] = head.revision
            async for found in derived_rows.revisions_below(self.org, ns, deleted):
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
        `sources_of` names."""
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
            rows[h.key] = row, _runs_of(row.sources, hashes)
            if h.gone:
                gone.add(h.key)
            else:
                self._judge(row, [text], rows[h.key][1])
        async for versions in derived_rows.stored_versions(self.org, gone):
            for key, v in versions:
                if self._judge(rows[key][0], [graph_holders.as_text(v.value)], rows[key][1]):
                    gone.discard(key)
        for key, (row, _runs) in rows.items():
            self._take(derived_rows.memory_key_text(row.kind, key), row)

    def _take(self, key: str, row: _Found) -> None:
        found = self.found.get(key)
        if found is None:
            self.found[key] = row
        else:
            found.merge(row)


class _Labels:
    """Whether the caller reads every namespace of a shadow row's label: its label set
    is one the request may read in the target's shadow, read once a target. With no
    caller, every label is readable."""

    def __init__(self, org: str) -> None:
        self.org = org
        self.shadows: dict[str, frozenset[int]] = {}

    async def readable(self, target: str, label_set_id: int) -> bool:
        if auth_context.current_auth() is None:
            return True
        ids = self.shadows.get(target)
        if ids is None:
            scope = await label_scope.scope(self.org, [target])
            ids = self.shadows[target] = frozenset(scope.shadows.get(shadow_of(target), ()))
        return label_set_id in ids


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
        return {(shadow, s.label_set_id): s for shadow, sets in held.items() for s in sets}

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


async def _per_item_admitted(org: str, rows: Sequence[_Found]) -> frozenset[ItemRef]:
    """Each of `rows` with its items (`_Found.per_item`), and the items of those with a
    basis that the request's per-item check admits, a page of rows (`BATCH`) at a time:
    one load of the page's item sets, within the item rows the request may load
    (`namespace_labels.load_item_sets`, the bound its label scope reads share), and one
    check of its distinct items (none under a `none` ceiling, where no item is checked). A
    row stored in a mirror has its mirror; a shadow row whose label set carries an item
    set has its items. A set that loads short or holds the retired marker, one not loaded
    (past the bound, or unread), and a label set not found carry the retired marker: no
    list admits them, so the row is hidden."""
    sets = await _label_sets(org, rows)
    admitted: set[ItemRef] = set()
    for start in range(0, len(rows), BATCH):
        page = rows[start : start + BATCH]
        of_page = {k: sets[k] for f in page if (k := (f.namespace, f.label_set_id)) in sets}
        loaded = await namespace_labels.load_item_sets(org, list(of_page.values()))
        for f in page:
            items: tuple[ItemRef, ...] = ()
            if _labelled(f):
                s = sets.get((f.namespace, f.label_set_id))
                if s is None:
                    items = (RETIRED_ITEM,)
                elif s.item_set_id:
                    items = loaded.get(s.item_set_id, (RETIRED_ITEM,))
            if per_item_rows.is_per_item(f.namespace, items):
                f.per_item = per_item_rows.row_items(f.namespace, items)
        wanted = per_item_rows.distinct_items(f.per_item for f in page if f.basis is not None)
        if wanted and label_scope.lets_in_per_item():
            admitted |= await namespace_labels.items_admitted(org, wanted)
    return frozenset(admitted)


async def finish_blocks(
    org: str,
    finders: Sequence[PreviewFinder],
    own: Collection[Source],
    *,
    in_reach: Callable[[str], bool],
    may_admin: Callable[[str], Awaitable[bool]],
    lines: Collection[str] = (),
) -> dict[str, BlockRows]:
    """Every block's derived rows, once every block has ended, by block namespace. A
    document that is one of the person's listed items in any block (`own`) is rewritten,
    never erased as derived, one of their items behind a mirror line (`mirrored`) goes
    with its line, and a decision any block found is left to the decision step: all are
    dropped. A row several blocks found is judged on all their sources, listed and
    counted in the first of them by namespace, and recorded in each, so a confirmation that
    leaves one of their namespaces out still judges it. A per-item row with a basis that
    the request's per-item check does not admit (`_per_item_admitted`, a page of rows at a
    time; one stored in a mirror never is) is `per_item`: in no figure of a block, counted
    only on the mirror line `line_of` picks of `lines` (the mirror codes in reach), and
    on none when none holds its items. Any other row with a basis is `outside` when its
    namespace is outside the erasure's reach (`in_reach`, the reach the request will
    carry), `hidden` (counted in `more`) where the caller may not read it, and listed up
    to LISTED_MAX of each kind a block, the rest `past_cap`. Every per-item row is
    recorded with its line."""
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
    ordered = sorted(merged.items())
    checked = await _per_item_admitted(org, [f for _key, f in ordered])
    codes = sorted(lines)
    labels = _Labels(org)
    out = {f.namespace: BlockRows() for f in finders}
    per_kind: dict[tuple[str, str], int] = defaultdict(int)
    for key, f in ordered:
        first = out[blocks_of[key][0]]
        target = target_of(f.namespace)
        reach = in_reach(target)
        basis = f.basis
        line = per_item_rows.line_of(f.per_item, codes) if f.per_item else ""
        if basis is None:
            state = "kept"
        elif f.per_item and not per_item_rows.admitted(f.per_item, checked):
            state = "per_item"
            if line:
                first.lines[line] = first.lines.get(line, 0) + 1
        elif not reach:
            state, first.outside = "outside", first.outside + 1
        elif not await may_admin(target) or (
            is_shadow(f.namespace) and not await labels.readable(target, f.label_set_id)
        ):
            state, first.more = "hidden", first.more + 1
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
            state, first.more = "past_cap", first.more + 1
        recorded: dict[str, Any] = {
            "kind": f.kind,
            "basis": basis or "",
            "state": state,
            "reach": reach,
            "namespace": f.namespace,
            "sources": sorted(f.sources),
            "path": _path(f.sources),
        }
        if f.per_item:
            recorded |= {PER_ITEM: True, LINE: line}
        value = dumps(recorded)
        for ns in blocks_of[key]:
            out[ns].record.append((speaker_items.PREVIEW_DERIVED, ns, key, value))
    return out


# ============================================================
# The rollout gate
# ============================================================


async def holds_derived(org: str, preview_id: str, namespaces: Sequence[str]) -> bool:
    """Whether the preview record holds a derived row other than a decision, in any state,
    in any of `namespaces`: one statement. A kept or outside row counts too: the step
    scrubs a kept row's earlier versions and counts an outside one."""
    return await speaker_items.preview_holds(
        org, preview_id, speaker_items.PREVIEW_DERIVED, namespaces, sm.DERIVED_KINDS
    )


async def holds_per_item(org: str, preview_id: str, namespaces: Sequence[str]) -> bool:
    """Whether the preview record holds a per-item derived row, in any state, in any of
    `namespaces`: one statement."""
    return await speaker_items.preview_holds(
        org,
        preview_id,
        speaker_items.PREVIEW_DERIVED,
        namespaces,
        sm.DERIVED_KINDS,
        flag=PER_ITEM,
    )


def _value(raw: str) -> dict[str, Any]:
    try:
        v = json.loads(raw or "{}")
    except ValueError:
        return {}
    return v if isinstance(v, dict) else {}


# ============================================================
# speaker.derived
# ============================================================


@dataclass
class _Pending:
    """A recorded derived row of the preview and the items it records as its sources, or
    one an earlier erasure left outside its reach with the runs it recorded (`runs`);
    whether it is per-item, and the mirror line it counts on ('' for none)."""

    kind: DerivedKind
    namespace: str
    key: str
    sources: set[Source]
    runs: frozenset[str] = frozenset()
    per_item: bool = False
    line: str = ""

    def marks(self) -> dict[str, Any]:
        """What a judged value of the row records of it being per-item: nothing unless
        it is."""
        return {PER_ITEM: True, LINE: self.line} if self.per_item else {}


def _marked(
    kind: DerivedKind,
    ns: str,
    key: str,
    v: Mapping[str, Any],
    *,
    runs: frozenset[str] = frozenset(),
) -> _Pending:
    """A row as a recorded value (`v`) names it, per-item or not, judged against `runs`."""
    sources = {(str(n), str(u)) for n, u in v.get("sources") or ()}
    per_item = bool(v.get(PER_ITEM))
    line = str(v.get(LINE) or "") if per_item else ""
    return _Pending(kind, ns, key, sources, runs, per_item=per_item, line=line)


def _pending(rows: Iterable[Item]) -> dict[str, list[_Pending]]:
    """A page of the preview record's derived rows, by the namespace that stores each;
    the decisions left out."""
    out: dict[str, list[_Pending]] = defaultdict(list)
    for _k, _ns, key, value in rows:
        v = _value(value)
        kind = str(v.get("kind") or "")
        if kind not in sm.DERIVED_KINDS:
            continue
        stored = str(v.get("namespace") or "")
        out[stored].append(_marked(kind, stored, key, v))
    return out


async def _held(run: saga.SpeakerRun) -> dict[tuple[str, str], _Pending]:
    """The rows earlier erasures left of the person that this confirmation's reach holds
    and no confirmation judged yet, by (stored namespace, record key), each with the runs
    it was recorded with, and per-item with its mirror line when recorded so. A row stored
    in a mirror is per-item whatever its flag: a build before the flag records it with 0
    and no line."""
    out: dict[tuple[str, str], _Pending] = {}
    async for rows in speaker_outside.held(run, sm.DERIVED_KINDS):
        for r in rows:
            stored = derived_rows.parse_key(r.row_key)[1][0]
            kind = cast(DerivedKind, r.kind)
            p = out.setdefault((stored, r.row_key), _Pending(kind, stored, r.row_key, set()))
            p.runs |= frozenset(r.runs_sha256)
            p.per_item |= r.per_item or is_mirror_name(target_of(stored))
            p.line = p.line or r.mirror_line
    return out


class _Sources:
    """One page's sources: which of them the request erases (a listed item of one of its
    namespaces with a label it removes; never one of the person's items behind a mirror
    line, which is left with its line) and the keyed runs of the person's words in each,
    as the preview recorded them and as the item reads now. Dropped with the page."""

    def __init__(self, run: saga.SpeakerRun) -> None:
        self.run = run
        self.selected: dict[str, dict[str, tuple[str, ...]]] = {}  # ns -> address -> labels
        self.runs: dict[Source, frozenset[str]] = {}

    async def load(self, sources: Iterable[Source]) -> None:
        by_ns: dict[str, set[str]] = defaultdict(set)
        for ns, uri in sources:
            if ns in self.run.scope.namespaces:
                by_ns[ns].add(uri)
        for ns, uris in sorted(by_ns.items()):
            sel = self.selected.setdefault(ns, {})
            sel.update(await _selected(self.run, ns, sorted(uris)))
            await self._read(ns, sorted(u for u in uris if sel.get(u)), sel)

    def erased(self, sources: Iterable[Source]) -> list[Source]:
        return sorted(s for s in sources if self.selected.get(s[0], {}).get(s[1]))

    def of(self, sources: Iterable[Source]) -> frozenset[str]:
        return frozenset().union(*(self.runs.get(s, frozenset()) for s in sources))

    async def _read(self, ns: str, uris: list[str], sel: Mapping[str, tuple[str, ...]]) -> None:
        run = self.run
        for page in saga._pages(uris):
            recorded = await run.values(speaker_items.PREVIEW_RUNS, ns, page)
            loaded = await docs.load_current(run.org, ns, page)
            loaded.update(
                await docs.load_deleted(run.org, ns, [u for u in page if u not in loaded])
            )
            for uri in page:
                hashes = set(_recorded_runs(recorded.get(uri)))
                d = loaded.get(uri)
                p = saga.plan_document(run, ns, d, sel) if d is not None else None
                if d is not None and p is not None and p.m.turn_ids:
                    mine = set(p.m.turn_ids)
                    bodies = [
                        sm.turn_body(d.text, t) for t in d.turn_map.turns if t.turn_id in mine
                    ]
                    hashes |= sm.text_run_hashes(run.org, bodies)
                self.runs[(ns, uri)] = frozenset(hashes)


async def _selected(
    run: saga.SpeakerRun, ns: str, uris: Sequence[str]
) -> dict[str, tuple[str, ...]]:
    """address -> the labels the erasure removes in each of `uris` the preview listed in
    `ns`, as `SpeakerRun.selection` reads them for the whole namespace: every name the
    preview matched, unless the stored narrowing names the document (() leaves it out)."""
    narrowed = run.scope.selection.get(ns, {})
    listed = await run.values(speaker_items.PREVIEW_DOC, ns, [u for u in uris if u not in narrowed])
    out = {u: tuple(_value(v).get("matched") or ()) for u, v in listed.items()}
    out.update((u, tuple(narrowed[u])) for u in uris if u in narrowed)
    return out


def _recorded_runs(value: str | None) -> list[str]:
    return [str(h) for h in _value(value or "").get("runs") or ()]


def _in_reach(run: saga.SpeakerRun, namespace: str) -> bool:
    """Whether the erasure reaches a derived row of `namespace`: as a decision's reach."""
    return saga.in_reach(run.scope, (target_of(namespace), "", "", "", ""))


async def step(run: saga.SpeakerRun) -> int:
    """`speaker.derived`: each derived row the preview recorded judged and its decision
    recorded (not under replay: a recompute cannot see purged rows), then every recorded
    decision applied, held documents left to their holds, and the cached answers of each
    namespace it changed dropped; the counts read from the record. Answers the rows
    erased. SpeakerPurgeIncomplete, once every other row is applied and the cached
    answers dropped, while a row waits for a later run: one still being rewritten after
    REJUDGE_TRIES judgements, or a document its purge left. The rows earlier erasures left
    that it judged are marked once its writes are done."""
    if not run.replay:
        await _judge(run)
    namespaces, waiting = await _apply(run)
    await saga.drop_answer_caches(run.org, namespaces)
    if waiting:
        raise saga.SpeakerPurgeIncomplete(
            f"{waiting} derived rows wait for a later run: a purge left them, or a write"
            " superseded them at each judgement"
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
    scope's namespaces, the sources of the page's rows read once: a row several blocks
    recorded is judged at its first. Then each row earlier erasures left that the reach
    holds, judged against the runs it was recorded with (and its preview sources', when
    the record holds it too)."""
    test = speaker_outside.basis_test(run)
    held = await _held(run)
    for ns in run.scope.namespaces:
        async for rows in run.recorded(speaker_items.PREVIEW_DERIVED, ns, limit=BATCH):
            pending = _pending(rows)
            for stored, page in pending.items():
                for p in page:
                    if (h := held.pop((stored, p.key), None)) is not None:
                        p.runs, p.per_item = h.runs, p.per_item or h.per_item
                        p.line = p.line or h.line
            await _judge_page(run, pending, test)
    left: dict[str, list[_Pending]] = defaultdict(list)
    for (stored, _key), p in sorted(held.items()):
        left[stored].append(p)
    for stored, rows_ in left.items():
        for i in range(0, len(rows_), BATCH):
            await _judge_page(run, {stored: rows_[i : i + BATCH]}, test)


async def _judge_page(
    run: saga.SpeakerRun, pending: Mapping[str, Sequence[_Pending]], test: Test
) -> None:
    """The rows of `pending` (by stored namespace) not judged yet, judged and recorded,
    the sources of the page's rows read once; the rows left outside the reach recorded
    first, so a resume judges the rows they hold again."""
    todo: dict[str, list[_Pending]] = {}
    for stored, rows in sorted(pending.items()):
        done = await run.values(ITEM, stored, [p.key for p in rows])
        if left := [p for p in rows if p.key not in done]:
            todo[stored] = left
    if not todo:
        return
    sources = _Sources(run)
    await sources.load(s for left in todo.values() for p in left for s in p.sources)
    for stored, left in todo.items():
        items, outside = await _judged(run, stored, left, sources, test)
        await speaker_outside.record(run, outside)
        await run.record(items)


# Why texts are the person's for this erasure (`speaker_outside.basis_test`); None: they
# are not.
Test = Callable[[Sequence[str], Collection[str]], Basis | None]


async def _judged(
    run: saga.SpeakerRun, ns: str, rows: Sequence[_Pending], sources: _Sources, test: Test
) -> tuple[list[Item], list[outside_rows.Left]]:
    """The decision on each row of one stored namespace, as items: `erase` (with the head
    it was judged on and its sources, so a row a write supersedes is judged again),
    `scrub` (with what goes), `keep`, `outside`, `gone` (no row stored) or `decision`; and
    the rows left `outside`, with the runs they were judged against. A row its writer
    deleted is judged on every stored version: erased whole when one meets the test, as
    the delete left them restorable, else kept. A row an earlier erasure left is judged
    against the runs it recorded too. The stored versions and revisions the page's rows
    are judged on are read together."""
    reach = _in_reach(run, ns)
    runs: dict[str, frozenset[str] | None] = {}
    for p in rows:
        erased = sources.erased(p.sources)
        # None when the request erases none of the row's sources and no earlier erasure
        # recorded its runs: the row is kept.
        runs[p.key] = sources.of(erased) | p.runs if erased or p.runs else None
    judge = _Judge(run, ns, reach, test, runs)
    values = {
        **await judge.documents([p for p in rows if p.kind == "document"]),
        **await judge.memories([p for p in rows if p.kind != "document"]),
    }
    return [(ITEM, ns, p.key, dumps(values[p.key] | p.marks())) for p in rows], judge.left


@dataclass(frozen=True, slots=True)
class _Judge:
    """The judgement of one page's rows of one stored namespace: whether the erasure
    reaches it, the test, the runs each row (by record key) is judged against, and the
    rows it leaves outside the reach."""

    run: saga.SpeakerRun
    ns: str
    reach: bool
    test: Test
    runs: Mapping[str, frozenset[str] | None]
    left: list[outside_rows.Left] = field(default_factory=list)

    def erase(self, p: _Pending, basis: Basis, **head: int) -> dict[str, Any]:
        """A row in reach erased, with the head it was judged on, its sources and the
        runs an earlier erasure recorded with it, against which a write since is judged
        again; else `outside` the reach, left with the runs it was judged against."""
        if not self.reach:
            runs = self.runs[p.key] or frozenset()
            self.left.append(
                outside_rows.Left(
                    target_of(self.ns),
                    p.key,
                    p.kind,
                    basis,
                    runs,
                    per_item=p.per_item,
                    mirror_line=p.line,
                )
            )
            return {"action": "outside"}
        value: dict[str, Any] = {"action": "erase", **head, "sources": sorted(p.sources)}
        if p.runs:
            value["runs"] = sorted(p.runs)
        return value

    def quotes(self, p: _Pending, texts: Sequence[str]) -> Basis | None:
        return self.test(texts, self.runs[p.key] or frozenset())

    async def documents(self, rows: Sequence[_Pending]) -> dict[str, dict[str, Any]]:
        """Each document's decision, by record key. One of the person's own listed
        documents is kept: the rewrite takes their words from it. A deleted one is judged
        on its revisions too, and a kept one in reach loses those that meet the test."""
        run, ns = self.run, self.ns
        uris = {p.key: derived_rows.parse_key(p.key)[1][1] for p in rows}
        wanted = sorted(set(uris.values()))
        heads = await docs.derived_heads(run.org, ns, wanted)
        own = (
            set(await run.values(speaker_items.PREVIEW_DOC, ns, wanted))
            if ns in run.scope.namespaces and wanted
            else set()
        )
        out: dict[str, dict[str, Any]] = {}
        below: dict[str, _Pending] = {}  # judged on the revisions below its head
        for p in rows:
            uri = uris[p.key]
            head = heads.get(uri)
            value = out[p.key] = {"kind": "document", "uri": uri}
            if head is None:
                value["action"] = "gone"
            elif self.runs[p.key] is None or uri in own:
                value["action"] = "keep"
            elif basis := self.quotes(p, [head.title, head.content]):
                value |= self.erase(p, basis, revision=head.revision)
            elif head.superseded_at is not None or self.reach:
                below[uri] = p
            else:
                value["action"] = "keep"
        deleted = {u for u in below if heads[u].superseded_at is not None}
        pending = {u: heads[u].revision for u in below}
        named: dict[str, list[int]] = defaultdict(list)
        bases: dict[str, Basis] = {}  # the basis of each row's first revision named
        async for page in derived_rows.revisions_below(run.org, ns, pending):
            for uri, v in page:
                if uri in pending and (basis := self.quotes(below[uri], v.texts)):
                    named[uri].append(v.revision)
                    bases.setdefault(uri, basis)
                    if uri in deleted:  # one quoting revision decides it
                        del pending[uri]
        kept = {u: rs for u, rs in named.items() if u not in deleted}
        plan = await docs.revision_plan(run.org, ns, kept) if kept else None
        revisions, versions, parses = map(
            _by_uri, (plan.pairs, plan.vpairs, plan.ppairs) if plan is not None else ((), (), ())
        )
        for uri, p in below.items():
            value = out[p.key]
            if uri in deleted:
                value |= (
                    self.erase(p, bases[uri], revision=heads[uri].revision)
                    if named.get(uri)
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
        return out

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
            elif not head.gone and (basis := self.quotes(p, [graph_holders.as_text(head.value)])):
                value |= self.erase(p, basis, head=head.version)
            elif head.gone or self.reach:
                below[key] = p
            else:
                value["action"] = "keep"
        gone = {k for k in below if heads[k].gone}
        pending = set(below)
        named: dict[MemoryKey, list[list[Any]]] = defaultdict(list)
        bases: dict[MemoryKey, Basis] = {}  # the basis of each row's first version named
        async for page in derived_rows.stored_versions(run.org, pending):
            for key, v in page:
                if key not in pending or (key not in gone and v.version >= heads[key].version):
                    continue
                if basis := self.quotes(below[key], [graph_holders.as_text(v.value)]):
                    named[key].append([v.memory_id, v.version])
                    bases.setdefault(key, basis)
                    if key in gone:  # one quoting version decides it
                        pending.discard(key)
        for key, p in below.items():
            if key in gone:
                out[p.key] |= (
                    self.erase(p, bases[key], head=heads[key].version)
                    if named[key]
                    else {"action": "keep"}
                )
            else:
                out[p.key] |= {"action": "scrub" if named[key] else "keep", "versions": named[key]}
        return out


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
            by_ns[ns].append((key, _value(value)))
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
    named, and the new decisions recorded before any write."""
    pending = [
        _marked(
            cast(DerivedKind, v["kind"]),
            ns,
            key,
            v,
            runs=frozenset(str(h) for h in v.get("runs") or ()),
        )
        for key, v in moved
    ]
    sources = _Sources(run)
    await sources.load(s for p in pending for s in p.sources)
    items, outside = await _judged(run, ns, pending, sources, speaker_outside.basis_test(run))
    await speaker_outside.record(run, outside)
    await run.record(items)
    return [(key, _value(value)) for _k, _ns, key, value in items]


async def _apply_namespace(
    run: saga.SpeakerRun, ns: str, items: Sequence[tuple[str, dict[str, Any]]]
) -> tuple[bool, list[tuple[str, dict[str, Any]]], int]:
    """`items` of one stored namespace applied. Answers whether it erased or scrubbed a
    row, the erased rows whose judged head a write superseded, left untouched, and the
    number of documents a purge left."""
    reason = f"person erasure {run.erasure_id}"
    erase_docs = [
        (k, v) for k, v in items if v.get("kind") == "document" and v.get("action") == "erase"
    ]
    scrub_docs = [
        (k, v) for k, v in items if v.get("kind") == "document" and v.get("action") == "scrub"
    ]
    changed, moved, left = await _apply_documents(run, ns, erase_docs, scrub_docs)
    for key, v in items:
        if v.get("kind") == "document" or v.get("action") not in ("erase", "scrub"):
            continue
        if v["action"] == "erase":
            if not await _erase_memory(run, ns, key, v, reason):
                moved.append((key, v))
                continue
        else:
            await derived_erasure.redact(
                run.org,
                [(str(m), int(n)) for m, n in v.get("versions") or ()],
                reason=reason,
                redacted_by=SPEAKER_ERASURE_ACTOR,
            )
        changed = True
    return changed, moved, left


async def _erase_memory(
    run: saga.SpeakerRun, ns: str, key: str, v: dict[str, Any], reason: str
) -> bool:
    """One erased memory: the version that ends the head it was judged on, recorded
    (`through`) once written, then every version up to it redacted, oldest first, so a
    version's redaction scrubs its later copies with it. A version above it is a later
    write the erasure never judged. False, nothing written, when a write superseded the
    judged head."""
    mkey = cast(MemoryKey, derived_rows.parse_key(key)[1])
    through = await _end_head(run.org, mkey, int(v["head"]), reason)
    if through is None:
        return False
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
    return True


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
    if not (erase or scrub):
        return False, [], 0
    todo = [(k, v) for k, v in (*erase, *scrub) if not v.get("held")]
    uris = sorted({str(v.get("uri") or "") for _k, v in todo} - {""})
    held, on_hold = await legal_holds.held_now(run.org, ns, uris)
    moved: list[tuple[str, dict[str, Any]]] = []
    changed, left = False, 0
    for scope_type, group in ((WAIT_ERASE, erase), (WAIT_SCRUB, scrub)):
        now_held = [(k, v) for k, v in group if not v.get("held") and str(v["uri"]) in on_hold]
        await _wait(run, ns, scope_type, now_held, on_hold)
        await run.record([(ITEM, ns, k, dumps({**v, "held": True})) for k, v in now_held])
        free = [(k, v) for k, v in group if not v.get("held") and str(v["uri"]) not in on_hold]
        if scope_type == WAIT_ERASE:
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
                *([f"{PER_ITEM_KEY}{v.get(LINE) or ''}"] if v.get(PER_ITEM) else []),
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
    for page in saga._pages(sorted(revisions)):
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
    for page in saga._pages(sorted(u for u, rs in revisions.items() if rs)):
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
            v = _value(value)
            action, kind = v.get("action"), str(v.get("kind") or "")
            if v.get(PER_ITEM):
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
    not the erasure's), a scrubbed one's named versions, an erased document's rows
    (`derived_residue`, by the removal that took it) and a scrubbed one's named
    revisions; under the Postgres authority, an erased or scrubbed memory's rows there
    too (`derived:pg:<table>`). Held documents are skipped: their hold keeps them until
    its release."""
    out: dict[str, int] = defaultdict(int)
    async for rows in run.recorded(ITEM, None, limit=BATCH):
        erased_docs: dict[str, list[str]] = defaultdict(list)
        scrubbed_docs: dict[str, dict[str, dict[str, Any]]] = defaultdict(dict)
        ends: list[tuple[MemoryKey, int]] = []
        scrubbed: list[tuple[MemoryKey, str, int]] = []
        for _k, ns, key, value in rows:
            v = _value(value)
            action = v.get("action")
            if action not in ("erase", "scrub") or v.get("held"):
                continue
            if v.get("kind") == "document":
                uri = str(v.get("uri") or "")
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
        for table, n in (await derived_erasure.authority_left(run.org, ends, scrubbed)).items():
            out[f"derived:pg:{table}"] += n
        for ns, uris in sorted(erased_docs.items()):
            found = await docs.derived_residue(run.org, ns, uris, erasure_id=run.erasure_id)
            for table, n in found.items():
                out[f"derived:{table.removeprefix('versions:')}"] += n
        for ns, by_uri in sorted(scrubbed_docs.items()):
            for page in saga._pages(sorted(by_uri)):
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
    """mirror code -> the per-item rows a saga's `counts` count on its line."""
    return {
        k.removeprefix(LINE_COUNT): int(n) for k, n in counts.items() if k.startswith(LINE_COUNT)
    }


def ran(steps_completed: Collection[str]) -> bool:
    """Whether a person saga ran `speaker.derived`: one a build before the step ran, or
    one that has not reached it yet, answers no derived field."""
    return STEP in steps_completed


@dataclass(frozen=True, slots=True)
class DerivedFields:
    erased: dict[str, int]
    scrubbed: dict[str, int]
    outside: int
    held: list[tuple[str, str]]  # (namespace, address) still waiting, where readable
    # mirror code -> the per-item rows counted on its line, released documents included
    lines: dict[str, int] = field(default_factory=dict)

    @classmethod
    def of(
        cls,
        counts: Mapping[str, int],
        held: list[tuple[str, str]],
        *,
        released: int = 0,
        released_lines: Mapping[str, int] | None = None,
    ) -> DerivedFields:
        """The saga's counts by kind, with `released` held documents erased at their
        release, and `held`; its mirror lines' counts, with the per-item documents
        `released_lines` erased at their release on each line."""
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
        )


def _per_item_line(keys: Iterable[str]) -> str | None:
    """The mirror line a wait row's `decision_keys` name for a per-item document ('' for
    none), or None for any other document."""
    return next((k.removeprefix(PER_ITEM_KEY) for k in keys if k.startswith(PER_ITEM_KEY)), None)


async def status_fields(
    org: str, counts: Mapping[str, Mapping[str, int]]
) -> dict[str, DerivedFields]:
    """The receipt's derived fields of each person erasure of `counts` (erasure id -> its
    saga's counts), its wait rows read with every other's: the saga's counts, plus each
    held document erased at its hold's release and the held documents still waiting,
    both only in namespaces the caller administers (`hold_waits.admin_namespaces`); a held
    document the caller cannot read is neither named nor counted, before or after its
    release, and neither is a kept one the release scrubs or one revised during its hold
    (`KEPT_KEY`). A per-item document is neither named nor counted in a derived figure:
    its release counts on its mirror line alone (`PER_ITEM_KEY`), whatever the caller
    administers, since only a platform admin is answered the lines. A done wait row
    outlives the receipt (`DONE_KEPT_DAYS`)."""
    rows = [
        r
        for r in await waits_store.derived_waits(org, sorted(counts))
        if r["scope_type"] == WAIT_ERASE and str(r["erasure_id"]) in counts
    ]
    held: dict[str, list[tuple[str, str]]] = defaultdict(list)
    released: dict[str, int] = defaultdict(int)
    lines: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    if rows:
        namespaces = sorted({str(r["namespace"]) for r in rows})
        readable = await hold_waits.admin_namespaces(org, namespaces)
        for r in rows:
            eid, ns = str(r["erasure_id"]), str(r["namespace"])
            keys = [str(k) for k in r.get("decision_keys") or ()]
            erased = r["state"] == hold_waits.DONE and KEPT_KEY not in keys
            if (line := _per_item_line(keys)) is not None:
                if line and erased:
                    lines[eid][line] += 1
                continue
            if readable is None or ns not in readable:
                continue
            if r["state"] != hold_waits.DONE:
                held[eid].append((ns, str(r["source_uri"])))
            elif erased:
                released[eid] += 1
    return {
        eid: DerivedFields.of(c, held[eid], released=released[eid], released_lines=lines[eid])
        for eid, c in counts.items()
    }


# ============================================================
# The release of a held derived document
# ============================================================


def _named_revisions(rows: Sequence[Mapping[str, Any]]) -> dict[str, list[int]]:
    """address -> the revisions each wait row of `rows` names (`REVISION_KEY`)."""
    return {
        str(r["source_uri"]): [
            int(str(k).removeprefix(REVISION_KEY))
            for k in r.get("decision_keys") or ()
            if str(k).startswith(REVISION_KEY)
        ]
        for r in rows
    }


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
    receipt counts it nowhere. The namespace's cached answers go with them. ReleaseLeft
    for those still held or left by the purge. Decision statements: a short read erases a
    document a hold still keeps."""
    judged = {u: max(rs, default=-1) for u, rs in _named_revisions(rows).items()}
    with decision_reads():
        held, on_hold = await legal_holds.held_now(org, namespace, docs_)
        left = set(on_hold)
        free = sorted(u for u in docs_ if u not in left)
        revised: list[str] = []
        for page in saga._pages(free):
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
            through: dict[str, list[int]] = defaultdict(list)
            below = {u: judged.get(u, -1) + 1 for u in revised}
            async for page_ in derived_rows.revisions_below(org, namespace, below):
                for uri, v in page_:
                    through[uri].append(v.revision)
            await _purge_revisions(org, namespace, through, erasure_id=erasure_id)
        if free:
            await saga.drop_answer_caches(org, {namespace})
            hold_waits.note_index_due(namespace)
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
    with them, again on a retry. ReleaseLeft for those still held. Decision statements,
    as `release_erase`."""
    revisions = _named_revisions(rows)
    with decision_reads():
        _held, left = await legal_holds.held_now(org, namespace, docs_)
        free = [u for u in docs_ if u not in left]
        await _purge_revisions(
            org, namespace, {u: revisions.get(u, []) for u in free}, erasure_id=erasure_id
        )
        if free:
            await saga.drop_answer_caches(org, {namespace})
            hold_waits.note_index_due(namespace)
    if left:
        raise hold_waits.ReleaseLeft(sorted(left))


hold_waits.RELEASE_RUNNERS[WAIT_ERASE] = hold_waits.ReleaseRunner(run=release_erase)
hold_waits.RELEASE_RUNNERS[WAIT_SCRUB] = hold_waits.ReleaseRunner(run=release_scrub)


__all__ = [
    "ITEM",
    "KEPT_KEY",
    "LINE",
    "LISTED_MAX",
    "PER_ITEM",
    "PER_ITEM_KEY",
    "STEP",
    "WAIT_ERASE",
    "WAIT_SCRUB",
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
