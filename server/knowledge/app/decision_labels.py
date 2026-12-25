"""knowledge.suites.decision_label: the labellers of a namespace's deployment decision
stratum (docs/features/memory/decision-strata.md).

A namespace writer labels the sampled items of the namespace's open task. A claim takes a
whole set at once, every item of it, and only a set whose every item the caller's own read
admits: an item of the namespace by the op's role, a per-item item by the checked list
read every knowledge read runs. No call reads another person's access. A labelling set
seats two labellers, and a third only while one of its items has two labels that
disagree, to adjudicate it; a precision item (a mined decision, reviewed with
`decision.review`) seats one reviewer. Seats go in claim order, and a claim reads the
set's claims again after writing its own, so two claims racing for the last seat never
seat both. A seat goes by when its claim row was written, which can be before it is
seen: a claim can lose its seat to a racing one written first and seen later, and a label
or adjudication by a holder outside the seats it needs answers `not_seated`.

Every action but `release` reads the caller's sets again before it answers: a set with
an item the caller's read no longer admits is released whole, which voids the caller's
labels in it; an item whose document moved past its pinned revision is pinned again
while no one labelled it, and reads `drifted` once someone did. A label or adjudication
whose own read pinned an item it names again answers `item_changed`, since its spans
were read at the old revision. An item the caller holds no claim on, or no longer reads,
answers `not_assigned`, so the refusal says nothing of its access list. A label holds
spans, pointers and dates, never an item's words.

Every action waits until every live process runs `DECISION_STRATA_MIGRATION`, since each
can write through that recheck.
"""

from __future__ import annotations

import asyncio
import json
from collections import defaultdict
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from itertools import batched
from typing import Any, Final

from server.auth.context import current_auth
from server.auth.own_namespace import person_behind
from server.core.errors import (
    AuthInsufficientError,
    NotFoundError,
    OverloadedError,
    PreconditionFailedError,
    ValidationError,
)
from server.knowledge.api.models_decision_strata import (
    DecisionLabelInput,
    DecisionLabelOutput,
    GoldDecisionIn,
    LabelItemOut,
    PointerIn,
    SpanIn,
)
from server.knowledge.app import record_writes
from server.knowledge.app.decision_strata import (
    admitted,
    item_out,
    live_heads,
    require_fleet,
    written_by,
)
from server.knowledge.app.people import PersonUnresolved, folded_person
from server.knowledge.domain import decision_strata as ds
from server.knowledge.domain.discussion import Turn, TurnMap
from server.knowledge.store import decision_strata as store
from server.knowledge.store import documents
from server.knowledge.store.discussion_turns import turn_maps_many
from server.knowledge.store.documents import RevisionHead
from server.memory.app.decision_sample import ReviewOutcome, review_outcomes

# not a setting: the candidate sets one claim checks with the caller's own read
CLAIM_CHECKED: Final = 64

_Address = tuple[str, str]  # (item_namespace, source_uri)


def _address(row: Mapping[str, Any]) -> _Address:
    return str(row["item_namespace"]), str(row["source_uri"])


def _not_assigned(message: str = "you hold no claim on this item") -> AuthInsufficientError:
    return AuthInsufficientError(message, reason="not_assigned")


def _not_seated() -> PreconditionFailedError:
    return PreconditionFailedError(
        "earlier claims hold this set's seats, and a third seat adjudicates only while an"
        " item's two labels disagree: release the set to give it back",
        reason="not_seated",
    )


def _nobody(item: str, span: ds.Span) -> str:
    return ""


# --- who and which task ---------------------------------------------------------------------


async def labeller_of(org: str) -> str:
    """The person the credential stands for, folded onto one spelling, never the body's.
    403 `person_required` with no person behind it; a directory that ties it to two
    accounts refuses it (403), and one that cannot be read answers 503, as a knowledge
    report's writer is resolved: a label is never stored under a spelling that stops
    matching once it folds."""
    subject = person_behind(current_auth())
    try:
        person = await folded_person(org, subject) if subject else ""
    except PersonUnresolved as e:
        raise e.refusal("a label") from e
    if not person:
        raise AuthInsufficientError(
            "labelling needs a person: sign in, or call with a personal token",
            reason="person_required",
        )
    return person


def _task_closed(task_id: str) -> PreconditionFailedError:
    return PreconditionFailedError(
        "no decision sample task is open here; an admin draws one",
        reason="task_closed",
        task_id=task_id,
    )


async def _task(input: DecisionLabelInput) -> dict[str, Any] | None:
    """The task acted on: the named one, else the namespace's open one. None only for a
    `list` that names no task while none is open. A named task of another namespace, or
    of none, is missing (404); any other action without an open task, or naming a
    closed one, answers 409 `task_closed`."""
    if input.task_id:
        row = await store.task(input.org, input.namespace, input.task_id)
        if row is None:
            raise NotFoundError("no decision sample task with this id in the namespace")
    else:
        row = await store.latest_task(input.org, input.namespace)
        if row is not None and row["state"] != "open":
            row = None
        if row is None and input.action == "list":
            return None
    if row is None or (row["state"] != "open" and input.action != "list"):
        raise _task_closed(row["task_id"] if row is not None else "")
    return row


@dataclass(frozen=True, slots=True)
class _Call:
    input: DecisionLabelInput
    labeller: str
    task: Mapping[str, Any]

    @property
    def org(self) -> str:
        return self.input.org

    @property
    def namespace(self) -> str:
        return self.input.namespace

    @property
    def task_id(self) -> str:
        return str(self.task["task_id"])

    def answer(
        self, items: Sequence[LabelItemOut] = (), *, none_left: bool = False
    ) -> DecisionLabelOutput:
        return DecisionLabelOutput(
            task_id=self.task_id,
            task_state=self.task["state"],
            items=list(items),
            none_left=none_left,
        )


async def handle_decision_label(input: DecisionLabelInput) -> DecisionLabelOutput:
    await require_fleet()
    labeller = await labeller_of(input.org)
    task = await _task(input)
    if task is None:
        return DecisionLabelOutput(task_state="none")
    call = _Call(input, labeller, task)
    if task["state"] != "open":  # a `list` of a closed task
        return call.answer()
    return await _ACTIONS[input.action](call)


def label_audit_subject(input: DecisionLabelInput, response: dict[str, Any]) -> dict[str, Any]:
    """What the audit row records: the action, the task and its state, and the items acted
    on by id, never a label."""
    items = response.get("items") or []
    return {
        "org": input.org,
        "namespace": input.namespace,
        "action": input.action,
        "task_id": str(response.get("task_id") or ""),
        "task_state": str(response.get("task_state") or ""),
        "item_id": input.item_id,
        "items": [str(i.get("item_id") or "") for i in items] if input.action == "claim" else [],
    }


# --- a set's rows ---------------------------------------------------------------------------


@dataclass(slots=True)
class _Set:
    """One set's rows: its items, and every claim, label and adjudication on them."""

    set_id: str
    kind: str
    items: dict[str, dict[str, Any]] = field(default_factory=dict)
    claims: list[ds.ClaimRow] = field(default_factory=list)
    # item id -> labeller -> their label, and their adjudication
    labels: dict[str, dict[str, ds.Label]] = field(default_factory=lambda: defaultdict(dict))
    adjudications: dict[str, dict[str, ds.Label]] = field(default_factory=lambda: defaultdict(dict))

    def holds(self, labeller: str) -> bool:
        return labeller in ds.holders(self.claims)

    def ordered(self) -> list[dict[str, Any]]:
        """The items, the sampled document first, then by id."""
        return [self.items[i] for i in sorted(self.items, key=lambda i: (i != self.set_id, i))]


def _all_items(sets: Iterable[_Set]) -> list[dict[str, Any]]:
    return [row for s in sets for row in s.items.values()]


def _sets(rows: Iterable[Mapping[str, Any]]) -> dict[str, _Set]:
    sets: dict[str, _Set] = {}
    for r in rows:
        s = sets.setdefault(str(r["set_id"]), _Set(str(r["set_id"]), str(r["item_kind"])))
        item_id, who = str(r["item_id"]), str(r["labeller"])
        match r["row_kind"]:
            case "item":
                s.items[item_id] = dict(r)
            case "claim":
                s.claims.append(ds.ClaimRow(who, r["state"] == "held", r["ts"]))
            case "label":
                s.labels[item_id][who] = ds.label_from_json(str(r["body"]))
            case "adjudication":
                s.adjudications[item_id][who] = ds.label_from_json(str(r["body"]))
    return sets


def _copied(call: _Call, row: Mapping[str, Any], **changes: Any) -> dict[str, Any]:
    """A row that replaces item row `row`: every column of it, then `changes`."""
    return {k: row[k] for k in store.COLUMNS} | {
        "org": call.org,
        "namespace": call.namespace,
        **changes,
    }


def _marked(call: _Call, row: Mapping[str, Any], row_kind: str, **columns: Any) -> dict[str, Any]:
    """A claim, label or adjudication row of the caller on item row `row`, with the item's
    address and set."""
    return {k: row[k] for k in store.ITEM_COLUMNS} | {
        "org": call.org,
        "namespace": call.namespace,
        "row_kind": row_kind,
        "labeller": call.labeller,
        "body": "",
        "state": "",
        **written_by(),
        **columns,
    }


def _claims(call: _Call, rows: Iterable[Mapping[str, Any]], state: str) -> list[dict[str, Any]]:
    """One claim row per item row, every item of a set in one insert, so the caller's rows
    in a set share a state."""
    return [_marked(call, row, "claim", state=state) for row in rows]


async def _heads(org: str, rows: Iterable[Mapping[str, Any]]) -> dict[_Address, RevisionHead]:
    return await live_heads(
        org, ({"namespace": ns, "source_uri": uri} for ns, uri in map(_address, rows))
    )


def _moved(
    call: _Call, sets: Mapping[str, _Set], heads: Mapping[_Address, RevisionHead]
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """The rows for the items of `sets` whose document moved past their pinned revision:
    pinned again while no holder labelled it, `drifted` once one did. Each copies the item
    row, which takes the change in place too. Answers them and the items pinned again,
    by id, with their new revision."""
    writes: list[dict[str, Any]] = []
    repinned: dict[str, int] = {}
    for s in sets.values():
        held = set(ds.holders(s.claims))
        for item_id, row in s.items.items():
            head = heads.get(_address(row))
            if head is None or row["state"] == "drifted" or head.revision <= int(row["revision"]):
                continue
            marked = set(s.labels.get(item_id, ())) | set(s.adjudications.get(item_id, ()))
            if marked & held:
                changes: dict[str, Any] = {"state": "drifted"}
            else:
                changes = {"revision": head.revision}
                repinned[item_id] = head.revision
            writes.append(_copied(call, row, **changes))
            row.update(changes)
    return writes, repinned


async def _recheck(
    call: _Call, sets: dict[str, _Set]
) -> tuple[dict[_Address, RevisionHead], dict[str, int]]:
    """Read the caller's `sets` again against their read and the live documents: release a
    set with an item the caller's read no longer admits (dropped from `sets`), and pin
    again or drift each item whose document moved on (`_moved`). Answers the live heads
    and the items pinned again."""
    shown = await admitted(call.org, call.namespace, _all_items(sets.values()))
    lost = [s for s in sets.values() if not shown.issuperset(s.items)]
    for s in lost:
        del sets[s.set_id]
    heads = await _heads(call.org, _all_items(sets.values()))
    moved, repinned = _moved(call, sets, heads)
    writes = _claims(call, _all_items(lost), "released") + moved
    if writes:
        await store.insert_rows(writes)
    return heads, repinned


# --- what the rows say ----------------------------------------------------------------------


@dataclass(slots=True)
class _Standing:
    """What some sets' rows say now: the turn maps read for them, whether each item's two
    labels disagree, and each precision item's review."""

    maps: dict[_Address, TurnMap]
    disputes: dict[str, bool]  # item id -> its two labels disagree
    reviews: dict[tuple[str, str], ReviewOutcome]
    person: Callable[[str, ds.Span], str] = _nobody

    def turn_map(self, row: Mapping[str, Any]) -> TurnMap | None:
        return self.maps.get(_address(row))

    def disputed(self, s: _Set) -> bool:
        """One of the set's items has two labels that disagree."""
        return any(self.disputes.get(i) for i in s.items)

    def seated(self, s: _Set) -> tuple[str, ...]:
        return ds.claimants(s.claims, kind=s.kind, disputed=self.disputed(s))

    def adjudication(self, s: _Set, item_id: str) -> ds.Label | None:
        """The item's adjudication by the set's seated third, if any."""
        seated = self.seated(s)
        if len(seated) < 3:
            return None
        return s.adjudications.get(item_id, {}).get(seated[2])


async def _texts(org: str, rows: Iterable[Mapping[str, Any]]) -> dict[_Address, str]:
    """The live text of each row's document, one read per namespace."""
    by_namespace: dict[str, set[str]] = defaultdict(set)
    for ns, uri in map(_address, rows):
        by_namespace[ns].add(uri)
    found = await asyncio.gather(
        *(documents.get_many_by_uris(org, ns, sorted(uris)) for ns, uris in by_namespace.items())
    )
    return {(d.namespace, d.source_uri): d.content for docs in found for d in docs}


async def _standing(call: _Call, sets: Mapping[str, _Set], *, turns: bool = True) -> _Standing:
    """Read what `sets` need: the names a comparison of two labels needs, the reviews of
    their precision items, and with `turns` every item's turn map at its pinned revision,
    for an answer's turn counts and a label's spans; without, only the maps a name is
    read from. A name is read only where two labellers marked a person at different
    spans."""
    rows = _all_items(sets.values())
    by_item = {str(r["item_id"]): r for r in rows}
    pairs: dict[str, list[tuple[str, ds.Label]]] = {}
    for s in sets.values():
        if s.kind != "labelling":
            continue
        seated = ds.claimants(s.claims, kind=s.kind)
        for item_id, row in s.items.items():
            effective = ds.effective_labels(seated, s.labels.get(item_id, {}))
            if len(effective) == 2 and row["state"] != "drifted":
                pairs[item_id] = effective
    asked = {
        named
        for effective in pairs.values()
        for named in ds.compared_people(effective[0][1].decisions, effective[1][1].decisions)
    }
    precision = [
        (str(r["item_namespace"]), str(r["memory_id"]))
        for r in rows
        if r["item_kind"] == "precision"
    ]
    mapped = rows if turns else [by_item[i] for i in {i for i, span in asked if span.turn}]
    maps_by_key, texts, reviews = await asyncio.gather(
        turn_maps_many(call.org, [(*_address(r), int(r["revision"])) for r in mapped]),
        _texts(call.org, (by_item[i] for i in {i for i, span in asked if not span.whole_turn})),
        review_outcomes(call.org, precision),
    )
    maps = {(ns, uri): tm for (ns, uri, _), tm in maps_by_key.items()}
    names = {
        (i, span): ds.person_named(
            span, texts.get(_address(by_item[i]), ""), _turns(maps.get(_address(by_item[i])))
        )
        for i, span in asked
    }
    standing = _Standing(maps, {}, reviews, lambda i, span: names.get((i, span), ""))
    standing.disputes = {
        i: ds.disputed(effective, person=standing.person) for i, effective in pairs.items()
    }
    return standing


def _turns(tm: TurnMap | None) -> Sequence[Turn] | None:
    return tm.turns if tm is not None else None


def _span_in(span: ds.Span) -> SpanIn:
    return SpanIn(turn=span.turn, start=span.start, end=span.end)


def _wire(decisions: Iterable[ds.GoldDecision]) -> list[GoldDecisionIn]:
    return [
        GoldDecisionIn(
            ref=g.ref,
            support=[_span_in(s) for s in g.support],
            maker=_span_in(g.maker) if g.maker is not None else None,
            owner=_span_in(g.owner) if g.owner is not None else None,
            due=g.due,
            same_as=[PointerIn(item_id=p.item, span=_span_in(p.span)) for p in g.same_as],
        )
        for g in decisions
    ]


def _item(
    call: _Call, s: _Set, row: Mapping[str, Any], standing: _Standing, *, detail: bool
) -> LabelItemOut:
    """Item `row` as the caller sees it; with `detail`, their label (or, for the set's
    seated third, the item's adjudication) and, to that third while the item needs
    adjudication, both labels."""
    item_id = str(row["item_id"])
    tm = standing.turn_map(row)
    out = LabelItemOut(
        **item_out(call.namespace, row).model_dump(),
        state="claimed",
        turns=len(tm.turns) if tm is not None else 0,
    )
    if s.kind == "precision":
        review = standing.reviews.get((str(row["item_namespace"]), str(row["memory_id"])))
        out.state = "reviewed" if review not in (None, "pending") else "claimed"
        return out
    seated = standing.seated(s)
    effective = ds.effective_labels(seated, s.labels.get(item_id, {}))
    adjudication = standing.adjudication(s, item_id)
    adjudicator = len(seated) == 3 and seated[2] == call.labeller
    out.state = (
        "drifted"
        if row["state"] == "drifted"
        else ds.label_state(
            call.labeller,
            effective,
            agreed=standing.disputes.get(item_id) is False,
            adjudicated=adjudication is not None,
        )
    )
    own = adjudication if adjudicator else s.labels.get(item_id, {}).get(call.labeller)
    out.label_version = own.version if own is not None else 0
    if detail:
        out.label = _wire(own.decisions) if own is not None else []
        if adjudicator and standing.disputes.get(item_id):
            out.other_labels = [_wire(label.decisions) for _, label in effective]
    return out


def _items(
    call: _Call,
    sets: Iterable[_Set],
    standing: _Standing,
    heads: Mapping[_Address, RevisionHead],
    *,
    detail: str = "",
) -> list[LabelItemOut]:
    """Every live item of `sets`, set by set; `detail` names the item answered whole."""
    return [
        _item(call, s, row, standing, detail=row["item_id"] == detail)
        for s in sets
        for row in s.ordered()
        if _address(row) in heads and (not detail or row["item_id"] == detail)
    ]


# --- the actions ----------------------------------------------------------------------------


async def list_claims(call: _Call) -> DecisionLabelOutput:
    """The caller's claimed sets of the kind, read again, by reference."""
    kind = call.input.item_kind
    held = await store.held_by(call.org, call.namespace, call.task_id, call.labeller, kind)
    sets = _sets(await store.set_rows(call.org, call.namespace, call.task_id, held))
    heads, _ = await _recheck(call, sets)
    standing = await _standing(call, sets)
    return call.answer(_items(call, sorted(sets.values(), key=lambda s: s.set_id), standing, heads))


@dataclass(slots=True)
class _Scan:
    """A claim's view of the task's sets of one kind."""

    items: dict[str, list[dict[str, Any]]] = field(default_factory=lambda: defaultdict(list))
    claims: dict[str, list[ds.ClaimRow]] = field(default_factory=lambda: defaultdict(list))
    order: dict[str, int] = field(default_factory=dict)  # set -> its place in the hash order
    claimed: set[str] = field(default_factory=set)  # sets the caller ever claimed


async def _scan(call: _Call) -> _Scan:
    seed = ds.rule_from_json(str(call.task["body"])).seed
    rows = await store.claim_scan(
        call.org,
        call.namespace,
        call.task_id,
        kind=call.input.item_kind,
        labeller=call.labeller,
        seed=seed,
    )
    out = _Scan()
    for r in rows:
        set_id = str(r["set_id"])
        if r["row_kind"] == "item":
            out.items[set_id].append(dict(r))
            out.order[set_id] = int(r["h"])
        else:
            out.claims[set_id].append(
                ds.ClaimRow(str(r["labeller"]), r["state"] == "held", r["ts"])
            )
            if r["labeller"] == call.labeller:
                out.claimed.add(set_id)
    return out


async def _with_room(call: _Call, scan: _Scan, part: Sequence[str]) -> list[str]:
    """The sets of `part` with a seat for the caller, in order. A precision item has one
    while no one holds it and no person's review of its decision stands; a labelling set
    while fewer than two hold it, or two do and one of its items needs adjudication."""
    held = {s: ds.holders(scan.claims.get(s, ())) for s in part}
    if call.input.item_kind == "precision":
        free = [s for s in part if not held[s]]
        reviews = await review_outcomes(
            call.org,
            [(str(r["item_namespace"]), str(r["memory_id"])) for s in free for r in scan.items[s]],
        )
        return [
            s
            for s in free
            if all(
                reviews.get((str(r["item_namespace"]), str(r["memory_id"]))) == "pending"
                for r in scan.items[s]
            )
        ]
    pairs = [s for s in part if len(held[s]) == 2]
    disputed: set[str] = set()
    if pairs:
        sets = _sets(await store.set_rows(call.org, call.namespace, call.task_id, pairs))
        standing = await _standing(call, sets, turns=False)
        disputed = {s.set_id for s in sets.values() if standing.disputed(s)}
    return [s for s in part if len(held[s]) < 2 or s in disputed]


async def claim(call: _Call) -> DecisionLabelOutput:
    """Seat the caller in up to `count` sets of the kind, in their own hash order of the
    task's sets: sets they never claimed, with an undrifted item and a seat free, whose
    every item their read admits and one of which is live. Every item of a set is claimed
    in one insert, then the sets are read again: an item whose document moved on is
    pinned again or drifts, as every recheck does, and a set where the write did not seat
    the caller is released whole."""
    scan = await _scan(call)
    eligible = sorted(
        (
            s
            for s in scan.order
            if s not in scan.claimed and any(r["state"] != "drifted" for r in scan.items[s])
        ),
        key=lambda s: (scan.order[s], s),
    )
    candidates: list[str] = []
    for part in batched(eligible, CLAIM_CHECKED):
        candidates += await _with_room(call, scan, part)
        if len(candidates) >= CLAIM_CHECKED:
            break
    candidates = candidates[:CLAIM_CHECKED]
    rows = [r for s in candidates for r in scan.items[s]]
    heads, shown = await asyncio.gather(
        _heads(call.org, rows), admitted(call.org, call.namespace, rows)
    )
    chosen = [
        s
        for s in candidates
        if all(r["item_id"] in shown for r in scan.items[s])
        and any(r["state"] != "drifted" and _address(r) in heads for r in scan.items[s])
    ][: call.input.count]
    if not chosen:
        return call.answer(none_left=True)
    await store.insert_rows(_claims(call, (r for s in chosen for r in scan.items[s]), "held"))
    sets = _sets(await store.set_rows(call.org, call.namespace, call.task_id, chosen))
    writes, _ = _moved(call, sets, heads)  # before the standing reads the pinned turn maps
    standing = await _standing(call, sets)
    lost = [s for s in sets.values() if call.labeller not in standing.seated(s)]
    writes += _claims(call, _all_items(lost), "released")
    if writes:
        await store.insert_rows(writes)
    gone = {s.set_id for s in lost}
    kept = [sets[s] for s in chosen if s in sets and s not in gone]
    return call.answer(_items(call, kept, standing, heads), none_left=not kept)


async def _one(
    call: _Call,
) -> tuple[_Set, dict[str, Any], dict[_Address, RevisionHead], dict[str, int]]:
    """The set holding the named item, read again, while the caller holds a claim on it
    and the item is live; else 403 `not_assigned`, whatever the reason. With the item's
    row, the live heads and the items the read pinned again."""
    item_id = call.input.item_id
    sets = _sets(await store.item_set_rows(call.org, call.namespace, call.task_id, item_id))
    s = next(iter(sets.values()), None)
    if s is None or item_id not in s.items or not s.holds(call.labeller):
        raise _not_assigned()
    heads, repinned = await _recheck(call, sets)
    if s.set_id not in sets or _address(s.items[item_id]) not in heads:
        raise _not_assigned()
    return s, s.items[item_id], heads, repinned


async def get(call: _Call) -> DecisionLabelOutput:
    """One claimed item by reference, with the caller's label. It reads no decision."""
    s, _, heads, _ = await _one(call)
    standing = await _standing(call, {s.set_id: s})
    return call.answer(_items(call, [s], standing, heads, detail=call.input.item_id))


async def release(call: _Call) -> DecisionLabelOutput:
    """Give back the set holding the named item, every item of it."""
    sets = _sets(
        await store.item_set_rows(call.org, call.namespace, call.task_id, call.input.item_id)
    )
    s = next(iter(sets.values()), None)
    if s is None or call.input.item_id not in s.items or not s.holds(call.labeller):
        raise _not_assigned()
    await store.insert_rows(_claims(call, s.items.values(), "released"))
    return call.answer()


async def _set_items(call: _Call, s: _Set, standing: _Standing) -> dict[str, ds.Item]:
    """The set's items as the gold check reads them, at their pinned revisions."""
    plain = [r for r in s.items.values() if standing.turn_map(r) is None]
    texts = await _texts(call.org, plain)
    return {
        item_id: ds.label_item(
            item_id,
            origin=str(row["origin"]),
            set_id=s.set_id,
            scope=item_id if row["per_item"] else str(row["item_namespace"]),
            turns=_turns(standing.turn_map(row)),
            text_chars=len(texts.get(_address(row), "")),
        )
        for item_id, row in s.items.items()
    }


def _gold_json(d: GoldDecisionIn, item_id: str) -> dict[str, Any]:
    raw = d.model_dump(mode="json", exclude_none=True)
    raw["same_as"] = [{"item": p["item_id"], "span": p["span"]} for p in raw["same_as"]]
    return raw | {"item": item_id}


async def _checked(
    call: _Call, s: _Set, item_id: str, standing: _Standing
) -> tuple[ds.GoldDecision, ...]:
    """The sent decisions as gold of the item: every span inside its item at the pinned
    revision, every pointer to another item of the set. A pointer resolves to a decision
    once the set's gold is settled, so the items label in any order. 422
    `invalid_labels` with one line per problem in `lines`."""
    lines: list[str] = []
    gold: list[ds.GoldDecision] = []
    for n, d in enumerate(call.input.decisions):
        try:
            gold.append(ds.gold_from_json(_gold_json(d, item_id)))
        except ValueError as e:
            lines.append(f"decisions[{n}].{e}")
    if not lines:
        lines = ds.check_gold(await _set_items(call, s, standing), gold, resolve=False)
    if lines:
        raise ValidationError(
            "the label does not fit its item", reason="invalid_labels", lines=lines
        )
    return tuple(gold)


def _writing(call: _Call, row_kind: str) -> Any:
    """One write of the caller's label or adjudication of the item at a time."""
    key = [call.org, call.namespace, call.task_id, call.input.item_id, call.labeller]
    return record_writes.claim(f"decision-strata-{row_kind}:" + json.dumps(key))


def _unchanged(call: _Call, row: Mapping[str, Any], repinned: Mapping[str, int]) -> None:
    """409 `item_changed` for a drifted item, and for an item the sent decisions name (the
    labelled one, or one a pointer names) that this call's read pinned again: the
    caller read its spans at the old revision. The refusal names each such item's new
    revision in `revisions`."""
    if row["state"] == "drifted":
        raise PreconditionFailedError(
            "the item's document changed after it was labelled", reason="item_changed"
        )
    named = {call.input.item_id, *(p.item_id for d in call.input.decisions for p in d.same_as)}
    moved = {item: repinned[item] for item in sorted(named & repinned.keys())}
    if moved:
        raise PreconditionFailedError(
            "an item the label names changed since it was read: read it again and label it"
            " at its new revision",
            reason="item_changed",
            revisions=moved,
        )


def _seat(call: _Call, s: _Set, standing: _Standing, row_kind: str) -> None:
    """The caller's seat in the set allows the write: a label by one of its two
    labellers, an adjudication by its third of an item whose two labels disagree (409
    `not_disputed` otherwise). A labeller adjudicating, or a seated third labelling, is
    403 `not_assigned`; a holder past the seats the write needs is 409 `not_seated`."""
    labellers = ds.SEATS["labelling"]
    seat = ds.holders(s.claims).index(call.labeller)  # `_one` found the caller holding it
    if row_kind == "label":
        if seat < labellers:
            return
        if call.labeller in standing.seated(s):
            raise _not_assigned("you hold this set to adjudicate: send the adjudicate action")
        raise _not_seated()
    if seat < labellers:
        raise _not_assigned("you label this set: its third claimant adjudicates")
    if seat > labellers:
        raise _not_seated()
    if not standing.disputes.get(call.input.item_id):
        raise PreconditionFailedError(
            "the item's two labels do not disagree", reason="not_disputed"
        )


async def _write(call: _Call, row_kind: str) -> DecisionLabelOutput:
    """`label` or `adjudicate` the named item: checked, under the item's write claim, by
    the seat the write needs (`_seat`), and only over the version `if_version` names (0:
    none yet), else 409 `stale`. A precision item takes no label (422
    `review_in_queue`), and a changed item none either (409 `item_changed`, `_unchanged`).
    Answers as `get`."""
    async with _writing(call, row_kind) as mine:
        if not mine:
            raise OverloadedError("another write of this label is running; retry", retry_after_s=5)
        s, row, _, repinned = await _one(call)
        item_id = call.input.item_id
        if s.kind == "precision":
            raise ValidationError(
                "a sampled decision is reviewed with decision.review, not labelled",
                reason="review_in_queue",
            )
        _unchanged(call, row, repinned)
        standing = await _standing(call, {s.set_id: s})
        _seat(call, s, standing, row_kind)
        gold = await _checked(call, s, item_id, standing)
        earlier = (s.labels if row_kind == "label" else s.adjudications).get(item_id, {})
        version = earlier[call.labeller].version if call.labeller in earlier else 0
        if call.input.if_version != version:
            raise PreconditionFailedError(
                "the label changed since you read it", reason="stale", label_version=version
            )
        label = ds.Label(version + 1, gold)
        await store.insert_rows([_marked(call, row, row_kind, body=ds.label_to_json(label))])
    return await get(call)


async def label(call: _Call) -> DecisionLabelOutput:
    return await _write(call, "label")


async def adjudicate(call: _Call) -> DecisionLabelOutput:
    return await _write(call, "adjudication")


_ACTIONS: Final[Mapping[str, Callable[[_Call], Awaitable[DecisionLabelOutput]]]] = {
    "list": list_claims,
    "claim": claim,
    "get": get,
    "label": label,
    "adjudicate": adjudicate,
    "release": release,
}
