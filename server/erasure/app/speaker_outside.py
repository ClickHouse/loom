"""A person erasure's copies left outside its reach (docs/architecture/speaker-erasure.md,
"Copies left outside").

A confirmation whose reach does not hold a decision or derived row that quotes the person
(or names them, with `include_naming_decisions`) leaves it, and records it in
`loom.speaker_outside_rows` with the person's hashes and the keyed runs of the person's
words in the row's own sources that it erases, as the preview recorded them and as they
read at the confirmation (`Runs`). The record keeps the row findable after those sources
are rewritten: a later preview of the person lists it where its caller administers
(`preview`), and a later confirmation whose reach holds it judges it against those runs,
needing no grant and whatever order the admins confirmed in (`held`), then marks it once
its step's writes are done (`mark`).

The confirmation also judges each decision of the preview record against the recorded
runs of its erased sources (`judge_decisions`): a source removed between the preview and
the confirmation still decides the decisions quoting it.
"""

from __future__ import annotations

import json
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
from typing import Any, Final

from server.erasure.api.models_speaker import SpeakerOutsideRow
from server.erasure.app import speaker_saga as saga
from server.erasure.domain import speaker_match as sm
from server.erasure.domain.person_hash import Needles, label_hashes, person_hash
from server.erasure.domain.speaker_match import Basis, HashedPerson
from server.erasure.store import derived_rows, outside_rows, speaker_items
from server.erasure.store.outside_rows import Left, OutsideRow
from server.erasure.store.speaker_items import decision_item, dumps, key_of, key_text
from server.knowledge.app import speaker_documents as docs
from server.memory.app import speaker_decisions
from server.memory.app.speaker_decisions import FoundDecision
from server.memory.domain.lineage import MemoryKey

JUDGED: Final = "outside"  # the saga's item kind of each recorded outside row it judged
PAGE: Final = 1_000  # not a setting: recorded outside rows one read takes
LISTED_MAX: Final = 500  # not a setting: recorded outside rows a preview lists
DECISION: Final = "decision"


def person_hashes(person: HashedPerson) -> list[str]:
    """What a recorded row keeps of the person: the hashes of their emails, chat member ids
    and upstream ids, or of their names when the erasure names them by no other one."""
    return sorted((person.emails | person.slack_ids | person.uids) or person.names)


def _lookup(person: HashedPerson) -> list[str]:
    """What a confirmation finds the person's recorded rows by: every identifier hash."""
    return sorted(person.emails | person.slack_ids | person.uids | person.names)


def _reach(run: saga.SpeakerRun) -> Sequence[str] | None:
    """The namespaces whose recorded rows the confirmation erases: the org's for an
    org-wide admin's (None), else the namespaces it names."""
    return None if run.scope.decisions_reach == "org" else run.scope.namespaces


def note_reached(run: saga.SpeakerRun, namespaces: Iterable[str]) -> None:
    """Add the namespaces where the saga erased or scrubbed a decision or derived row to
    its detail, which the receipt reads (`reached_namespaces`)."""
    reached = set(run.detail.get("reached") or ()) | set(namespaces)
    run.detail["reached"] = sorted(reached - set(run.scope.namespaces))


# ============================================================
# The keyed runs of the person's words in each erased item
# ============================================================


class Runs:
    """The keyed runs of the person's words in each item the confirmation erases, as the
    preview recorded them and as the item reads now, read once an item. `erased`: each
    namespace's items the selection erases (a listed item left out is not one)."""

    def __init__(self, run: saga.SpeakerRun, selections: Mapping[str, Mapping[str, Any]]):
        self.run = run
        self.selections = selections
        self.erased = {
            ns: frozenset(u for u, labels in sel.items() if labels)
            for ns, sel in selections.items()
        }
        self.cache: dict[tuple[str, str], frozenset[str]] = {}

    @classmethod
    async def load(cls, run: saga.SpeakerRun) -> Runs:
        return cls(run, {ns: dict(await run.selection(ns)) for ns in run.scope.namespaces})

    def erased_sources(self, sources: Iterable[tuple[str, str]]) -> list[tuple[str, str]]:
        """The (namespace, address) pairs of `sources` the confirmation erases."""
        return sorted(s for s in set(sources) if s[1] in self.erased.get(s[0], ()))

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


def basis_test(run: saga.SpeakerRun) -> Callable[[Sequence[str], Collection[str]], Basis | None]:
    """Why texts are the person's for this erasure: a run of their words from the row's
    erased sources, or, with `include_naming_decisions`, a name of theirs; None: neither."""
    needles: Needles = run.person.needles if run.scope.include_naming_decisions else frozenset()

    def test(texts: Sequence[str], hashes: Collection[str]) -> Basis | None:
        return sm.basis_of(run.org, texts, hashes, needles)

    return test


# ============================================================
# Recording, finding and marking
# ============================================================


async def record(run: saga.SpeakerRun, rows: Iterable[Left]) -> None:
    """The rows this confirmation leaves outside its reach, findable by a later preview.
    Before any write of their step: a resume judges and records them again."""
    left = list(rows)
    if left and not run.replay:
        await outside_rows.record(run.org, run.erasure_id, left, person_hashes(run.person))


async def held(run: saga.SpeakerRun, kinds: Collection[str]) -> AsyncIterator[list[OutsideRow]]:
    """The rows of `kinds` earlier erasures left of the person that this confirmation's
    reach holds and no confirmation judged yet, a page at a time, each recorded as judged
    (`JUDGED`) before it is answered, so its step marks it once its writes are done."""
    after: tuple[str, str, str] | None = None
    while rows := await outside_rows.for_person(
        run.org, _reach(run), _lookup(run.person), kinds=kinds, after=after, limit=PAGE
    ):
        await run.record(
            [
                (JUDGED, r.namespace, outside_rows.key_text(r.row_key, r.erasure_id), _kind(r))
                for r in rows
            ]
        )
        yield rows
        if len(rows) < PAGE:
            return
        after = rows[-1].key


def _kind(r: OutsideRow) -> str:
    return dumps({"kind": r.kind})


async def mark(run: saga.SpeakerRun, kinds: Collection[str]) -> None:
    """Every recorded row of `kinds` this saga judged marked removed by it: called once
    its step's writes are done, so no later preview lists a row it erased or kept."""
    async for rows in run.recorded(JUDGED, None, limit=PAGE):
        keys = [
            (ns, *outside_rows.key_of(key))
            for _k, ns, key, value in rows
            if json.loads(value or "{}").get("kind") in kinds
        ]
        await outside_rows.mark_removed(run.org, keys, run.erasure_id)


# ============================================================
# Decisions
# ============================================================


@dataclass
class _Left:
    """A decision this confirmation leaves: whether any judgement found it quoting, its
    erased sources and the runs already read."""

    quoting: bool = False
    sources: set[tuple[str, str]] = field(default_factory=set)
    runs: frozenset[str] = frozenset()


async def judge_decisions(run: saga.SpeakerRun, found: Iterable[tuple[str, FoundDecision]]) -> int:
    """The decisions this confirmation leaves outside its reach recorded, and the
    decisions it erases besides those `speaker.decisions` found through the person's
    current words recorded for its purge: each decision of the preview record judged
    against the recorded runs of its erased sources, and each decision earlier erasures
    left that its reach holds judged against the runs they recorded. `found`: the
    (document namespace, decision) pairs the step found outside the reach. Answers the
    decisions left. Not under replay: a recompute cannot see purged rows."""
    left: dict[MemoryKey, _Left] = defaultdict(_Left)
    for ns, f in found:
        one = left[f.key]
        one.quoting |= f.quoting
        one.sources.update((ns, u) for u in f.sources)
    runs = await Runs.load(run)
    test = basis_test(run)
    for ns in run.scope.namespaces:
        async for rows in run.recorded(speaker_items.PREVIEW_DERIVED, ns):
            await _judge_recorded(run, ns, rows, runs, test, left)
    async for outside in held(run, (DECISION,)):
        await _judge_held(run, outside, test)
    await record(
        run,
        [
            Left(
                namespace=k[0],
                row_key=key_text(k),
                kind=DECISION,
                basis="quotes" if one.quoting else "names",
                runs_sha256=one.runs | await runs.of(one.sources),
            )
            for k, one in sorted(left.items())
        ],
    )
    return len(left)


async def _judge_recorded(
    run: saga.SpeakerRun,
    ns: str,
    rows: Sequence[speaker_items.Item],
    runs: Runs,
    test: Callable[[Sequence[str], Collection[str]], Basis | None],
    left: dict[MemoryKey, _Left],
) -> None:
    """One page of the preview record's decisions of `ns`, each with an erased source,
    judged on that source's runs: those that quote the person (or name them, with the
    option) recorded for the purge in reach, the others noted left."""
    sources: dict[MemoryKey, list[tuple[str, str]]] = {}
    for _k, _ns, key, value in rows:
        v = json.loads(value or "{}")
        if v.get("kind") == DECISION:
            erased = runs.erased_sources((ns, str(s)) for s in v.get("source_keys") or ())
            if erased:
                sources[key_of(key)] = erased
    if not sources:
        return
    texts = await speaker_decisions.texts_of(run.org, list(sources))
    wanted: list[MemoryKey] = []
    for k, of in sorted(sources.items()):
        hashes = await runs.of(of)
        basis = test(texts[k], hashes) if k in texts else None
        if basis is None:
            continue
        if saga.in_reach(run.scope, k):
            wanted.append(k)
        else:
            one = left[k]
            one.quoting |= basis == "quotes"
            one.sources.update(of)
            one.runs |= hashes
    await run.record([decision_item(k) for k in wanted])


async def _judge_held(
    run: saga.SpeakerRun,
    rows: Sequence[OutsideRow],
    test: Callable[[Sequence[str], Collection[str]], Basis | None],
) -> None:
    """One page of the decisions earlier erasures left that this reach holds: each that
    still quotes the person by the runs recorded with it (or names them, with the option)
    recorded for the purge."""
    hashes: dict[MemoryKey, set[str]] = defaultdict(set)
    for r in rows:
        hashes[key_of(r.row_key)].update(r.runs_sha256)
    texts = await speaker_decisions.texts_of(run.org, list(hashes))
    await run.record(
        [
            decision_item(k)
            for k, h in sorted(hashes.items())
            if k in texts and saga.in_reach(run.scope, k) and test(texts[k], h) is not None
        ]
    )


# ============================================================
# The preview
# ============================================================


def preview_hashes(org: str, person: sm.ClearPerson) -> list[str]:
    """Every hash a recorded row may keep of the person a preview names."""
    return sorted(
        {person_hash(org, "email", e) for e in person.emails}
        | {person_hash(org, "slack_id", x) for x in person.slack_ids}
        | {person_hash(org, "uid", u) for u in person.uids}
        | set(label_hashes(org, person.names))
    )


@dataclass(frozen=True, slots=True)
class PreviewRows:
    """What a preview answers of the rows earlier erasures left."""

    rows: list[SpeakerOutsideRow]
    more: int  # past the list, or where the caller may not list them


async def preview(
    org: str,
    person: sm.ClearPerson,
    namespaces: Sequence[str] | None,
    may_admin: Callable[[str], Awaitable[bool]],
) -> PreviewRows:
    """The rows earlier erasures left of the person and no confirmation judged since, in
    `namespaces` (None: every namespace of the org, for an org-wide caller): those in
    namespaces the caller administers listed, at most LISTED_MAX, the rest counted."""
    hashes = preview_hashes(org, person)
    counts = await outside_rows.counts(org, namespaces, hashes)
    mine = [ns for ns in sorted(counts) if await may_admin(ns)]
    found = await outside_rows.listed(org, mine, hashes, limit=LISTED_MAX)
    rows = [_listed(r) for r in found]
    return PreviewRows(rows=rows, more=sum(counts.values()) - len(rows))


def _listed(r: outside_rows.Listed) -> SpeakerOutsideRow:
    if r.kind == DECISION:
        key = key_of(r.row_key)[4]
    else:
        key = derived_rows.parse_key(r.row_key)[1][-1]
    return SpeakerOutsideRow(
        kind=r.kind,  # type: ignore[arg-type]
        namespace=r.namespace,
        key=key,
        basis="quotes" if r.basis == "quotes" else "names",
    )


__all__ = [
    "DECISION",
    "JUDGED",
    "LISTED_MAX",
    "PreviewRows",
    "Runs",
    "basis_test",
    "held",
    "judge_decisions",
    "mark",
    "note_reached",
    "person_hashes",
    "preview",
    "preview_hashes",
    "record",
]
