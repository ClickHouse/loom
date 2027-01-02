"""The namespace saga's `label_reached.erase` step (docs/architecture/labels.md,
"Erasure"): an erasure of a label namespace reaches the rows of other namespaces labelled
with it or carrying a removal entry naming it (`labels.label_reached_rows`), and erases
those its requester may erase, with the turns a capture stored apart in a derived shadow
beside the facts it erases.

Who may erase what is decided at request time, under the request's auth (`plan_detail`),
since a step runs with no token (a resumed saga runs in the recovery worker): the plan is
stored in the request row's `detail`, which every checkpoint carries and Postgres's ledger
row keeps for a replay after a restore (`replay.PG_STEPS`). The step erases the rows the
plan admits with every version, a thread losing its title alone: the Postgres heads of
every namespace first, then a namespace at a time, in a derived shadow the turns those rows
name (`_turns`) and the ClickHouse rows, then the documents of each: one whose latest
version it admits through the document steps, which take every version and the address's
drafts, and one whose latest version stays, or that its page finds written again, by the
versions read alone, with their vector copies, the rows of the revisions only they hold
and the originals only they name. In a derived shadow then go the reached episodes whose
label no version left carries, each with its open row and every version; elsewhere each
document draft with such a version, whole. A document a hold covers stays, with a
`WAIT_SCOPE` wait row naming the versions the step would take, which the release leg
takes once no hold keeps it (`release_reached`); a derived shadow's documents are held by
its target's holds. The episodes and the drafts at a held address stay too, and the
release takes them: the episodes with the document or by the labels of its versions, and
the drafts by the ids their address's wait row names, a `DRAFT_WAIT_SCOPE` row. Under the
Postgres authority a namespace placed on a content shard has its documents there ended by
the same rule, through its writers (`content_erasure.erase_label_reached`), and a held one
waits there with a `WAIT_SCOPE` row the shard's release leg runs. It counts the rows its
plan leaves into `detail` as `label_outside`, the shards' versions among them, less what
the release takes, which the receipt answers as `derived_outside_scope`. A rerun
recomputes the same rows, so it erases nothing twice. A row an earlier erasure left
outside its requester's plan is reached again by a later erasure of the name, since every
earlier incarnation is. The reads that decide what the step erases and counts are decision
statements (`ch.decision_reads`).
"""

from __future__ import annotations

import asyncio
import itertools
import json
import time
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Collection,
    Iterable,
    Iterator,
    Mapping,
    Sequence,
)
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any, Final

from server.auth import machines
from server.core import instances, label_scope, pg
from server.core.ch import decision_reads
from server.core.naming import is_reserved_name, is_shadow, target_of
from server.core.vectors.index import state as index_state
from server.erasure.app import hold_waits
from server.erasure.domain.scopes import ERASURE_ACTOR
from server.erasure.store import steps_labels, steps_memory
from server.erasure.store import steps_pg as pg_steps
from server.erasure.store.census import REACHED_RESIDUE
from server.erasure.store.mutations import current_saga, namespaces_of, recorded
from server.erasure.store.rows import RequestRow
from server.knowledge.app import legal_holds, vector_ivf_maintenance
from server.knowledge.domain.vector_index import DOCUMENT_INDEX
from server.memory.app import labels
from server.memory.domain.vector_index import MEMORY_SPECS

if TYPE_CHECKING:
    from server.core.content_directory import Entry

STEP: Final = "label_reached.erase"
PLAN_KEY: Final = "label_reach"
OUTSIDE_KEY: Final = "label_outside"
# The scope type of a held document's wait row. Its `decision_keys`, which for every
# other scope type name the decisions a purge must confirm, name here the versions the
# step would take, each as `VERSION_KEY` and the version: a row of this scope type holds
# no decision key.
WAIT_SCOPE: Final = "label_reached"
VERSION_KEY: Final = "version:"
# The scope type of the wait row of an address where the step holds reached drafts. Its
# `decision_keys` name those drafts, each as `DRAFT_KEY` and the draft's id, and the
# versions of a document the step holds there too. A build that runs no release of its
# own for it leaves it waiting, where its release of a `WAIT_SCOPE` row would take the
# address whole through the document steps when the row names no version, and leave the
# drafts when it takes named versions alone.
DRAFT_WAIT_SCOPE: Final = "label_reached_drafts"
DRAFT_KEY: Final = "draft:"
# The census table, after `REACHED_RESIDUE`, of the document versions the step ends on
# content shards.
SHARD_VERSIONS: Final = "content.heads"

# The request row of the running namespace saga, whose `detail` holds the plan.
_ROW: ContextVar[RequestRow | None] = ContextVar("label_reach_row", default=None)


@contextmanager
def request_scope(row: RequestRow) -> Iterator[None]:
    """Run a namespace saga's steps with its request row, which the step reads its plan
    from and writes its count into."""
    token = _ROW.set(row)
    try:
        yield
    finally:
        _ROW.reset(token)


def label_names(scope: str | Sequence[str]) -> list[str]:
    """The names of an erasure's scope a label can name: not a reserved name (a mirror's, a
    code store's or a shadow's)."""
    return [ns for ns in namespaces_of(scope) if ns and not is_reserved_name(ns)]


def incarnation_at(seconds: float) -> int:
    """The incarnation an erasure recorded at `seconds` gives its names
    (`namespace_incarnations.bump`): the second, in nanoseconds."""
    return int(seconds) * 1_000_000_000


async def plan_detail(org: str, names: Sequence[str]) -> str:
    """The request row's `detail` of a namespace erasure of `names`: the current request's
    reach plan (`labels.reach_plan`). A plan that reaches a namespace waits for every live
    build to run the step as this build does, taking a derived shadow's reached episodes
    and the turns a capture stored apart there (`label_scope.LABEL_REACH_TURNS_MIGRATION`),
    since a saga an older build resumed would complete without them: 503
    `rollout_incomplete` until then, with nothing written. The reach is read from the label
    state, which outlives the rows an earlier erasure deleted, so a name whose rows are
    gone waits too."""
    if not (named := label_names(names)):
        return ""
    with decision_reads():
        reached = await labels.label_reached_rows(org, named, before=time.time_ns())
        gate = label_scope.LABEL_REACH_TURNS_MIGRATION
        if reached and not await instances.fleet_at_cached(gate):
            raise machines.rollout_refusal()
        return json.dumps(await labels.reach_plan(org, reached))


def outside(detail: str) -> int | None:
    """The reached rows a namespace erasure left outside its plan, as its step counted
    them; None when it holds no count."""
    try:
        value = json.loads(detail or "{}").get(OUTSIDE_KEY)
    except (ValueError, AttributeError):
        return None
    return int(value) if isinstance(value, int) else None


async def erase_label_reached(org: str, namespace: str | Sequence[str]) -> int:
    """The step: for the erased label names of the scope, each reached row the plan admits
    erased with every version, and the count of the rest written into the request row's
    `detail`. Nothing without a plan (a row an older build registered). The Postgres heads
    of every namespace go first; then, a namespace at a time, a derived shadow before its
    target (`_by_plan`), the turns of a shadow (`_turns`) and right after them the
    ClickHouse rows of the namespace; then the documents, episodes and drafts of each
    (`_erase_documents_of`), and its documents on content shards (`_erase_on_shards`). So
    the turns are judged on the heads every namespace keeps, before the rows that name
    them go, the shadow's and its target's alike. The rows erased."""
    row = _ROW.get()
    detail: dict[str, Any] = json.loads(str(row.get("detail") or "{}")) if row else {}
    plan = detail.get(PLAN_KEY)
    names = label_names(namespace)
    if row is None or plan is None or not names:
        return 0
    erasure_id = current_saga()[0]
    reference = str(row.get("reference") or "")
    erased = left = 0
    waiting: dict[str, Mapping[str, Sequence[int]]] = {}
    shard_waiting: dict[str, Mapping[bytes, Sequence[int]]] = {}
    with decision_reads():
        passes = await _by_plan(org, names, plan)
        placed = await _placed(org, [n for n, _r, _a in passes])
        taking = [(n, r, a) for n, r, a in passes if a is None or a]
        rows = {n: await _erase_heads(org, n, r, a) for n, r, a in taking}
        for n, r, a in taking:
            if is_shadow(n):  # a capture stores its turns apart in a shadow alone
                turns = await _turns(org, n, r, a, target=_target_reach(passes, n), apply=True)
                rows[n] += sum(turns.values())
            erased += await _erase_rows(org, n, r, a, taken_rows=rows[n])
        for n, r, a in taking:
            taken, waiting[n] = await _erase_documents_of(org, erasure_id, n, r, a, reference)
            erased += taken
            if n in placed:
                taken, shard_waiting[n] = await _erase_on_shards(placed[n], r, a, erasure_id)
                erased += taken
        for n, r, a in passes:
            # After the erase: a key it took whole leaves no version to count, and a held
            # document's versions its release takes are not counted.
            left += await steps_labels.count_outside(
                org, n, r.label_set_ids, r.entries, a, waiting=waiting.get(n, {})
            )
            if n in placed:
                left += await _outside_on_shards(placed[n], r, a, shard_waiting.get(n, {}))
    detail[OUTSIDE_KEY] = left
    row["detail"] = json.dumps(detail)
    return erased


async def residue(org: str, namespace: str | Sequence[str], row: RequestRow) -> dict[str, int]:
    """The namespace census's count of what the step leaves, by `REACHED_RESIDUE` key
    and table: for the erased label names of the scope, read again as the step reads
    them, the reached rows the request's plan admits that each other namespace still
    stores: in each table the step erases from, the document versions at an address no
    hold covers, in a namespace other than a derived shadow the document drafts at such
    an address (`_reached_drafts`), and under the Postgres authority the heads it erases
    or blanks and the versions it ends on content shards (`SHARD_VERSIONS`). None once the
    step ran, but a row stored after its read by a write that checked its label against
    the names' incarnations right before the bump and inserted after the read, or that
    stores a label as rows carry it (`labels.record_write`), or by a derivation that read
    a reached row before the step: the census fails the saga with it, and the step runs
    again. A row stored after the census stays (`loom erasure-re-verify
    --completed-since`). In a derived shadow it also counts the turns a capture stored
    apart that the reached rows still stored there name, as the step reads them
    (`_turns`), and only those. Not counted: an episode, which a version that stays may
    still carry, and a row the plan leaves, which the step records for `outside`. Nothing
    without a plan. Decision statements."""
    out: dict[str, int] = {}
    with decision_reads():
        passes = await _planned(org, namespace, row)
        placed = await _placed(org, [n for n, _r, admitted in passes if admitted != []])
        for n, r, admitted in passes:
            if admitted == []:
                continue
            sets, entries = r.label_set_ids, r.entries
            counts = await steps_labels.count_reached(org, n, sets, entries, admitted)
            if is_shadow(n):
                target = _target_reach(passes, n)
                turns = await _turns(org, n, r, admitted, target=target, apply=False)
                for table, count in turns.items():
                    counts[table] = counts.get(table, 0) + count
            docs = await steps_labels.reached_documents(org, n, sets, entries, admitted)
            held = await legal_holds.held_documents(org, n, [d.uri for d in docs]) if docs else {}
            if versions := sum(len(d.versions) for d in docs if d.uri not in held):
                counts[steps_labels.DOCUMENTS] = versions
            if not is_shadow(n):  # a derived shadow stores no draft
                drafts, held_drafts = await _reached_drafts(org, n, r, admitted)
                if left := sum(len(ids) for u, ids in drafts.items() if u not in held_drafts):
                    counts[steps_labels.DRAFTS] = left
            if pg.enabled():
                kept = None if admitted is None else tuple(admitted)
                reach = pg_steps.LabelReach(sets, entries, kept)
                counts.update(await pg_steps.count_pg_reached(org, n, reach))
            if n in placed and (versions := await _left_on_shards(placed[n], r, admitted)):
                counts[SHARD_VERSIONS] = versions
            for table, count in counts.items():
                key = f"{REACHED_RESIDUE}{table}"
                out[key] = out.get(key, 0) + count
    return out


async def _placed(org: str, names: Sequence[str]) -> dict[str, Entry]:
    """Under the Postgres authority, the directory rows of those of the reached namespaces
    `names` placed on content shards, whose documents there the step ends too
    (`content_erasure.label_reach_placed`); none under ClickHouse alone, which has no
    shard."""
    if not pg.enabled():
        return {}
    # Postgres mode only, and each of these imports this module.
    from server.knowledge.app import content_erasure

    return await content_erasure.label_reach_placed(org, names)


async def _erase_on_shards(
    entry: Entry, r: labels.Reached, admitted: Sequence[int] | None, erasure_id: str
) -> tuple[int, dict[bytes, tuple[int, ...]]]:
    """`content_erasure.erase_label_reached` of what `r` reaches and `admitted` admits."""
    from server.knowledge.app import content_erasure

    return await content_erasure.erase_label_reached(
        entry, r.label_set_ids, r.entries, admitted, saga=erasure_id
    )


async def _outside_on_shards(
    entry: Entry,
    r: labels.Reached,
    admitted: Sequence[int] | None,
    held: Mapping[bytes, Sequence[int]],
) -> int:
    """`content_erasure.label_reached_outside` of what `r` reaches and `admitted` leaves."""
    from server.knowledge.app import content_erasure

    return await content_erasure.label_reached_outside(
        entry, r.label_set_ids, r.entries, admitted, held=held
    )


async def _left_on_shards(entry: Entry, r: labels.Reached, admitted: Sequence[int] | None) -> int:
    """`content_erasure.label_reached_left` of what `r` reaches and `admitted` admits."""
    from server.knowledge.app import content_erasure

    return await content_erasure.label_reached_left(entry, r.label_set_ids, r.entries, admitted)


async def admitted_reach(
    org: str, namespace: str | Sequence[str], row: Mapping[str, object]
) -> list[tuple[str, labels.Reached, list[int] | None]]:
    """Each namespace the erased label names of the scope reach whose rows the request's
    plan admits, with what it holds of them and the label set ids the plan admits there
    (None: every one, under an org-wide plan), read as the step reads them (`_by_plan`).
    Empty without a plan."""
    return [
        (n, r, admitted) for n, r, admitted in await _planned(org, namespace, row) if admitted != []
    ]


async def _planned(
    org: str, namespace: str | Sequence[str], row: Mapping[str, object]
) -> list[tuple[str, labels.Reached, list[int] | None]]:
    """Each namespace the erased label names of the scope reach, with what it holds of them
    and the label set ids the request's plan admits there, empty for none (`_by_plan`), so
    a shadow's pass finds its target's reach whatever the plan admits there. Empty without
    a plan."""
    plan = json.loads(str(row.get("detail") or "{}")).get(PLAN_KEY)
    names = label_names(namespace)
    if plan is None or not names:
        return []
    return await _by_plan(org, names, plan)


async def _by_plan(
    org: str, names: Sequence[str], plan: Any
) -> list[tuple[str, labels.Reached, list[int] | None]]:
    """Each namespace the erased `names` reach (`labels.label_reached_rows`, at every
    incarnation below the one the erasure gave them) with what it holds of them and the
    label set ids `plan` (the decoded `PLAN_KEY` of the request's `detail`) admits there:
    None for every one under an org-wide plan, empty for none. A derived shadow comes right
    before its target, so the step reads a shadow's turns before it deletes a row of either,
    and deletes the shadow's rows, whose keys name the turns it took, right after those
    turns (`erase_label_reached`)."""
    reached = await labels.label_reached_rows(
        org, names, before=incarnation_at(recorded().timestamp())
    )
    return [
        (n, r, None if plan == "org" else list(plan.get(n) or []))
        for n, r in sorted(
            reached.items(), key=lambda item: (target_of(item[0]), not is_shadow(item[0]))
        )
    ]


def _target_reach(
    passes: Sequence[tuple[str, labels.Reached, list[int] | None]], n: str
) -> steps_labels.Reach | None:
    """The reach in `passes` of the target of the derived shadow `n`, with the set ids the
    plan admits there; None for a target the plan does not reach."""
    target = target_of(n)
    return next(((r.label_set_ids, r.entries, a) for t, r, a in passes if t == target), None)


async def _erase_heads(org: str, n: str, r: labels.Reached, admitted: Sequence[int] | None) -> int:
    """Under the Postgres authority, the heads of `n` `r` reaches that `admitted` admits
    (None: every one), each with every revision (`steps_pg.delete_pg_reached`), whose
    delete waits out every publisher that may still land a copy, which the ClickHouse
    deletes after it then find. The heads erased."""
    if not pg.enabled():
        return 0
    kept = None if admitted is None else tuple(admitted)
    return await pg_steps.delete_pg_reached(
        org, n, pg_steps.LabelReach(r.label_set_ids, r.entries, kept)
    )


async def _erase_rows(
    org: str, n: str, r: labels.Reached, admitted: Sequence[int] | None, *, taken_rows: int
) -> int:
    """The ClickHouse rows of `n` `r` reaches that `admitted` admits
    (`steps_labels.erase_reached`), and once it or the `taken_rows` of its heads and
    turns took one, the purge of the memory index and the memory chunk index, which still
    hold vector copies of them (a memory's family takes its chunks): each built again at
    its audit. The rows erased, `taken_rows` included."""
    erased = await steps_labels.erase_reached(org, n, r.label_set_ids, r.entries, admitted)
    rows = taken_rows + erased
    if rows:
        for spec in MEMORY_SPECS:
            await index_state.request_purge(spec, org, n, actor=ERASURE_ACTOR)
    return rows


async def _erase_documents_of(
    org: str,
    erasure_id: str,
    n: str,
    r: labels.Reached,
    admitted: Sequence[int] | None,
    reference: str,
) -> tuple[int, dict[str, tuple[int, ...]]]:
    """The documents of `n` with a version `admitted` admits, then in a derived shadow the
    reached episodes no version left carries the label of (`_erase_episodes`), and
    elsewhere the document drafts with such a version (`_erase_drafts`; a derived shadow
    stores none). A held address's wait row carries `reference`. The documents, document
    versions and drafts erased, a held one not one of them, and the versions each held
    document's wait row names."""
    docs = await steps_labels.reached_documents(org, n, r.label_set_ids, r.entries, admitted)
    taken, waiting = await _erase_documents(org, erasure_id, n, docs, reference=reference)
    if is_shadow(n):  # a target's episodes carry no label
        await _erase_episodes(org, n, r, admitted)
        return taken, waiting
    # After the documents, so the wait row of an address that holds a document and drafts
    # ends as a `DRAFT_WAIT_SCOPE` row, which no earlier build releases.
    drafted = await _erase_drafts(org, erasure_id, n, r, admitted, reference=reference)
    return taken + drafted, waiting


async def _erase_drafts(
    org: str,
    erasure_id: str,
    n: str,
    r: labels.Reached,
    admitted: Sequence[int] | None,
    *,
    reference: str,
) -> int:
    """The document drafts of `n` with a version `r` reaches that `admitted` admits, each
    whole (`steps_labels.delete_drafts`): a draft's next version keeps the removals of the
    version it builds on (`drafts.drafted_label`), as its text keeps what that version
    drew on, and its publish would store the erased incarnation's removal on a document.
    Run after the documents: one taken whole took its drafts with it. One at an address a
    hold covers stays, uncounted, named on its address's wait row (`DRAFT_KEY`), which
    becomes a `DRAFT_WAIT_SCOPE` row keeping the versions it named, carries `reference`,
    and the release takes it (`release_reached`). Meanwhile no read serves it: the
    removal it carries names an incarnation no reader holds. The drafts' rows erased."""
    found, held = await _reached_drafts(org, n, r, admitted)
    if not found:
        return 0
    await hold_waits.record_waits(
        org,
        n,
        erasure_id,
        DRAFT_WAIT_SCOPE,
        held,
        reference=reference,
        decision_keys={uri: draft_keys(found[uri]) for uri in held},
    )
    ids = [i for uri, of_uri in found.items() if uri not in held for i in of_uri]
    return await steps_labels.delete_drafts(org, n, ids) if ids else 0


async def _reached_drafts(
    org: str, n: str, r: labels.Reached, admitted: Sequence[int] | None
) -> tuple[dict[str, list[str]], dict[str, tuple[int, ...]]]:
    """The document drafts of `n` with a version `r` reaches that `admitted` admits, by
    address (`steps_labels.reached_drafts`), and those of their addresses a hold covers
    (`legal_holds.held_documents`), as the step and the census read them."""
    found = await steps_labels.reached_drafts(org, n, r.label_set_ids, r.entries, admitted)
    return found, (await legal_holds.held_documents(org, n, sorted(found)) if found else {})


async def _turns(
    org: str,
    n: str,
    r: labels.Reached,
    admitted: Sequence[int] | None,
    *,
    target: steps_labels.Reach | None,
    apply: bool,
) -> dict[str, int]:
    """table -> the rows of the turns a capture stored apart in the derived shadow `n` that
    the step takes (`steps_labels.reached_turns`): those the links of a memory key it
    takes, or a raw-turn chunk it reaches, name, and no other row names: a link of a memory
    it does not take, in the shadow or in its `target`, a chunk it leaves, or a link held
    for retry of a memory that stays (`_kept`). With the chunks that copy them but the
    reached ones; deleted with `apply`, chunks first (`derived_erasure.shadow_turns`).
    Taken before the rows that name them go, and the reached chunks with those rows, so a
    rerun and the census find each turn left through the row that names it, and a person
    erasure that runs in between still finds each chunk's user through its turn."""
    # The memory writes it loads import the saga's steps, which import this module.
    from server.memory.app import derived_erasure, projection_failures

    # First, so a retry that links a turn after the read of the links and is then
    # resolved is still seen.
    held = await projection_failures.held_link_turns(org, n)
    sets, entries = r.label_set_ids, r.entries
    named = await steps_labels.reached_turns(org, n, sets, entries, admitted, target=target)
    reach = {n: (sets, entries, admitted)} | ({target_of(n): target} if target else {})
    kept = await _kept(org, n, reach, named=named, held=held)
    taken = {eid: turn.rows for eid, turn in named.items() if eid not in kept}
    reached = steps_labels.reached_where(n, sets, entries, admitted)
    return await derived_erasure.shadow_turns(org, n, taken, reached=reached, apply=apply)


async def _kept(
    org: str,
    n: str,
    reach: Mapping[str, steps_labels.Reach],
    *,
    named: Mapping[str, steps_labels.NamedTurn],
    held: Mapping[str, frozenset[str] | None],
) -> set[str]:
    """Those of the turns the step would take in the derived shadow `n` (`named`) that a
    memory that stays still cites: one whose live link names it, which a key the step
    takes holds, and one a link held for retry names (`held`): one of the target's own
    rows (None), whose retry links whatever row each of its keys then holds, and one of
    rows stored apart whose retry links a memory of the shadow that stays to that turn
    (`projection_failures.held_link_turns`).
    A memory stays while the authority holds it, a tombstoned one too, and the step does
    not take it; one the authority no longer holds is gone, and its retry gives it up.
    Under the Postgres authority, whose heads are the memories, that is a head left after
    the step's delete of the heads of every namespace, whatever its ClickHouse copy says
    (`derived_erasure.live_ids`): so a turn a link of such a memory names stays too, one
    whose copy reads as a version the step takes included. Without it, a row of
    `loom.memory` under a key the step does not take (`_staying`). Either way a memory
    that a key the step takes holds stays while a key it leaves holds it too, as a restore
    of a namespace into itself under another agent leaves it. A memory is its namespace
    and id, since a person's kept version in the shadow and the shared row beside it in
    the target can hold one id."""
    from server.memory.app import derived_erasure  # it imports the saga's steps

    kept = {eid for eid in named if eid in held and held[eid] is None}
    asked: dict[str, frozenset[tuple[str, str]]] = {}
    for eid in named:
        if names := held.get(eid):  # the ids of rows stored apart, in the shadow
            asked[eid] = frozenset((n, mid) for mid in names)
    wanted: set[tuple[str, str]] = set().union(*asked.values())
    if pg.enabled():
        wanted.update(*(turn.ids for turn in named.values()))
        staying = await derived_erasure.live_ids(org, wanted)
    else:
        staying = await _staying(org, n, reach, named, {mid for _, mid in wanted})
    kept.update(eid for eid, turn in named.items() if turn.ids & staying)
    return kept | {eid for eid, names in asked.items() if names & staying}


async def _staying(
    org: str,
    n: str,
    reach: Mapping[str, steps_labels.Reach],
    named: Mapping[str, steps_labels.NamedTurn],
    held_ids: Collection[str],
) -> frozenset[tuple[str, str]]:
    """Under the ClickHouse authority, the memories (namespace, id) that stay of those the
    turns `named` carry and of the ids `held_ids` the held failures of rows stored apart in
    the shadow `n` name: of the first, those a key the step leaves holds too, one read of
    each namespace of `reach` (the shadow and, when the plan reaches it, its target, each
    with its own reach) whose ids a turn carries (`steps_labels.shared_ids`); of the
    second, those a key the step leaves holds, a slice of ids a read
    (`steps_labels.staying_ids`)."""
    linking = {ns for turn in named.values() for ns, _ in turn.ids}
    staying: set[tuple[str, str]] = set()
    for ns, (sets, entries, admitted) in reach.items():
        if ns in linking:
            shared = await steps_labels.shared_ids(org, ns, sets, entries, admitted)
            staying |= {(ns, mid) for mid in shared}
    sets, entries, admitted = reach[n]
    stay = await steps_labels.staying_ids(org, n, sets, entries, admitted, ids=held_ids)
    return frozenset(staying | {(n, mid) for mid in stay})


async def _erase_episodes(
    org: str, n: str, r: labels.Reached, admitted: Sequence[int] | None
) -> None:
    """In the derived shadow `n`, after its documents: the open row and every version of
    each episode with a reached version `admitted` admits whose label no version left at
    its address carries (`steps_labels.reached_episodes`): the step took that version, a
    tombstone or retired-version purge took it before, or a merge kept a newer one. Each
    episode version this build writes carries the label of the document version it
    describes, withheld from every reader when it holds another version's text, so a merge
    leaves a version that still names it; one an older build wrote carries no label. An
    episode a version that stays carries stays. An address a hold covers keeps its
    episodes, uncounted: the requester reaches them, and the release takes them with a
    document it takes whole, or by the labels of the versions it takes."""
    found = await steps_labels.reached_episodes(org, n, r.label_set_ids, r.entries, admitted)
    if not found:
        return
    held = await legal_holds.held_documents(org, n, sorted({k[2] for k in found}))
    await steps_labels.delete_episodes(org, n, [k for k in found if k[2] not in held])


@asynccontextmanager
async def _index_rebuilt(org: str, n: str) -> AsyncIterator[None]:
    """A block that erases documents or versions of `n`: the document index's rebuild,
    which drops their vector copies, asked for once after it when one had copies or may
    have them after a step or a read that failed (`hold_waits.note_index_due`), as a
    document purge asks for it, also when the block failed part way, since a rerun no
    longer finds what was erased before it. A request refused after a failure is logged, so
    the block's own error is the one raised."""
    with hold_waits.index_due() as due:
        try:
            yield
        except BaseException:
            if due:
                await hold_waits.request_rebuild(org, n, failed=True)
            raise
    if due:
        await hold_waits.request_rebuild(org, n)


async def _erase_documents(
    org: str,
    erasure_id: str,
    n: str,
    docs: Sequence[steps_labels.ReachedDocument],
    *,
    reference: str,
) -> tuple[int, dict[str, tuple[int, ...]]]:
    """`docs`: each taken whole by the document steps, or by the versions read of it alone:
    one whose latest version stays, and one its page finds written again, whose newer
    version the step never judged. A held one stays with a `WAIT_SCOPE` wait row naming
    those versions and carrying `reference`, the reference of the erasure's ledger row,
    empty for none; ReleaseLeft when a step left one no hold covers, so the step runs
    again. The documents and versions erased, and the versions each held one's row
    names."""
    read = {d.uri: d.versions for d in docs}
    async with _index_rebuilt(org, n):
        erased, left, written = await _erase_whole(
            org, erasure_id, n, [d.uri for d in docs if d.whole], read
        )
        older = [d.uri for d in docs if not d.whole] + written
        asked = [*older, *left]
        held = await legal_holds.held_documents(org, n, asked) if asked else {}
        if any(uri not in held for uri in left):
            raise hold_waits.ReleaseLeft(left)
        await hold_waits.record_waits(
            org,
            n,
            erasure_id,
            WAIT_SCOPE,
            held,
            reference=reference,
            decision_keys={uri: version_keys(read[uri]) for uri in held},
        )
        free = {uri: read[uri] for uri in older if uri not in held}
        erased += await _erase_versions(org, erasure_id, n, free)
    return erased, {uri: read[uri] for uri in held}


async def _erase_whole(
    org: str, erasure_id: str, n: str, whole: Sequence[str], read: Mapping[str, Sequence[int]]
) -> tuple[int, list[str], list[str]]:
    """`whole`, the documents whose latest version the plan takes, through the document
    steps a page of `RELEASE_PAGE` at a time (`hold_waits.run_page`), which delete every row
    of their addresses. So each page's stored versions are read again first, and a document
    that holds a version `read` does not name is left out of the page; a version written
    after that read still goes with its page. The documents erased, those a step left, and
    those written again, which the caller takes by the versions read alone."""
    erased, left, written = 0, [], []
    for start in range(0, len(whole), hold_waits.RELEASE_PAGE):
        page = whole[start : start + hold_waits.RELEASE_PAGE]
        stored = await steps_labels.stored_versions(org, n, page)
        again = {u for u in page if not stored.get(u, frozenset()) <= set(read[u])}
        if run := [u for u in page if u not in again]:
            out = await hold_waits.run_page(org, n, run, erasure_id=erasure_id)
            erased += len(run) - len(out)
            left += out
        written += sorted(again)
    return erased, left, written


async def _erase_versions(
    org: str,
    erasure_id: str,
    n: str,
    versions: Mapping[str, Sequence[int]],
    *,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> int:
    """The documents' `versions`, each document's latest version staying: first the
    originals no other stored version names, through the document steps
    (`hold_waits.run_originals`), then the versions' chunks and postings, their vector
    copies (`_erase_copies`, which waits with `sleep`), every row of the revisions only
    they hold, whose text goes with them (`speaker_documents.purge_revisions`: the parses,
    turn maps, held values, anchors, datasets, audit samples and published copies), and
    last their rows of `loom.documents`, which a rerun reads the versions from again. A
    derived shadow's mark episodes go by their own labels: after the step's versions
    (`_erase_episodes`), and before a release's, whose labels a rerun reads from those rows,
    and again after them (`release_reached`). A version that shares its revision with one
    that stays holds that one's text, which stays. Versions with vector copies note the
    document index's rebuild first, so a delete that stops part way still has it asked. The
    number of versions taken, once every delete returned."""
    # The knowledge writes it loads import the saga's steps, which import this module.
    from server.knowledge.app import speaker_documents

    versions = {uri: vs for uri, vs in versions.items() if vs}
    if not versions:
        return 0
    if await steps_labels.versions_with_vectors(org, n, versions):
        hold_waits.note_index_due(n)
    if originals := await steps_labels.taken_originals(org, n, versions):
        await hold_waits.run_originals(org, n, originals, erasure_id=erasure_id)
    await steps_labels.delete_version_chunks(org, n, versions)
    await _erase_copies(org, erasure_id, n, versions, sleep=sleep)
    revisions = await steps_labels.taken_revisions(org, n, versions)
    for page in itertools.batched(revisions, speaker_documents.PURGE_ADDRESSES_MAX):
        await speaker_documents.purge_revisions(
            org, n, {uri: revisions[uri] for uri in page}, pass_id=erasure_id, actor=ERASURE_ACTOR
        )
    await steps_labels.delete_version_documents(org, n, versions)
    return sum(map(len, versions.values()))


async def _erase_copies(
    org: str,
    erasure_id: str,
    n: str,
    versions: Mapping[str, Sequence[int]],
    *,
    sleep: Callable[[float], Awaitable[None]],
) -> None:
    """The vector copies (`loom.chunk_ivf`) of the documents' `versions`, as the document
    step `chunk_ivf.recentre` takes a document's under a filter: once no batch of an
    earlier build's copy back-fill and no fill of the document index that read their
    chunks before their delete can still write one (the waits of
    `saga_steps.wait_out_copy_fill` and `wait_out_fill`, with `sleep`), each cluster of
    `n` moves to the mean of its rows left under the namespace's clusters lease, and the
    rows go (`vector_ivf_maintenance.recentre_and_delete`). Every cluster moves: the copy's
    retention may have taken a row of a taken version that a centroid was computed from.
    A derived shadow's clusters, trained within its label sets, are dropped before its
    rows go (`vector_ivf_maintenance.drop_shadow_clusters`)."""
    from server.erasure.app import saga_steps  # it imports this module

    await saga_steps.wait_out_copy_fill(org, [n], sleep)
    await saga_steps.wait_out_fill(DOCUMENT_INDEX, org, [n], sleep)
    copies = steps_labels.version_copies(n, versions)
    await vector_ivf_maintenance.recentre_and_delete(
        org,
        copies,
        lambda ns, model: steps_memory.delete_chunk_ivf(org, ns, model, copies),
        whole=[n],
        namespaces=[n],
        erasure=erasure_id,
    )


def version_keys(versions: Iterable[int]) -> list[str]:
    """A wait row's `decision_keys` naming `versions` (`VERSION_KEY`)."""
    return [f"{VERSION_KEY}{v}" for v in sorted(versions)]


def draft_keys(draft_ids: Iterable[str]) -> list[str]:
    """A wait row's `decision_keys` naming the drafts `draft_ids` (`DRAFT_KEY`)."""
    return [f"{DRAFT_KEY}{i}" for i in sorted(draft_ids)]


def _named_drafts(rows: Sequence[Mapping[str, Any]]) -> dict[str, list[str]]:
    """address -> the drafts each wait row of `rows` names (`DRAFT_KEY`)."""
    return {
        str(r["source_uri"]): [
            str(k).removeprefix(DRAFT_KEY)
            for k in r.get("decision_keys") or ()
            if str(k).startswith(DRAFT_KEY)
        ]
        for r in rows
    }


def named_versions(row: Mapping[str, Any]) -> frozenset[int]:
    """The versions the wait row `row` names (`VERSION_KEY`)."""
    return frozenset(
        int(str(k).removeprefix(VERSION_KEY))
        for k in row.get("decision_keys") or ()
        if str(k).startswith(VERSION_KEY)
    )


def _named_versions(rows: Sequence[Mapping[str, Any]]) -> dict[str, frozenset[int]]:
    """address -> the versions each wait row of `rows` names (`named_versions`)."""
    return {str(r["source_uri"]): named_versions(r) for r in rows}


async def release_reached(
    org: str,
    namespace: str,
    docs: Sequence[str],
    *,
    erasure_id: str,
    rows: Sequence[Mapping[str, Any]],
) -> None:
    """A released hold's addresses the step left held (`WAIT_SCOPE`, `DRAFT_WAIT_SCOPE`):
    the drafts each wait row names, each whole by its id, then the versions it names,
    those the step would have taken. An address whose row names no version holds no
    document of the step's, and the document steps do not run there. The stored versions
    are read first: a document whose stored versions are all named goes whole through the
    document steps, with any version written after the read; one written again during the
    hold before the read loses the named versions alone, since the release cannot judge
    the newer ones. In a derived shadow, before those versions go, go the open row and
    every version of each episode with a version of a taken version's label that no other
    version carries (`_sweep`): the labels are read from the rows of `loom.documents` the
    versions' delete takes last, so a release stopped part way reads them again while one
    is left. The sweep runs again once the versions went, with the labels read: a wave
    that read a taken version's label while its row was stored (a pass raising an episode
    from its parse, still in force) may have written an episode of it since. A wave that
    read the label before the row went and writes after the second sweep, or one that
    writes between the rows' delete and a second sweep a failure stopped, leaves its
    episode, served to no reader. An episode at such an address whose label is none of
    theirs stays, as one of a label whose version went before the hold. Both note their
    vector copies for the leg's index rebuild (`hold_waits.note_index_due`), whose rows
    wait until the copies are gone. ReleaseLeft for those still held or left by a step.
    Decision statements: a short read erases a document or draft a hold still keeps."""
    named, drafted = _named_versions(rows), _named_drafts(rows)
    with decision_reads():
        held = await legal_holds.held_documents(org, namespace, docs)
        if ids := [i for uri in docs if uri not in held for i in drafted.get(uri, ())]:
            await steps_labels.delete_drafts(org, namespace, ids)
        free = [uri for uri in docs if uri not in held and named.get(uri)]
        stored = await steps_labels.stored_versions(org, namespace, free) if free else {}
        empty: frozenset[int] = frozenset()
        whole = [u for u in free if stored.get(u, empty) <= named[u]]
        written = set(free) - set(whole)  # each has a stored version the row does not name
        taken = {u: sorted(named.get(u, empty) & stored[u]) for u in sorted(written)}
        left = list(held)
        if whole:
            left += await hold_waits.run_page(org, namespace, whole, erasure_id=erasure_id)
        shadow = is_shadow(namespace) and any(taken.values())
        labelled = await steps_labels.version_labels(org, namespace, taken) if shadow else []
        if labelled:
            await _sweep(org, namespace, labelled, taken)
        await _erase_versions(org, erasure_id, namespace, taken)
        if labelled:
            await _sweep(org, namespace, labelled, taken)
    if left:
        raise hold_waits.ReleaseLeft(sorted(left))


async def _sweep(
    org: str,
    namespace: str,
    labelled: Sequence[tuple[str, int, Sequence[str]]],
    taken: Mapping[str, Sequence[int]],
) -> None:
    """The open row and every version of each episode of the derived shadow `namespace`
    with a version of one of the taken versions' labels (`labelled`) that no version but
    those of `taken` carries (`steps_labels.labelled_episodes`)."""
    found = await steps_labels.labelled_episodes(org, namespace, labelled, leaving=taken)
    await steps_labels.delete_episodes(org, namespace, found)


hold_waits.RELEASE_RUNNERS[WAIT_SCOPE] = hold_waits.ReleaseRunner(run=release_reached)
hold_waits.RELEASE_RUNNERS[DRAFT_WAIT_SCOPE] = hold_waits.ReleaseRunner(run=release_reached)
