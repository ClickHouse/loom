"""A person erasure's derived rows (docs/architecture/speaker-erasure.md, "Derived rows"):
the documents, memories and shadow rows built from the person's items, found only through
the provenance they record (`derived_rows`), never by their text or a run's reads.

**Preview.** Each page of a namespace block hands its listed items to the block's
`PreviewFinder`, which finds the rows built from them and judges each one's current text
against the person's words in those of its sources the page read (`basis_of`): a memory's
stored JSON decoded, and every stored version of a row its writer deleted. Once every
block has ended, `finish_blocks` drops the person's own listed documents and the decisions
wherever found, merges a row several blocks found, and writes every row found to the
preview record (`preview_derived`) with the items it records as its sources, whatever its
state: `listed`, `past_cap`, `hidden` (in the erasure's reach, where the caller may not
read it: a namespace it does not administer, or a shadow row whose label it cannot read),
`outside` the erasure's reach, or `kept` (it quotes and names nobody now). The extractor's
decisions are their own kind and never a derived row here.

**Confirmation** (`speaker.derived`, after `speaker.decisions`). Each recorded row is
judged against the person's words in those of its sources the confirmation erases, as the
preview recorded them and as they read now, never another item of the person's or a
left-out one. A row is erased with every version while its current text quotes them, or
names them with `include_naming_decisions`, and a row its writer deleted while any stored
version does; a kept row's earlier versions that meet the same test are scrubbed. Each
decision is recorded (`derived` items) before any write, and the writes are applied from
the record, so a resume or a replay repeats them. A row outside the erasure's reach is
counted and left. A held document is left for its hold: a wait row (`speaker_derived`, or
`speaker_derived_scrub` with the revisions to delete) that the release leg runs here.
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
from server.core import label_scope
from server.core.ch import decision_reads
from server.core.naming import is_shadow, shadow_of, target_of
from server.erasure.api.models_speaker import SpeakerDerivedRow
from server.erasure.app import hold_waits
from server.erasure.app import speaker_saga as saga
from server.erasure.domain import speaker_match as sm
from server.erasure.domain.person_hash import Needles
from server.erasure.domain.speaker_match import Basis, DerivedKind
from server.erasure.store import derived_rows, speaker_items
from server.erasure.store import hold_waits as waits_store
from server.erasure.store.derived_rows import MemoryHead
from server.erasure.store.speaker_items import Item, dumps, key_text
from server.knowledge.app import legal_holds
from server.knowledge.app import speaker_documents as docs
from server.knowledge.domain.legal_holds import HeldSet
from server.knowledge.domain.speaker_text import SPEAKER_ERASURE_ACTOR
from server.memory.app import derived_erasure, graph_holders
from server.memory.domain.lineage import MemoryKey
from server.memory.domain.sensitivity import reads_high

log = logging.getLogger(__name__)

LISTED_MAX: Final = 500  # not a setting: derived rows listed of each kind, as decisions
SUMMARY_CHARS: Final = 200  # not a setting: wire contract of a listed row's summary
# not a setting: the start of a text read for a high shape before its summary is cut from
# it, so no shape that reaches into the summary is cut through
HIGH_SCAN_CHARS: Final = 4_096
BATCH: Final = 200  # not a setting: recorded rows one judgement or apply takes
ITEM: Final = "derived"  # the saga's item kind of each judged row
WAIT_ERASE: Final = "speaker_derived"
WAIT_SCRUB: Final = "speaker_derived_scrub"
REVISION_KEY: Final = "revision:"  # a scrub wait's revisions, in its `decision_keys`

Source = tuple[str, str]  # (item namespace, address) of one of the person's listed items


def _path(sources: Collection[Source]) -> str:
    """How a row links to the person's items: the relation and the first item it names."""
    first = min(uri for _ns, uri in sources) if sources else ""
    return f"derived_from {first}" if first else "derived_from"


def _summary(texts: Sequence[str], *, high: bool = False) -> str:
    """The start of a row's first text with words, or nothing for a row labelled high or
    a text holding a high shape (`sensitivity.reads_high`, the rule for copied text): a
    preview is no audited read of the row."""
    text = next((t for t in texts if t.strip()), "")
    return "" if high or reads_high(text[:HIGH_SCAN_CHARS]) else text[:SUMMARY_CHARS]


async def _memory_texts(org: str, head: MemoryHead) -> tuple[list[str], str]:
    """What a derived memory is judged by, its stored JSON decoded (`graph_holders.as_text`:
    a string as written, a structure's string leaves): its head's value, or, for a head
    its writer deleted or redacted, every version still holding its text, newest first,
    since the delete left them. With the stored JSON of the first, which a summary is cut
    from."""
    if head.gone:
        raws = [
            v.value
            async for page in derived_rows.memory_versions(org, head.key)
            for v in page
            if not v.redacted
        ][::-1]
    else:
        raws = [head.value]
    return [graph_holders.as_text(r) for r in raws], next(iter(raws), "")


async def _revision_texts(org: str, ns: str, uri: str, below: int) -> list[str]:
    """The title and text of every stored revision of a document below `below`: what a
    derived document its writer deleted is judged by besides its head, since the delete
    left them restorable."""
    return [
        t
        async for page in derived_rows.document_revisions(org, ns, uri, below)
        for v in page
        for t in v.texts
    ]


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


@dataclass
class PreviewFinder:
    """One namespace block's derived rows as its pages find them, and the decisions the
    block found, which are no derived row."""

    org: str
    namespace: str
    needles: Needles
    found: dict[str, _Found] = field(default_factory=dict)  # record key ->
    decisions: set[MemoryKey] = field(default_factory=set)

    async def page(self, runs: Mapping[str, set[tuple[str, ...]]], listed: Iterable[str]) -> None:
        """The rows built from the page's listed items (`listed`), each judged against
        the person's runs of words in those of its sources (`runs`, address -> runs)."""
        uris = sorted(set(listed))
        if not uris:
            return
        hashes = {
            (self.namespace, u): sm.quote_run_hashes(self.org, runs.get(u, set())) for u in uris
        }
        await self._documents(uris, hashes)
        await self._memories(uris, hashes)

    async def _documents(self, uris: list[str], hashes: Mapping[Source, frozenset[str]]) -> None:
        by_doc: dict[tuple[str, str], set[Source]] = defaultdict(set)
        for link in await derived_rows.documents_from(
            self.org, [(self.namespace, u) for u in uris]
        ):
            by_doc[(link.namespace, link.source_uri)].add((link.item_namespace, link.item_uri))
        by_ns: dict[str, list[str]] = defaultdict(list)
        for ns, uri in by_doc:
            by_ns[ns].append(uri)
        for ns, page in sorted(by_ns.items()):
            for uri, row in (await docs.derived_heads(self.org, ns, page)).items():
                texts = [row.title, row.content]
                if row.superseded_at is not None:
                    texts += await _revision_texts(self.org, ns, uri, row.revision)
                self._take(
                    _Found(
                        kind="document",
                        namespace=ns,
                        address=uri,
                        memory_id="",
                        identity=None,
                        label_set_id=int(row.label_set_id or 0),
                        summary=_summary(texts),
                    ),
                    derived_rows.document_key(ns, uri),
                    texts,
                    by_doc[(ns, uri)],
                    hashes,
                )

    async def _memories(self, uris: list[str], hashes: Mapping[Source, frozenset[str]]) -> None:
        edges = await derived_rows.memory_edges(self.org, uris)
        sources: dict[tuple[str, str], set[Source]] = defaultdict(set)
        for e in edges:
            sources[(e.namespace, e.memory_key)].add((self.namespace, e.item_uri))
        heads = await _heads_now(self.org, await derived_rows.memory_heads(self.org, edges))
        for h in heads:
            kind: DerivedKind = "shadow" if is_shadow(h.namespace) else "memory"
            texts, raw = await _memory_texts(self.org, h)
            # A credential's `"key": value` pair reads high in the stored JSON alone.
            high = h.sensitivity == "high" or reads_high(raw[:HIGH_SCAN_CHARS])
            self._take(
                _Found(
                    kind=kind,
                    namespace=h.namespace,
                    address=h.memory_key,
                    memory_id=h.memory_id,
                    identity=h.key,
                    label_set_id=h.label_set_id,
                    summary=_summary(texts, high=high),
                ),
                derived_rows.memory_key_text(kind, h.key),
                texts,
                sources[(target_of(h.namespace), h.memory_key)],
                hashes,
            )

    def _take(
        self,
        row: _Found,
        key: str,
        texts: Sequence[str],
        sources: Collection[Source],
        hashes: Mapping[Source, frozenset[str]],
    ) -> None:
        runs = frozenset().union(*(hashes.get(s, frozenset()) for s in sources))
        basis = sm.basis_of(self.org, texts, runs, self.needles)
        row.quoting, row.naming = basis == "quotes", basis == "names"
        row.sources = set(sources)
        found = self.found.get(key)
        if found is None:
            self.found[key] = row
        else:
            found.merge(row)


class _Labels:
    """Whether the caller reads every namespace of a shadow row's label: its label set
    is one the request may read in the target's shadow, read once a target. No caller
    hides nothing."""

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


async def finish_blocks(
    org: str,
    finders: Sequence[PreviewFinder],
    own: Collection[Source],
    *,
    in_reach: Callable[[str], bool],
    may_admin: Callable[[str], Awaitable[bool]],
) -> dict[str, BlockRows]:
    """Every block's derived rows, once every block has ended, by block namespace. A
    document that is one of the person's listed items in any block (`own`) is rewritten,
    never erased as derived, and a decision any block found is left to the decision step:
    both are dropped. A row several blocks found is judged on all their sources, listed and
    counted in the first of them by namespace, and recorded in each, so a confirmation that
    leaves one of their namespaces out still judges it. A row with a basis is `outside`
    when its namespace is outside the erasure's reach (`in_reach`, the reach the request
    will carry), `hidden` (counted in `more`) where the caller may not read it, and listed
    up to LISTED_MAX of each kind a block, the rest `past_cap`."""
    decisions = set().union(*(f.decisions for f in finders))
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
    labels = _Labels(org)
    out = {f.namespace: BlockRows() for f in finders}
    per_kind: dict[tuple[str, str], int] = defaultdict(int)
    for key, f in sorted(merged.items()):
        first = out[blocks_of[key][0]]
        target = target_of(f.namespace)
        reach = in_reach(target)
        basis = f.basis
        if basis is None:
            state = "kept"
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
        value = dumps(
            {
                "kind": f.kind,
                "basis": basis or "",
                "state": state,
                "reach": reach,
                "namespace": f.namespace,
                "sources": sorted(f.sources),
                "path": _path(f.sources),
            }
        )
        for ns in blocks_of[key]:
            out[ns].record.append((speaker_items.PREVIEW_DERIVED, ns, key, value))
    return out


# ============================================================
# The rollout gate
# ============================================================


async def holds_derived(org: str, preview_id: str, namespaces: Sequence[str]) -> bool:
    """Whether the preview record holds a derived row other than a decision, in any state,
    in any of `namespaces`: a page of its derived rows at a time, stopping at the first.
    A kept or outside row counts too: the step scrubs a kept row's earlier versions and
    counts an outside one."""
    for ns in namespaces:
        after: str | None = None
        while rows := await speaker_items.preview_page(
            org, preview_id, speaker_items.PREVIEW_DERIVED, ns, after, speaker_items.WRITE_PAGE
        ):
            if any(_value(value).get("kind") in sm.DERIVED_KINDS for *_r, value in rows):
                return True
            if len(rows) < speaker_items.WRITE_PAGE:
                break
            after = rows[-1][2]
    return False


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
    """A recorded derived row of the preview and the items it records as its sources."""

    kind: DerivedKind
    namespace: str
    key: str
    sources: set[Source]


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
        sources = {(str(ns), str(uri)) for ns, uri in v.get("sources") or ()}
        out[stored].append(_Pending(kind, stored, key, sources))
    return out


class _Sources:
    """One page's sources: which of them the request erases (a listed item of one of its
    namespaces with a label it removes) and the keyed runs of the person's words in each,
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
    decision applied, held documents left to their holds; the counts read from the
    record. Answers the rows erased."""
    if not run.replay:
        await _judge(run)
    namespaces = await _apply(run)
    await saga._drop_answer_caches(run.org, namespaces)
    counts = await _counts(run)
    if not run.replay:
        run.counts.update(counts)
    await run.save()
    return sum(n for k, n in counts.items() if k.startswith("derived_erased_"))


async def _judge(run: saga.SpeakerRun) -> None:
    """Each recorded row not judged yet, a page of the record at a time in each of the
    scope's namespaces, the sources of the page's rows read once: a row several blocks
    recorded is judged at its first."""
    test = _test(run)
    for ns in run.scope.namespaces:
        async for rows in run.recorded(speaker_items.PREVIEW_DERIVED, ns, limit=BATCH):
            todo: dict[str, list[_Pending]] = {}
            for stored, pending in sorted(_pending(rows).items()):
                done = await run.values(ITEM, stored, [p.key for p in pending])
                if left := [p for p in pending if p.key not in done]:
                    todo[stored] = left
            if not todo:
                continue
            sources = _Sources(run)
            await sources.load(s for left in todo.values() for p in left for s in p.sources)
            for stored, left in todo.items():
                await run.record(await _judged(run, stored, left, sources, test))


Test = Callable[[Sequence[str], frozenset[str]], bool]


def _test(run: saga.SpeakerRun) -> Test:
    """Whether texts are the person's for this erasure: a run of their words from the
    row's erased sources, or, with `include_naming_decisions`, a name of theirs."""
    needles: Needles = run.person.needles if run.scope.include_naming_decisions else frozenset()

    def test(texts: Sequence[str], hashes: frozenset[str]) -> bool:
        return sm.basis_of(run.org, texts, hashes, needles) is not None

    return test


async def _judged(
    run: saga.SpeakerRun, ns: str, rows: Sequence[_Pending], sources: _Sources, test: Test
) -> list[Item]:
    """The decision on each row of one stored namespace, as items: `erase`, `scrub` (with
    what goes), `keep`, `outside`, `gone` (no row stored) or `decision`. One of the
    person's own listed documents is kept: the rewrite takes their words from it. A row
    its writer deleted is judged on every stored version: erased whole when one meets the
    test, as the delete left them restorable, else kept."""
    reach = _in_reach(run, ns)
    documents = {p.key: derived_rows.parse_key(p.key)[1][1] for p in rows if p.kind == "document"}
    heads = await docs.derived_heads(run.org, ns, sorted(set(documents.values())))
    own = (
        set(await run.values(speaker_items.PREVIEW_DOC, ns, sorted(set(documents.values()))))
        if ns in run.scope.namespaces and documents
        else set()
    )
    keys = {p.key: cast(MemoryKey, derived_rows.parse_key(p.key)[1]) for p in rows}
    keys = {k: v for k, v in keys.items() if k not in documents}
    decisions = set(await run.values("decision", ns, [key_text(k) for k in keys.values()]))
    mheads = {
        h.key: h
        for h in await _heads_now(
            run.org, (await derived_rows.memory_heads_at(run.org, list(keys.values()))).values()
        )
    }
    out: list[Item] = []
    for p in rows:
        value: dict[str, Any] = {"kind": p.kind}
        erased = sources.erased(p.sources)
        hashes = sources.of(erased)
        if p.kind == "document":
            uri = documents[p.key]
            value["uri"] = uri
            head = heads.get(uri)
            if head is None:
                value["action"] = "gone"
            elif not erased or uri in own:
                value["action"] = "keep"
            else:
                deleted = head.superseded_at is not None
                texts = [head.title, head.content]
                if deleted:
                    texts += await _revision_texts(run.org, ns, uri, head.revision)
                if test(texts, hashes):
                    value["action"] = "erase" if reach else "outside"
                elif reach and not deleted:
                    value |= await _scrub_document(run, ns, uri, head.revision, hashes, test)
                else:
                    value["action"] = "keep"
        else:
            key = keys[p.key]
            mhead = mheads.get(key)
            if key_text(key) in decisions:
                value["action"] = "decision"
            elif mhead is None:
                value["action"] = "gone"
            elif not erased:
                value["action"] = "keep"
            elif test((await _memory_texts(run.org, mhead))[0], hashes):
                value["action"] = "erase" if reach else "outside"
            elif reach and not mhead.gone:
                named = [
                    [v.memory_id, v.version]
                    async for page in derived_rows.memory_versions(run.org, key)
                    for v in page
                    if v.version < mhead.version
                    and not v.redacted
                    and test((graph_holders.as_text(v.value),), hashes)
                ]
                value |= {"action": "scrub" if named else "keep", "versions": named}
            else:
                value["action"] = "keep"
        out.append((ITEM, ns, p.key, dumps(value)))
    return out


async def _scrub_document(
    run: saga.SpeakerRun, ns: str, uri: str, head: int, hashes: frozenset[str], test: Test
) -> dict[str, Any]:
    """A kept document's scrub: its revisions below the head that meet the test, and the
    versions their rows carry, read before any delete, so the census counts what the
    purge leaves."""
    named = [
        v.revision
        async for page in derived_rows.document_revisions(run.org, ns, uri, head)
        for v in page
        if test(v.texts, hashes)
    ]
    if not named:
        return {"action": "keep"}
    plan = await docs.revision_plan(run.org, ns, {uri: named})
    return {
        "action": "scrub" if plan.pairs else "keep",
        "revisions": [r for _u, r in plan.pairs],
        "versions": [v for _u, v in plan.vpairs],
        "parses": [v for _u, v in plan.ppairs],
    }


async def _apply(run: saga.SpeakerRun) -> set[str]:
    """Every recorded decision applied, a page of items at a time, held documents waited
    for: idempotent, so a resume or a replay applies them again. Answers the namespaces
    whose memories it changed."""
    touched: set[str] = set()
    async for rows in run.recorded(ITEM, None, limit=BATCH):
        by_ns: dict[str, list[tuple[str, dict[str, Any]]]] = defaultdict(list)
        for _k, ns, key, value in rows:
            by_ns[ns].append((key, _value(value)))
        for ns, items in sorted(by_ns.items()):
            touched |= await _apply_namespace(run, ns, items)
    return touched


async def _apply_namespace(
    run: saga.SpeakerRun, ns: str, items: Sequence[tuple[str, dict[str, Any]]]
) -> set[str]:
    reason = f"person erasure {run.erasure_id}"
    touched: set[str] = set()
    erase_docs = [
        (k, v) for k, v in items if v.get("kind") == "document" and v.get("action") == "erase"
    ]
    scrub_docs = [
        (k, v) for k, v in items if v.get("kind") == "document" and v.get("action") == "scrub"
    ]
    if erase_docs or scrub_docs:
        await _apply_documents(run, ns, erase_docs, scrub_docs)
    for key, v in items:
        if v.get("kind") == "document" or v.get("action") not in ("erase", "scrub"):
            continue
        mkey = cast(MemoryKey, derived_rows.parse_key(key)[1])
        if v["action"] == "erase":
            await derived_erasure.tombstone(run.org, mkey, trace=reason)
            # Oldest first, so a version's redaction scrubs its later copies with it.
            async for page in derived_rows.memory_versions(run.org, mkey):
                await derived_erasure.redact(
                    run.org,
                    [(x.memory_id, x.version) for x in page if not x.redacted],
                    reason=reason,
                    redacted_by=SPEAKER_ERASURE_ACTOR,
                )
        else:
            await derived_erasure.redact(
                run.org,
                [(str(m), int(n)) for m, n in v.get("versions") or ()],
                reason=reason,
                redacted_by=SPEAKER_ERASURE_ACTOR,
            )
        touched.add(target_of(ns))
    return touched


async def _apply_documents(
    run: saga.SpeakerRun,
    ns: str,
    erase: Sequence[tuple[str, dict[str, Any]]],
    scrub: Sequence[tuple[str, dict[str, Any]]],
) -> None:
    """The namespace's erased and scrubbed documents. One a hold covers now gets a wait
    row, then its item is rewritten `held`, so a later run leaves it to the release leg;
    one already `held` is left. The rest are erased whole or lose their named
    revisions."""
    held = await legal_holds.held_set(run.org, ns)
    todo = [(k, v) for k, v in (*erase, *scrub) if not v.get("held")]
    uris = sorted({str(v.get("uri") or "") for _k, v in todo} - {""})
    on_hold: dict[str, tuple[int, ...]] = {}
    if uris and not held.empty():
        found = await legal_holds.held_documents(run.org, ns, uris, held=held)
        on_hold = {u: ids for u, ids in found.items() if ids}
    for scope_type, group in ((WAIT_ERASE, erase), (WAIT_SCRUB, scrub)):
        now_held = [(k, v) for k, v in group if not v.get("held") and str(v["uri"]) in on_hold]
        await _wait(run, ns, scope_type, now_held, on_hold)
        await run.record([(ITEM, ns, k, dumps({**v, "held": True, "rev": 1})) for k, v in now_held])
        free = [v for _k, v in group if not v.get("held") and str(v["uri"]) not in on_hold]
        if scope_type == WAIT_ERASE:
            await _erase_documents(run, ns, [str(v["uri"]) for v in free], held)
        else:
            await _purge_revisions(
                run.org,
                ns,
                {str(v["uri"]): [int(r) for r in v.get("revisions") or ()] for v in free},
                erasure_id=run.erasure_id,
            )


async def _wait(
    run: saga.SpeakerRun,
    ns: str,
    scope_type: str,
    group: Sequence[tuple[str, dict[str, Any]]],
    on_hold: Mapping[str, tuple[int, ...]],
) -> None:
    """The wait rows of `group`'s documents, each with the holds covering it now and, for
    a scrub, the revisions its release deletes; a row already done stays done."""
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
        decision_keys=(
            {
                str(v["uri"]): [f"{REVISION_KEY}{int(r)}" for r in v.get("revisions") or ()]
                for _k, v in group
            }
            if scope_type == WAIT_SCRUB
            else None
        ),
    )


async def _erase_documents(
    run: saga.SpeakerRun, ns: str, uris: Sequence[str], held: HeldSet
) -> None:
    for page in saga._pages(sorted(uris)):
        res = await docs.erase_derived(run.org, ns, page, erasure_id=run.erasure_id, held=held)
        if res.left:
            raise saga.SpeakerPurgeIncomplete(
                f"{len(res.left)} derived documents wait for a purge to finish"
            )


async def _purge_revisions(
    org: str, ns: str, revisions: Mapping[str, Sequence[int]], *, erasure_id: str
) -> list[str]:
    """The named revisions of each document (address -> revisions) purged, `saga.PAGE`
    documents a call; answers the addresses that lost one."""
    uris = sorted(u for u, rs in revisions.items() if rs)
    purged: set[str] = set()
    for i in range(0, len(uris), saga.PAGE):
        plan = await docs.purge_revisions(
            org,
            ns,
            {u: revisions[u] for u in uris[i : i + saga.PAGE]},
            pass_id=erasure_id,
            actor=SPEAKER_ERASURE_ACTOR,
        )
        purged.update(u for u, _r in plan.pairs)
    return sorted(purged)


async def _counts(run: saga.SpeakerRun) -> dict[str, int]:
    """The step's counts, read from its record: rows erased and scrubbed by kind (a held
    document is counted erased only at its release, by `status_fields`), and those outside
    the reach."""
    out = dict.fromkeys(sm.DERIVED_COUNT_KEYS, 0)
    async for rows in run.recorded(ITEM, None, limit=BATCH):
        for *_r, value in rows:
            v = _value(value)
            action, kind = v.get("action"), str(v.get("kind") or "")
            if action == "outside":
                out["derived_outside_scope"] += 1
            elif action in ("erase", "scrub") and not v.get("held"):
                out[f"derived_{'erased' if action == 'erase' else 'scrubbed'}_{kind}"] += 1
    return out


# ============================================================
# The census
# ============================================================


async def residue(run: saga.SpeakerRun) -> dict[str, int]:
    """What the recorded decisions left, per census key `derived:<table>`, a page of the
    record at a time: an erased memory's versions still holding text and its head not
    tombstoned, a scrubbed one's named versions, an erased document's rows (`deleted_residue`
    of the removal the erasure wrote) and a scrubbed one's named revisions; under the
    Postgres authority, an erased or scrubbed memory's rows there too
    (`derived:pg:<table>`). Held documents are skipped: their hold keeps them until its
    release."""
    out: dict[str, int] = defaultdict(int)
    async for rows in run.recorded(ITEM, None, limit=BATCH):
        erased_docs: dict[str, list[str]] = defaultdict(list)
        scrubbed_docs: dict[str, dict[str, dict[str, Any]]] = defaultdict(dict)
        erased: list[MemoryKey] = []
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
                erased.append(mkey)
            else:
                scrubbed += [(mkey, str(m), int(n)) for m, n in v.get("versions") or ()]
        left = await derived_rows.memory_left(run.org, erased)
        left += await derived_rows.versions_left(run.org, scrubbed)
        heads = await derived_rows.memory_heads_at(run.org, erased)
        out["derived:loom.memory"] += left + sum(1 for h in heads.values() if not h.tombstoned)
        for table, n in (await derived_erasure.authority_left(run.org, erased, scrubbed)).items():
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


@dataclass(frozen=True, slots=True)
class DerivedFields:
    erased: dict[str, int]
    scrubbed: dict[str, int]
    outside: int
    held: list[tuple[str, str]]  # (namespace, address) still waiting, where readable

    @classmethod
    def of(cls, counts: Mapping[str, int], held: list[tuple[str, str]]) -> DerivedFields:
        """The saga's counts by kind, and `held`."""
        return cls(
            erased={k: int(counts.get(f"derived_erased_{k}", 0)) for k in sm.DERIVED_KINDS},
            scrubbed={k: int(counts.get(f"derived_scrubbed_{k}", 0)) for k in sm.DERIVED_KINDS},
            outside=int(counts.get("derived_outside_scope", 0)),
            held=held,
        )


async def status_fields(
    org: str, counts: Mapping[str, Mapping[str, int]]
) -> dict[str, DerivedFields]:
    """The receipt's derived fields of each person erasure of `counts` (erasure id -> its
    saga's counts), its wait rows read with every other's: the saga's counts, plus each
    held document erased at its hold's release and the held documents still waiting,
    both only in namespaces the caller administers (`hold_waits.admin_namespaces`); a held
    document the caller cannot read is neither named nor counted, before or after its
    release, and a kept one the release scrubs is neither. A done wait row outlives the
    receipt (`DONE_KEPT_DAYS`)."""
    out = {eid: DerivedFields.of(c, []) for eid, c in counts.items()}
    rows = [
        r
        for r in await waits_store.derived_waits(org, sorted(counts))
        if r["scope_type"] == WAIT_ERASE and str(r["erasure_id"]) in out
    ]
    if not rows:
        return out
    readable = await hold_waits.admin_namespaces(org, sorted({str(r["namespace"]) for r in rows}))
    for r in rows:
        ns, uri = str(r["namespace"]), str(r["source_uri"])
        if readable is None or ns not in readable:
            continue
        fields = out[str(r["erasure_id"])]
        if r["state"] == hold_waits.DONE:
            fields.erased["document"] += 1
        else:
            fields.held.append((ns, uri))
    return out


# ============================================================
# The release of a held derived document
# ============================================================


async def _held_now(org: str, namespace: str, uris: Sequence[str]) -> tuple[HeldSet, set[str]]:
    held = await legal_holds.held_set(org, namespace)
    if held.empty():
        return held, set()
    found = await legal_holds.held_documents(org, namespace, list(uris), held=held)
    return held, {u for u, ids in found.items() if ids}


async def release_erase(
    org: str,
    namespace: str,
    docs_: Sequence[str],
    *,
    erasure_id: str,
    rows: Sequence[Mapping[str, Any]],
) -> None:
    """A released hold's derived documents the erasure erases: each one no hold covers
    now erased whole. ReleaseLeft for those still held or left by the purge. Decision
    statements: a short read erases a document a hold still keeps."""
    with decision_reads():
        held, left = await _held_now(org, namespace, docs_)
        free = [u for u in docs_ if u not in left]
        for page in saga._pages(sorted(free)):
            res = await docs.erase_derived(org, namespace, page, erasure_id=erasure_id, held=held)
            left |= set(res.left)
    if free:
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
    names deleted from each one no hold covers now. ReleaseLeft for those still held.
    Decision statements, as `release_erase`."""
    revisions = {
        str(r["source_uri"]): [
            int(k.removeprefix(REVISION_KEY))
            for k in r.get("decision_keys") or ()
            if str(k).startswith(REVISION_KEY)
        ]
        for r in rows
    }
    with decision_reads():
        _held, left = await _held_now(org, namespace, docs_)
        purged = await _purge_revisions(
            org,
            namespace,
            {u: revisions.get(u, []) for u in docs_ if u not in left},
            erasure_id=erasure_id,
        )
    if purged:
        hold_waits.note_index_due(namespace)
    if left:
        raise hold_waits.ReleaseLeft(sorted(left))


hold_waits.RELEASE_RUNNERS[WAIT_ERASE] = hold_waits.ReleaseRunner(run=release_erase)
hold_waits.RELEASE_RUNNERS[WAIT_SCRUB] = hold_waits.ReleaseRunner(run=release_scrub)


__all__ = [
    "ITEM",
    "LISTED_MAX",
    "WAIT_ERASE",
    "WAIT_SCRUB",
    "BlockRows",
    "DerivedFields",
    "PreviewFinder",
    "finish_blocks",
    "holds_derived",
    "release_erase",
    "release_scrub",
    "residue",
    "status_fields",
    "step",
]
