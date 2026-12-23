"""A person erasure's derived rows (docs/architecture/speaker-erasure.md, "Derived rows"):
the documents, memories and shadow rows built from the person's items, found only through
the provenance they record (`derived_rows`), never by their text or a run's reads.

**Preview.** Each page of a namespace block hands its listed items to the block's
`PreviewFinder`, which finds the rows built from them and judges each one's current text
against the person's words in those of its sources the page read (`basis_of`). At the
block's end every row found is written to the preview record (`preview_derived`) with the
item addresses it records as its sources, whatever its state: `listed` (in a namespace
the caller administers; a shadow row only where the caller reads every namespace of its
label), `past_cap`, `outside`, or `kept` (it quotes and names nobody now). The
extractor's decisions are their own kind and never a derived row here.

**Confirmation** (`speaker.derived`, after `speaker.decisions`). Each recorded row is
judged against the person's words in those of its sources the confirmation erases, as the
preview recorded them and as they read now, never another item of the person's or a
left-out one. A row is erased with every version while its current text quotes them, or
names them with `include_naming_decisions`; a kept row's earlier versions that meet the
same test are scrubbed. Each decision is recorded (`derived` items) before any write, and
the writes are applied from the record, so a resume or a replay repeats them. A row
outside the erasure's reach is counted and left. A held document is left for its hold:
a wait row (`speaker_derived`, or `speaker_derived_scrub` with the revisions to delete)
that the release leg runs here.
"""

from __future__ import annotations

import json
import logging
from collections import defaultdict
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Final, cast

from server.auth import context as auth_context
from server.core import label_scope
from server.core.naming import is_shadow, shadow_of, target_of
from server.erasure.api.models_speaker import SpeakerDerivedRow
from server.erasure.app import hold_waits
from server.erasure.app import speaker_saga as saga
from server.erasure.domain import speaker_match as sm
from server.erasure.domain.person_hash import Needles
from server.erasure.domain.scope_sentences import DERIVED_LINE, HELD_SENTENCE
from server.erasure.domain.speaker_match import Basis, DerivedKind
from server.erasure.store import derived_rows, speaker_items
from server.erasure.store import hold_waits as waits_store
from server.erasure.store.speaker_items import Item, dumps, key_of
from server.knowledge.app import legal_holds
from server.knowledge.app import speaker_documents as docs
from server.knowledge.domain.legal_holds import HeldSet
from server.knowledge.domain.speaker_text import SPEAKER_ERASURE_ACTOR
from server.memory.app import derived_erasure
from server.memory.domain.lineage import MemoryKey

log = logging.getLogger(__name__)

LISTED_MAX: Final = 500  # not a setting: derived rows listed of each kind, as decisions
SUMMARY_CHARS: Final = 200  # not a setting: wire contract of a listed row's summary
BATCH: Final = 200  # not a setting: recorded rows one judgement or apply takes
ITEM: Final = "derived"  # the saga's item kind of each judged row
WAIT_ERASE: Final = "speaker_derived"
WAIT_SCRUB: Final = "speaker_derived_scrub"
REVISION_KEY: Final = "revision:"  # a scrub wait's revisions, in its `decision_keys`
COUNT_KEYS: Final = sm.DERIVED_COUNT_KEYS


def _path(sources: Collection[str]) -> str:
    """How a row links to the person's items: the relation and the first item it names."""
    first = min(sources) if sources else ""
    return f"derived_from {first}" if first else "derived_from"


def _summary(texts: Sequence[str]) -> str:
    return next((t for t in texts if t.strip()), "")[:SUMMARY_CHARS]


# ============================================================
# The preview
# ============================================================


@dataclass
class _Found:
    """A derived row one block found, merged across its pages."""

    kind: DerivedKind
    namespace: str  # as stored: a shadow row's shadow
    address: str  # a document's address, a memory's key
    memory_id: str
    identity: MemoryKey | None
    label_set_id: int
    summary: str
    quoting: bool = False
    naming: bool = False
    sources: set[str] = field(default_factory=set)

    @property
    def basis(self) -> Basis | None:
        return "quotes" if self.quoting else "names" if self.naming else None


@dataclass(frozen=True, slots=True)
class BlockRows:
    """What a block answers and records of its derived rows."""

    listed: list[SpeakerDerivedRow]
    more: int
    outside: int
    record: list[Item]


@dataclass
class PreviewFinder:
    """One namespace block's derived rows as its pages find them."""

    org: str
    namespace: str
    needles: Needles
    found: dict[str, _Found] = field(default_factory=dict)  # record key ->
    _shadows: dict[str, frozenset[int]] = field(default_factory=dict)

    async def page(self, runs: Mapping[str, set[tuple[str, ...]]], listed: Iterable[str]) -> None:
        """The rows built from the page's listed items (`listed`), each judged against
        the person's runs of words in those of its sources (`runs`, address -> runs)."""
        uris = sorted(set(listed))
        if not uris:
            return
        hashes = {u: sm.quote_run_hashes(self.org, runs.get(u, set())) for u in uris}
        await self._documents(uris, hashes)
        await self._memories(uris, hashes)

    async def _documents(self, uris: list[str], hashes: Mapping[str, frozenset[str]]) -> None:
        own = set(uris)
        by_doc: dict[tuple[str, str], set[str]] = defaultdict(set)
        for link in await derived_rows.documents_from(
            self.org, [(self.namespace, u) for u in uris]
        ):
            # One of the person's own listed items is rewritten, never erased as derived.
            if link.namespace == self.namespace and link.source_uri in own:
                continue
            by_doc[(link.namespace, link.source_uri)].add(link.item_uri)
        by_ns: dict[str, list[str]] = defaultdict(list)
        for ns, uri in by_doc:
            by_ns[ns].append(uri)
        for ns, page in sorted(by_ns.items()):
            for uri, row in (await docs.derived_heads(self.org, ns, page)).items():
                texts = (row.title, row.content)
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

    async def _memories(self, uris: list[str], hashes: Mapping[str, frozenset[str]]) -> None:
        edges = await derived_rows.memory_edges(self.org, uris)
        sources: dict[tuple[str, str], set[str]] = defaultdict(set)
        for e in edges:
            sources[(e.namespace, e.memory_key)].add(e.item_uri)
        for h in await derived_rows.memory_heads(self.org, edges):
            if h.gone:
                continue
            kind: DerivedKind = "shadow" if is_shadow(h.namespace) else "memory"
            self._take(
                _Found(
                    kind=kind,
                    namespace=h.namespace,
                    address=h.memory_key,
                    memory_id=h.memory_id,
                    identity=h.key,
                    label_set_id=h.label_set_id,
                    summary=_summary((h.value,)),
                ),
                derived_rows.memory_key_text(kind, h.key),
                (h.value,),
                sources[(target_of(h.namespace), h.memory_key)],
                hashes,
            )

    def _take(
        self,
        row: _Found,
        key: str,
        texts: Sequence[str],
        sources: Collection[str],
        hashes: Mapping[str, frozenset[str]],
    ) -> None:
        runs = frozenset().union(*(hashes.get(s, frozenset()) for s in sources))
        basis = sm.basis_of(self.org, texts, runs, self.needles)
        found = self.found.setdefault(key, row)
        found.quoting |= basis == "quotes"
        found.naming |= basis == "names"
        found.sources.update(sources)

    async def _readable(self, target: str, label_set_id: int) -> bool:
        """Whether the caller reads every namespace of the shadow row's label: its label
        set is one the request may read in the target's shadow. No caller hides nothing."""
        if auth_context.current_auth() is None:
            return True
        ids = self._shadows.get(target)
        if ids is None:
            scope = await label_scope.scope(self.org, [target])
            ids = self._shadows[target] = frozenset(scope.shadows.get(shadow_of(target), ()))
        return label_set_id in ids

    async def finish(
        self, decisions: Collection[MemoryKey], may_admin: Callable[[str], Awaitable[bool]]
    ) -> BlockRows:
        """The block's listed rows, its counts past the cap and outside the caller's
        reach, and one preview record row per row found that is not a decision."""
        skip = set(decisions)
        listed: list[SpeakerDerivedRow] = []
        per_kind: dict[str, int] = defaultdict(int)
        more = outside = 0
        record: list[Item] = []
        for key, f in sorted(self.found.items()):
            if f.identity is not None and f.identity in skip:
                continue
            target = target_of(f.namespace)
            reach = await may_admin(target) and (
                not is_shadow(f.namespace) or await self._readable(target, f.label_set_id)
            )
            basis = f.basis
            if basis is None:
                state = "kept"
            elif not reach:
                state, outside = "outside", outside + 1
            elif per_kind[f.kind] < LISTED_MAX:
                state = "listed"
                per_kind[f.kind] += 1
                listed.append(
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
                state, more = "past_cap", more + 1
            value = {
                "kind": f.kind,
                "basis": basis or "",
                "state": state,
                "reach": reach,
                "namespace": f.namespace,
                "source_keys": sorted(f.sources),
                "path": _path(f.sources),
            }
            record.append((speaker_items.PREVIEW_DERIVED, self.namespace, key, dumps(value)))
        return BlockRows(listed=listed, more=more, outside=outside, record=record)


# ============================================================
# The rollout gate
# ============================================================


async def lists_derived(org: str, preview_id: str, namespaces: Sequence[str]) -> bool:
    """Whether the preview record lists a derived row other than a decision in any of
    `namespaces`: a page of its derived rows at a time, stopping at the first."""
    for ns in namespaces:
        after: str | None = None
        while rows := await speaker_items.preview_page(
            org, preview_id, speaker_items.PREVIEW_DERIVED, ns, after, speaker_items.WRITE_PAGE
        ):
            if any(_kind_of(value) in sm.DERIVED_KINDS for _k, _n, _key, value in rows):
                return True
            if len(rows) < speaker_items.WRITE_PAGE:
                break
            after = rows[-1][2]
    return False


def _kind_of(value: str) -> str:
    try:
        return str(json.loads(value or "{}").get("kind") or "")
    except (ValueError, AttributeError):
        return ""


# ============================================================
# speaker.derived
# ============================================================


@dataclass
class _Pending:
    """A recorded derived row of the preview, its sources merged across the blocks that
    found it."""

    kind: DerivedKind
    namespace: str
    key: str
    sources: set[tuple[str, str]] = field(default_factory=set)  # (item namespace, address)


class _Runs:
    """The keyed runs of the person's words in each erased item, as the preview recorded
    them and as the item reads now, read once an item."""

    def __init__(self, run: saga.SpeakerRun, selections: Mapping[str, Mapping[str, Any]]):
        self.run = run
        self.selections = selections
        self.cache: dict[tuple[str, str], frozenset[str]] = {}

    async def of(self, sources: Iterable[tuple[str, str]]) -> frozenset[str]:
        wanted = sorted(set(sources))
        missing = [s for s in wanted if s not in self.cache]
        by_ns: dict[str, list[str]] = defaultdict(list)
        for ns, uri in missing:
            by_ns[ns].append(uri)
        for ns, uris in sorted(by_ns.items()):
            await self._read(ns, uris)
        return frozenset().union(*(self.cache.get(s, frozenset()) for s in wanted))

    async def _read(self, ns: str, uris: list[str]) -> None:
        run, sel = self.run, self.selections.get(ns, {})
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
                self.cache[(ns, uri)] = frozenset(hashes)


def _recorded_runs(value: str | None) -> list[str]:
    try:
        return [str(h) for h in json.loads(value or "{}").get("runs") or ()]
    except (ValueError, AttributeError):
        return []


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


async def _decision_keys(run: saga.SpeakerRun) -> set[MemoryKey]:
    out: set[MemoryKey] = set()
    async for rows in run.recorded("decision", None, limit=saga.DECISION_BATCH):
        out.update(key_of(key) for _k, _n, key, _v in rows)
    return out


async def _pending(run: saga.SpeakerRun) -> dict[tuple[str, str], _Pending]:
    out: dict[tuple[str, str], _Pending] = {}
    for ns in run.scope.namespaces:
        async for rows in run.recorded(speaker_items.PREVIEW_DERIVED, ns):
            for _k, _ns, key, value in rows:
                v = json.loads(value or "{}")
                kind = str(v.get("kind") or "")
                if kind not in sm.DERIVED_KINDS:
                    continue
                stored = str(v.get("namespace") or "")
                p = out.setdefault((stored, key), _Pending(kind, stored, key))
                p.sources.update((ns, str(s)) for s in v.get("source_keys") or ())
    return out


async def _judge(run: saga.SpeakerRun) -> None:
    selections = {ns: dict(await run.selection(ns)) for ns in run.scope.namespaces}
    erased = {
        ns: frozenset(u for u, labels in sel.items() if labels) for ns, sel in selections.items()
    }
    runs = _Runs(run, selections)
    decisions = await _decision_keys(run)
    pending = await _pending(run)
    by_ns: dict[str, list[_Pending]] = defaultdict(list)
    for p in pending.values():
        by_ns[p.namespace].append(p)
    for ns, rows in sorted(by_ns.items()):
        rows.sort(key=lambda p: p.key)
        for i in range(0, len(rows), BATCH):
            batch = rows[i : i + BATCH]
            done = await run.values(ITEM, ns, [p.key for p in batch])
            todo = [p for p in batch if p.key not in done]
            if todo:
                await run.record(await _judged(run, ns, todo, erased, runs, decisions))


def _test(run: saga.SpeakerRun) -> Callable[[Sequence[str], frozenset[str]], bool]:
    """Whether texts are the person's for this erasure: a run of their words from the
    row's erased sources, or, with `include_naming_decisions`, a name of theirs."""
    needles: Needles = run.person.needles if run.scope.include_naming_decisions else frozenset()

    def test(texts: Sequence[str], hashes: frozenset[str]) -> bool:
        return sm.basis_of(run.org, texts, hashes, needles) is not None

    return test


async def _judged(
    run: saga.SpeakerRun,
    ns: str,
    rows: Sequence[_Pending],
    erased: Mapping[str, frozenset[str]],
    runs: _Runs,
    decisions: set[MemoryKey],
) -> list[Item]:
    """The decision on each row of one stored namespace, as items: `erase`, `scrub` (with
    what goes), `keep`, `outside`, `gone` (nothing left to judge) or `decision`."""
    test = _test(run)
    reach = _in_reach(run, ns)
    out: list[Item] = []
    documents = [p for p in rows if p.kind == "document"]
    heads = (
        await docs.derived_heads(
            run.org, ns, [derived_rows.parse_key(p.key)[1][1] for p in documents]
        )
        if documents
        else {}
    )
    memories = [p for p in rows if p.kind != "document"]
    keys = {p.key: cast(MemoryKey, derived_rows.parse_key(p.key)[1]) for p in memories}
    mheads = await derived_rows.memory_heads_at(run.org, list(keys.values())) if keys else {}
    for p in rows:
        value: dict[str, Any] = {"kind": p.kind}
        sources = [(i_ns, u) for i_ns, u in sorted(p.sources) if u in erased.get(i_ns, ())]
        if p.kind == "document":
            uri = derived_rows.parse_key(p.key)[1][1]
            value["uri"] = uri
            head = heads.get(uri)
            if head is None:
                value["action"] = "gone"
            elif not sources:
                value["action"] = "keep"
            else:
                hashes = await runs.of(sources)
                if test((head.title, head.content), hashes):
                    value |= {"action": "erase" if reach else "outside", "doc_id": head.doc_id}
                elif reach:
                    revs = await derived_rows.document_revisions(run.org, ns, uri, head.revision)
                    named = [v.revision for v in revs if test(v.texts, hashes)]
                    value |= await _scrub_document(run, ns, uri, named)
                else:
                    value["action"] = "keep"
        else:
            key = keys[p.key]
            mhead = mheads.get(key)
            if key in decisions:
                value["action"] = "decision"
            elif mhead is None or mhead.gone:
                value["action"] = "gone"
            elif not sources:
                value["action"] = "keep"
            else:
                hashes = await runs.of(sources)
                if test((mhead.value,), hashes):
                    value["action"] = "erase" if reach else "outside"
                elif reach:
                    named_versions = [
                        [v.memory_id, v.version]
                        for v in await derived_rows.memory_versions(run.org, key)
                        if v.version < mhead.version and not v.redacted and test((v.value,), hashes)
                    ]
                    value["action"] = "scrub" if named_versions else "keep"
                    value["versions"] = named_versions
                else:
                    value["action"] = "keep"
        out.append((ITEM, ns, p.key, dumps(value)))
    return out


async def _scrub_document(
    run: saga.SpeakerRun, ns: str, uri: str, named: Sequence[int]
) -> dict[str, Any]:
    """A kept document's scrub: the revisions that go and the versions their rows carry,
    read before any delete, so the census counts what the purge leaves."""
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
            by_ns[ns].append((key, json.loads(value or "{}")))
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
            versions = [
                (x.memory_id, x.version)
                for x in await derived_rows.memory_versions(run.org, mkey)
                if not x.redacted
            ]
        else:
            versions = [(str(m), int(n)) for m, n in v.get("versions") or ()]
        await derived_erasure.redact(
            run.org, versions, reason=reason, redacted_by=SPEAKER_ERASURE_ACTOR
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
                run, ns, {str(v["uri"]): [int(r) for r in v.get("revisions") or ()] for v in free}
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
    run: saga.SpeakerRun, ns: str, revisions: Mapping[str, Sequence[int]]
) -> None:
    wanted = {u: rs for u, rs in revisions.items() if rs}
    uris = sorted(wanted)
    for i in range(0, len(uris), saga.PAGE):
        await docs.purge_revisions(
            run.org,
            ns,
            {u: wanted[u] for u in uris[i : i + saga.PAGE]},
            pass_id=run.erasure_id,
            actor=SPEAKER_ERASURE_ACTOR,
        )


async def _counts(run: saga.SpeakerRun) -> dict[str, int]:
    """The step's counts, read from its record: rows erased and scrubbed by kind (a held
    document is counted erased only at its release, by `status_fields`), and those outside
    the reach."""
    out = dict.fromkeys(COUNT_KEYS, 0)
    async for rows in run.recorded(ITEM, None, limit=BATCH):
        for _k, _ns, _key, value in rows:
            v = json.loads(value or "{}")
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
    """What the recorded decisions left, per census key `derived:<table>`: an erased
    memory's versions still holding text and a live head, a scrubbed one's named versions,
    an erased document's rows (`deleted_residue`) and a scrubbed one's named revisions.
    Held documents are skipped: their hold keeps them until its release."""
    out: dict[str, int] = defaultdict(int)
    async for rows in run.recorded(ITEM, None, limit=BATCH):
        erased_docs: dict[str, dict[str, str]] = defaultdict(dict)
        for _k, ns, key, value in rows:
            v = json.loads(value or "{}")
            action, kind = v.get("action"), v.get("kind")
            if action not in ("erase", "scrub") or v.get("held"):
                continue
            if kind == "document":
                uri = str(v.get("uri") or "")
                if action == "erase":
                    erased_docs[ns][uri] = str(v.get("doc_id") or "")
                    continue
                plan = docs.revision_plan_of(
                    {uri: v.get("revisions") or ()},
                    {uri: v.get("versions") or ()},
                    {uri: v.get("parses") or ()},
                )
                for table, n in (await docs.revision_residue(run.org, ns, plan)).items():
                    out[f"derived:{table}"] += n
                continue
            mkey = cast(MemoryKey, derived_rows.parse_key(key)[1])
            if action == "erase":
                out["derived:loom.memory"] += await derived_rows.memory_left(run.org, mkey)
                versions = await derived_rows.memory_versions(run.org, mkey)
                out["derived:loom.memory"] += int(bool(versions) and not versions[-1].tombstoned)
            else:
                pairs = [(str(m), int(n)) for m, n in v.get("versions") or ()]
                out["derived:loom.memory"] += await derived_rows.memory_left(run.org, mkey, pairs)
        for ns, by_uri in sorted(erased_docs.items()):
            for table, n in (await docs.derived_residue(run.org, ns, by_uri)).items():
                out[f"derived:{table.removeprefix('versions:')}"] += n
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


async def status_fields(org: str, erasure_id: str, counts: Mapping[str, int]) -> DerivedFields:
    """The receipt's derived fields: the saga's counts, plus each held document erased at
    its hold's release and the held documents still waiting, both only in namespaces the
    caller administers (`hold_waits.admin_namespaces`); a held document the caller cannot
    read is neither named nor counted, before or after its release, and a kept one the
    release scrubs is neither."""
    erased: dict[str, int] = {
        k: int(counts.get(f"derived_erased_{k}", 0)) for k in sm.DERIVED_KINDS
    }
    scrubbed: dict[str, int] = {
        k: int(counts.get(f"derived_scrubbed_{k}", 0)) for k in sm.DERIVED_KINDS
    }
    held: list[tuple[str, str]] = []
    rows = [
        r for r in await waits_store.derived_waits(org, erasure_id) if r["scope_type"] == WAIT_ERASE
    ]
    if rows:
        readable = await hold_waits.admin_namespaces(
            org, sorted({str(r["namespace"]) for r in rows})
        )
        for r in rows:
            ns, uri = str(r["namespace"]), str(r["source_uri"])
            if readable is None or ns not in readable:
                continue
            if r["state"] == hold_waits.DONE:
                erased["document"] += 1
            else:
                held.append((ns, uri))
    return DerivedFields(
        erased=erased,
        scrubbed=scrubbed,
        outside=int(counts.get("derived_outside_scope", 0)),
        held=held,
    )


RECEIPT_LINES: Final = {"held_sentence": HELD_SENTENCE, "derived_line": DERIVED_LINE}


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
    now erased whole. ReleaseLeft for those still held or left by the purge."""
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
    names deleted from each one no hold covers now. ReleaseLeft for those still held."""
    _held, left = await _held_now(org, namespace, docs_)
    revisions = {
        str(r["source_uri"]): [
            int(k.removeprefix(REVISION_KEY))
            for k in r.get("decision_keys") or ()
            if str(k).startswith(REVISION_KEY)
        ]
        for r in rows
    }
    free = {u: revisions.get(u, []) for u in docs_ if u not in left}
    uris = sorted(u for u, rs in free.items() if rs)
    for i in range(0, len(uris), saga.PAGE):
        await docs.purge_revisions(
            org,
            namespace,
            {u: free[u] for u in uris[i : i + saga.PAGE]},
            pass_id=erasure_id,
            actor=SPEAKER_ERASURE_ACTOR,
        )
    if uris:
        hold_waits.note_index_due(namespace)
    if left:
        raise hold_waits.ReleaseLeft(sorted(left))


hold_waits.RELEASE_RUNNERS[WAIT_ERASE] = hold_waits.ReleaseRunner(run=release_erase)
hold_waits.RELEASE_RUNNERS[WAIT_SCRUB] = hold_waits.ReleaseRunner(run=release_scrub)


__all__ = [
    "COUNT_KEYS",
    "ITEM",
    "LISTED_MAX",
    "RECEIPT_LINES",
    "WAIT_ERASE",
    "WAIT_SCRUB",
    "BlockRows",
    "DerivedFields",
    "PreviewFinder",
    "lists_derived",
    "release_erase",
    "release_scrub",
    "residue",
    "status_fields",
    "step",
]
