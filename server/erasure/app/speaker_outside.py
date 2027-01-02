"""A person erasure's copies left outside its reach (docs/architecture/speaker-erasure.md,
"Copies left outside").

A confirmation whose reach does not hold a decision or derived row that quotes the person
(or names them, with `include_naming_decisions`) leaves it, and records it in
`loom.speaker_outside_rows` with the person's hashes and the keyed hashes of the person's
words the row holds: its runs of words from its own sources that the confirmation erases,
as the preview recorded them and as they read at the confirmation (`speaker_saga.Runs`),
and for a decision its whole quotes of the person's turns, which may be shorter than a
run. A decision there that quotes or names the person in any version is recorded whatever
the request asks: one the erasure would keep with the person removed still holds their
words or keys. Each row is recorded in the saga's items first, so a resume, and a replay
after a restore (`restore`), write it again at the version first written. The record
keeps the row findable after those sources are rewritten: a later preview of the person
lists it where its caller administers, a row stored in a derived shadow only where the
caller reads every namespace of its label (`preview`), and a later confirmation whose
reach holds it judges it against those hashes, needing no grant and whatever order the
admins confirmed in (`held`), then marks it once its step's writes are done (`mark`).

The confirmation also judges each decision of the preview record against the recorded
runs of its erased sources, version by version (`judge_decisions`): a source removed
between the preview and the confirmation still decides the decisions quoting it.
"""

from __future__ import annotations

import time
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
from typing import TYPE_CHECKING, Any, Final, cast, get_args

from server.auth import context as auth_context
from server.core import label_scope
from server.core.background import bounded_gather
from server.core.ch import decision_reads
from server.core.naming import is_shadow, shadow_of, target_of
from server.erasure.api.models_speaker import OutsideKind, SpeakerOutsideRow
from server.erasure.domain import speaker_match as sm
from server.erasure.domain.person_hash import Needles
from server.erasure.domain.receipts import note_outside_recorded
from server.erasure.domain.scopes import in_reach
from server.erasure.domain.speaker_match import Basis, HashedPerson
from server.erasure.store import derived_rows, outside_rows, speaker_items
from server.erasure.store.outside_rows import Left, OutsideRow
from server.erasure.store.speaker_items import decision_item, dumps, key_of, key_text, loads
from server.memory.app import speaker_decisions
from server.memory.app.speaker_decisions import FoundDecision
from server.memory.domain.decision_verdicts import version_texts
from server.memory.domain.decision_versions import VersionRead
from server.memory.domain.lineage import MemoryKey

if TYPE_CHECKING:  # the saga imports this module
    from server.erasure.app import speaker_saga as saga

JUDGED: Final = "outside_judged"  # the saga's item kind of each earlier erasure's row it judged
LEFT: Final = "outside_left"  # the saga's item kind of each row it left outside its reach
PAGE: Final = 1_000  # not a setting: recorded outside rows one read takes
LISTED_MAX: Final = 500  # not a setting: recorded outside rows a preview lists
ADMIN_CHECKS: Final = 16  # not a setting: grant reads a preview awaits at once
DECISION: Final = "decision"
_KINDS: Final = frozenset(get_args(OutsideKind))


def person_hashes(person: HashedPerson) -> list[str]:
    """What a recorded row keeps of the person, and what a later confirmation finds the
    rows by: the hashes of their emails, chat member ids and upstream ids, and of their
    names when the erasure names them by no email or chat member id. A preview looks a
    row up by an upstream id only where one of its blocks matches the id, so a row left by
    an erasure by names and upstream ids keeps the names too. A name finds a row only for
    a request that gives no email or chat member id either, so never for a request for
    someone else of that name that gives one."""
    named = person.emails | person.slack_ids
    return sorted(named | person.uids | (frozenset() if named else person.names))


def _reach(run: saga.SpeakerRun) -> Sequence[str] | None:
    """The namespaces whose recorded rows the confirmation erases: the org's for an
    org-wide admin's (None), else the namespaces it names and the mirrors it includes."""
    return None if run.scope.decisions_reach == "org" else run.namespaces


def note_reached(run: saga.SpeakerRun, namespaces: Iterable[str]) -> None:
    """Add the namespaces where the saga erased or scrubbed a decision or derived row to
    its detail, which the receipt reads (`reached_namespaces`)."""
    reached = set(run.detail.get("reached") or ()) | set(namespaces)
    run.detail["reached"] = sorted(reached - set(run.scope.namespaces))


# ============================================================
# Judging a row's texts
# ============================================================


Test = Callable[[Sequence[str], Collection[str]], Basis | None]


def basis_test(run: saga.SpeakerRun) -> Test:
    """Why texts are the person's for this erasure: a run of their words from the row's
    erased sources, or, with `include_naming_decisions`, a name of theirs; None: neither."""
    needles: Needles = run.person.needles if run.scope.include_naming_decisions else frozenset()

    def test(texts: Sequence[str], hashes: Collection[str]) -> Basis | None:
        return sm.basis_of(run.org, texts, hashes, needles)

    return test


def _decision_basis(
    org: str, texts: Sequence[str], hashes: Collection[str], needles: Needles
) -> Basis | None:
    """Why a decision's texts are the person's: `sm.basis_of`, and a text of it that is,
    whole, a recorded quote of the person's turn (`sm.quote_hashes`) quotes them too,
    however few its words."""
    if hashes and not sm.quote_hashes(org, texts).isdisjoint(hashes):
        return "quotes"
    return sm.basis_of(org, texts, hashes, needles)


# ============================================================
# Recording, finding and marking
# ============================================================


async def record(run: saga.SpeakerRun, rows: Iterable[Left]) -> None:
    """The rows this confirmation leaves outside its reach, findable by a later preview:
    each in the saga's items (`LEFT`), which both stores keep, then in the table. Before
    any write of their step: a resume judges and records them again, each row an earlier
    run recorded at the version its item holds, so a later erasure's mark of it still
    wins. Never under replay, which writes them again from the items (`restore`)."""
    left = list(rows)
    if not left:
        return
    first = await _recorded_versions(run, left)
    now = time.time_ns()
    versioned = [(r, first.get((r.namespace, r.row_key), now)) for r in left]
    await run.record([(LEFT, r.namespace, r.row_key, _left_value(r, v)) for r, v in versioned])
    await _write(run, versioned)


async def _recorded_versions(
    run: saga.SpeakerRun, left: Sequence[Left]
) -> dict[tuple[str, str], int]:
    """(namespace, row key) -> the version an earlier run of this saga recorded the row
    at, read from its items PAGE keys at a time."""
    by_ns: dict[str, set[str]] = defaultdict(set)
    for r in left:
        by_ns[r.namespace].add(r.row_key)
    out: dict[tuple[str, str], int] = {}
    for ns, keys in sorted(by_ns.items()):
        ordered = sorted(keys)
        for i in range(0, len(ordered), PAGE):
            for key, value in (await run.values(LEFT, ns, ordered[i : i + PAGE])).items():
                out[(ns, key)] = int(loads(value)["version"])
    return out


async def _write(run: saga.SpeakerRun, rows: Iterable[tuple[Left, int]]) -> None:
    """Each row written to the table at its version, one insert a version."""
    by_version: dict[int, list[Left]] = defaultdict(list)
    for r, version in rows:
        by_version[version].append(r)
    person = person_hashes(run.person)
    for version, left in sorted(by_version.items()):
        await outside_rows.record(run.org, run.erasure_id, left, person, version=version)


def _left_value(r: Left, version: int) -> str:
    """A left row's item: what `restore` writes again, a per-item row's flag and mirror
    line included."""
    value: dict[str, Any] = {
        "kind": r.kind,
        "basis": r.basis,
        "label_set_id": r.label_set_id,
        "runs": sorted(r.runs_sha256),
        "version": version,
    }
    if r.per_item:
        value |= {"per_item": True, "mirror_line": r.mirror_line}
    return dumps(value)


async def note_recorded(run: saga.SpeakerRun, step: str, kinds: Collection[str]) -> None:
    """The rows of `kinds` this saga recorded as left (`LEFT` items) counted into its
    detail under `step`, which the receipt reports (`receipts.outside_left`): never a
    per-item row, which no later preview lists and only its mirror line counts. Decision
    statements: a short read reports fewer copies recorded than a later preview lists."""
    rows = 0
    with decision_reads():
        async for items in run.recorded(LEFT, None, limit=PAGE):
            rows += sum(
                1
                for *_i, value in items
                if (v := loads(value)).get("kind") in kinds and not v.get("per_item")
            )
    note_outside_recorded(run.detail, step, rows)


async def restore(run: saga.SpeakerRun, kinds: Collection[str]) -> None:
    """Under replay only, after a restore of ClickHouse: the rows of `kinds` this saga
    left written again from its items, each at the version it was first written at, so a
    later erasure's mark of it still wins. Decision statements: a short read leaves a row
    no later preview finds."""
    with decision_reads():
        async for items in run.recorded(LEFT, None, limit=PAGE):
            rows: list[tuple[Left, int]] = []
            for _k, ns, key, value in items:
                v = loads(value)
                if v.get("kind") in kinds:
                    runs = frozenset(str(h) for h in v.get("runs") or ())
                    basis, label = str(v.get("basis") or ""), int(v.get("label_set_id") or 0)
                    per_item, line = bool(v.get("per_item")), str(v.get("mirror_line") or "")
                    left = Left(ns, key, str(v["kind"]), basis, runs, label, per_item, line)
                    rows.append((left, int(v["version"])))
            await _write(run, rows)


async def held(run: saga.SpeakerRun, kinds: Collection[str]) -> AsyncIterator[list[OutsideRow]]:
    """The rows of `kinds` earlier erasures left of the person that this confirmation's
    reach holds and no confirmation judged yet, a page at a time, each recorded as judged
    (`JUDGED`) before it is answered, so its step marks it once its writes are done."""
    after: tuple[str, str, str] | None = None
    while rows := await outside_rows.for_person(
        run.org, _reach(run), person_hashes(run.person), kinds=kinds, after=after, limit=PAGE
    ):
        await run.record(
            [
                (
                    JUDGED,
                    r.namespace,
                    outside_rows.judged_item_key(r.row_key, r.erasure_id),
                    dumps({"kind": r.kind}),
                )
                for r in rows
            ]
        )
        yield rows
        if len(rows) < PAGE:
            return
        after = rows[-1].key


async def mark(run: saga.SpeakerRun, kinds: Collection[str]) -> None:
    """Every recorded row of `kinds` this saga judged marked removed by it: called once
    its step's writes are done, so no later preview lists a row it erased or kept.
    Decision statements: a short read leaves a judged row for a later preview to list."""
    with decision_reads():
        async for rows in run.recorded(JUDGED, None, limit=PAGE):
            keys = [
                (ns, *outside_rows.parse_judged_item_key(key))
                for _k, ns, key, value in rows
                if loads(value).get("kind") in kinds
            ]
            await outside_rows.mark_removed(run.org, keys, run.erasure_id)


# ============================================================
# Decisions
# ============================================================


@dataclass
class _LeftDecision:
    """A decision this confirmation leaves: whether any judgement found it quoting, its
    erased sources, and the hashes of the person's words it was found by (its whole quotes
    of their turns, its runs of their words), which no read of its sources gives back: the
    preview recorded no runs for a document past its list, or in an included mirror."""

    quoting: bool = False
    sources: set[tuple[str, str]] = field(default_factory=set)
    hashes: set[str] = field(default_factory=set)


async def judge_decisions(
    run: saga.SpeakerRun,
    found: Iterable[tuple[str, FoundDecision]],
    runs: Callable[[], saga.Runs],
) -> set[MemoryKey]:
    """The decisions this confirmation leaves outside its reach recorded, and the
    decisions in its reach besides those `speaker.decisions` found through the person's
    current words recorded for its judgement: each decision of the preview record judged
    against the recorded runs of its erased sources, and each decision earlier erasures
    left that its reach holds judged against the runs they recorded, version by version.
    `found`: the (document namespace, decision) pairs the step found outside the reach
    that quote or name the person, each with the person's words it was found by; `runs`:
    a page's reader of the runs of the person's words in its erased items. Answers the
    keys of the decisions left. Never under replay: a recompute cannot see purged rows.
    Decision statements: the step purges, keeps and records what they answer."""
    left: dict[MemoryKey, _LeftDecision] = defaultdict(_LeftDecision)
    for ns, f in found:
        one = left[f.key]
        one.quoting |= f.quoting
        one.sources.update((ns, u) for u in f.sources)
        one.hashes |= sm.quote_hashes(run.org, [text for _uri, text in f.turn_quotes])
        one.hashes |= sm.quote_run_hashes(run.org, f.runs)
    with decision_reads():
        for ns in run.scope.namespaces:
            async for rows in run.recorded(speaker_items.PREVIEW_DERIVED, ns):
                await _judge_recorded(run, ns, rows, runs(), left)
        async for outside in held(run, (DECISION,)):
            await _judge_held(run, outside)
        await record(run, await _left_decisions(run, left, runs))
    return set(left)


async def judge_cited(
    run: saga.SpeakerRun,
    cited: Mapping[MemoryKey, tuple[Collection[saga.Source], Collection[str]]],
    runs: Callable[[], saga.Runs],
    *,
    bounded: Mapping[MemoryKey, int] | None = None,
) -> tuple[list[speaker_items.Item], list[MemoryKey]]:
    """Each decision of `cited` (key -> its erased sources and the keyed hashes of the
    person's words there it is judged by) judged version by version, as `judge_decisions`
    judges a decision of the preview record (`_judged`): answers the items of those in the
    reach, for the caller to record, and the keys of those outside it that quote or name
    the person, each recorded for a later confirmation as `judge_decisions` records one it
    leaves. `bounded`: keys judged by what they held at their bound (`judge_keys`), such as
    one a person wrote since: one none of whose record versions stood by its bound is
    judged as one with no record version. Decision statements: the caller purges, keeps and
    records what they answer."""
    with decision_reads():
        items, outside = await _judged(
            run, {k: hashes for k, (_of, hashes) in cited.items()}, bounded
        )
        left = {
            k: _LeftDecision(quoting=quoting, sources=set(cited[k][0]), hashes=set(cited[k][1]))
            for k, quoting in outside.items()
        }
        await record(run, await _left_decisions(run, left, runs))
    return items, sorted(outside)


async def _left_decisions(
    run: saga.SpeakerRun, left: Mapping[MemoryKey, _LeftDecision], runs: Callable[[], saga.Runs]
) -> list[Left]:
    """The decisions left, each with the hashes of the person's words the texts of its
    versions hold (`every_text_of`), of those it was found by and its erased sources give:
    a page of rows, texts and their sources' runs read at a time. Each is recorded under
    the namespace its row is stored in, with that row's label set (`stored_rows`), as a
    derived row is: one a labelled write stored in the derived shadow keeps the shadow's
    name in its row key, so a preview lists it only where its caller reads the label
    (`_label_readable`). One that quotes the person by none of them now (its texts changed
    since) is not recorded: as one found by its key alone, it is counted only, never listed
    as quoting them with nothing a later judgement could meet."""
    out: list[Left] = []
    keys = sorted(left)
    for i in range(0, len(keys), PAGE):
        page = keys[i : i + PAGE]
        rows = await speaker_decisions.stored_rows(run.org, page)
        texts = await speaker_decisions.every_text_of(run.org, rows)
        sources = runs()
        await sources.load(s for k in page for s in left[k].sources)
        for k in page:
            one = left[k]
            hashes = sm.matched_hashes(
                run.org, texts.get(k, []), one.hashes | sources.of(one.sources)
            )
            if one.quoting and not hashes:
                continue
            basis: Basis = "quotes" if one.quoting else "names"
            row = rows.get(k)
            stored, label = (row.namespace, row.label_set_id) if row else (k[0], 0)
            out.append(Left(k[0], key_text((stored, *k[1:])), DECISION, basis, hashes, label))
    return out


def _decision_of(row_key: str) -> MemoryKey:
    """The decision a recorded row names, by its key under the namespace's name: the row
    key of one stored in the derived shadow holds the shadow's name (`_left_decisions`)."""
    ns, agent, user_id, session_id, memory_key = key_of(row_key)
    return (target_of(ns), agent, user_id, session_id, memory_key)


async def _judged(
    run: saga.SpeakerRun,
    hashes: Mapping[MemoryKey, Collection[str]],
    bounded: Mapping[MemoryKey, int] | None = None,
) -> tuple[list[speaker_items.Item], dict[MemoryKey, bool]]:
    """Each decision of `hashes` (key -> the keyed hashes recorded of the person's words
    in its erased sources: runs, and whole quotes of their turns) judged version by
    version, a version or pending proposal quoting the person when one of its texts holds
    one of those hashes (`sm.matched_hashes`); one with no record version judged whole
    over its row's texts (`_decision_basis`). One in reach is answered as the items
    recording it found with the versions that quote, for the step to purge or keep it, or,
    with no record version, recorded for the purge when it quotes the person (or names
    them, with `include_naming_decisions`). Also answers, for each outside the reach that
    quotes or names the person, whatever the request asks, whether it is judged on a quote
    rather than a name: one the erasure would keep still holds their words or keys, which
    a later confirmation that reaches it removes. `bounded`: `judge_cited`'s."""

    async def quoted_of(
        read: Mapping[MemoryKey, Sequence[VersionRead]],
    ) -> set[tuple[MemoryKey, str]]:
        return {
            (k, v.version_id)
            for k, versions in read.items()
            for v in versions
            if sm.matched_hashes(run.org, version_texts(v), hashes[k])
        }

    judged = await speaker_decisions.judge_keys(
        run.org,
        hashes,
        quoted_of,
        person_keys=await run.person_keys(),
        needles=run.person.needles,
        apart=True,
        bounded=bounded,
    )
    whole = [k for k, j in judged.items() if not j.versioned]
    texts = await speaker_decisions.texts_of(run.org, whole, apart=True) if whole else {}
    include_naming = run.scope.include_naming_decisions
    items: list[speaker_items.Item] = []
    outside: dict[MemoryKey, bool] = {}
    for k, j in sorted(judged.items()):
        if j.versioned:
            holds, quoting = bool(j.judgement), j.judgement in ("quoting", "scrub_only")
        else:
            # Its own judgement is `naming` when a stored record holds the person's keys.
            basis = (
                _decision_basis(run.org, texts[k], hashes[k], run.person.needles)
                if k in texts
                else None
            )
            holds, quoting = basis is not None or bool(j.judgement), basis == "quotes"
        if not in_reach(run.scope, k[0]):
            if holds:
                outside[k] = quoting
        elif j.versioned:
            items += speaker_items.found_items(k, j.quoted)
        elif quoting or (holds and include_naming):
            items.append(decision_item(k))
    return items, outside


async def _judge_recorded(
    run: saga.SpeakerRun,
    ns: str,
    rows: Sequence[speaker_items.Item],
    runs: saga.Runs,
    left: dict[MemoryKey, _LeftDecision],
) -> None:
    """One page of the preview record's decisions of `ns`, each with an erased source,
    judged on that source's runs and the recorded hashes of its quotes of the person's
    turns there (`_judged`): those in reach recorded, those outside it noted left. One
    recorded for the purge already (the person's current words found it quoting them with
    no record version) is not judged again: neither its sources nor its texts are read.
    One they found with versions is, as this source may show another version quoting."""
    cited: dict[MemoryKey, tuple[list[saga.Source], dict[str, list[str]]]] = {}
    for _k, _ns, key, value in rows:
        v = loads(value)
        if v.get("kind") == DECISION:
            quotes: dict[str, list[str]] = v.get("quotes") or {}
            of = [(ns, str(s)) for s in (*(v.get("source_keys") or ()), *quotes)]
            cited[key_of(key)] = (of, quotes)
    for k in await _recorded_for_purge(run, [k for k in cited if in_reach(run.scope, k[0])]):
        del cited[k]
    if not cited:
        return
    await runs.load(s for of, _quotes in cited.values() for s in of)
    sources: dict[MemoryKey, tuple[list[saga.Source], set[str]]] = {}
    for k, (of, quotes) in cited.items():
        if erased := runs.erased(of):
            quoted = {str(h) for _ns, uri in erased for h in quotes.get(uri) or ()}
            sources[k] = (erased, quoted)
    if not sources:
        return
    hashes = {k: runs.of(of) | quoted for k, (of, quoted) in sources.items()}
    items, outside = await _judged(run, hashes)
    for k, quoting in outside.items():
        one = left[k]
        one.quoting |= quoting
        one.sources.update(sources[k][0])
        one.hashes |= sources[k][1]
    await run.record(items)


async def _recorded_for_purge(run: saga.SpeakerRun, keys: Iterable[MemoryKey]) -> set[MemoryKey]:
    """Those of `keys` this saga recorded for its purge (a `decision` item each), one read
    a namespace."""
    by_ns: dict[str, list[MemoryKey]] = defaultdict(list)
    for k in keys:
        by_ns[k[0]].append(k)
    out: set[MemoryKey] = set()
    for ns, page in sorted(by_ns.items()):
        recorded = await run.values(DECISION, ns, [key_text(k) for k in page])
        out.update(k for k in page if key_text(k) in recorded)
    return out


async def _judge_held(run: saga.SpeakerRun, rows: Sequence[OutsideRow]) -> None:
    """One page of the decisions earlier erasures left that this reach holds, each judged
    on the hashes recorded with it, runs or whole quotes of the person's turns
    (`_judged`), and recorded."""
    hashes: dict[MemoryKey, set[str]] = defaultdict(set)
    for r in rows:
        hashes[_decision_of(r.row_key)].update(r.runs_sha256)
    items, _outside = await _judged(run, hashes)
    await run.record(items)


# ============================================================
# The preview
# ============================================================


def preview_hashes(org: str, person: sm.ClearPerson) -> list[str]:
    """The hashes a recorded row keeps of the person a preview names: `person_hashes` of
    their identifiers hashed as a stored scope holds them."""
    return person_hashes(HashedPerson.of_clear(org, person))


class ReadableLabels:
    """The label sets of each target's derived shadow whose every namespace the caller
    reads, read once a target: a shadow row is listed only under one of them. A subclass
    narrows them in `load`."""

    def __init__(self, org: str) -> None:
        self.org = org
        self._ids: dict[str, frozenset[int] | None] = {}

    async def reads(self, target: str, *label_set_ids: int) -> bool:
        """Whether the caller reads every namespace of each of `label_set_ids` in
        `target`'s shadow."""
        if target not in self._ids:
            self._ids[target] = await self.load(target)
        ids = self._ids[target]
        return ids is None or ids.issuperset(label_set_ids)

    async def load(self, target: str) -> frozenset[int] | None:
        """`target`'s readable label sets; None: no caller, which hides nothing."""
        if auth_context.current_auth() is None:
            return None
        scope = await label_scope.scope(self.org, [target])
        return frozenset(scope.shadows.get(shadow_of(target), ()))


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
    namespaces the caller administers listed, at most LISTED_MAX, a row stored in a
    derived shadow only where the caller reads every namespace of each label it was left
    under; the rest counted, with any of a kind this build does not know. Read a page at a
    time until the list is full, so rows the caller may not list take none of its places."""
    hashes = preview_hashes(org, person)
    counts = await outside_rows.counts(org, namespaces, hashes)
    holding = sorted(counts)
    admin = await bounded_gather(ADMIN_CHECKS, [may_admin(ns) for ns in holding])
    mine = [ns for ns, ok in zip(holding, admin, strict=True) if ok]
    labels = ReadableLabels(org)
    rows: list[SpeakerOutsideRow] = []
    after: tuple[str, str] | None = None
    while len(rows) < LISTED_MAX and (
        page := await outside_rows.listed(
            org, mine, hashes, kinds=_KINDS, after=after, limit=LISTED_MAX
        )
    ):
        rows += [_listed(r) for r in page if await _label_readable(r, labels)]
        if len(page) < LISTED_MAX:
            break
        after = (page[-1].namespace, page[-1].cursor)
    rows = rows[:LISTED_MAX]
    return PreviewRows(rows=rows, more=max(0, sum(counts.values()) - len(rows)))


def _stored_namespace(r: outside_rows.Listed) -> str:
    """The namespace a recorded row is stored in, which its row key holds: a shadow row's
    shadow, and a decision's shadow for one a labelled write stored there."""
    return key_of(r.row_key)[0] if r.kind == DECISION else derived_rows.parse_key(r.row_key)[1][0]


async def _label_readable(r: outside_rows.Listed, labels: ReadableLabels) -> bool:
    """Whether the caller reads every namespace of each label the row was left under:
    always for a row outside a derived shadow."""
    stored = _stored_namespace(r)
    return not is_shadow(stored) or await labels.reads(target_of(stored), *r.label_set_ids)


def _listed(r: outside_rows.Listed) -> SpeakerOutsideRow:
    """A recorded row as listed: a memory (a decision, a derived memory or a shadow row)
    by its key with its agent, user and session, so two rows of one key read apart; a
    document by its address."""
    parts = key_of(r.row_key) if r.kind == DECISION else derived_rows.parse_key(r.row_key)[1]
    _ns, *identity, key = parts  # a document's parts are its namespace and address
    agent, user_id, session_id = identity or ("", "", "")
    return SpeakerOutsideRow(
        kind=cast(OutsideKind, r.kind),
        namespace=r.namespace,
        key=key,
        agent=agent,
        user_id=user_id,
        session_id=session_id,
        basis="quotes" if r.basis == "quotes" else "names",
    )


__all__ = [
    "DECISION",
    "JUDGED",
    "LEFT",
    "LISTED_MAX",
    "PreviewRows",
    "ReadableLabels",
    "Test",
    "basis_test",
    "held",
    "judge_decisions",
    "mark",
    "note_reached",
    "person_hashes",
    "preview",
    "preview_hashes",
    "record",
    "restore",
]
