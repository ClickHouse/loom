"""knowledge.suites.decision_sample: a namespace's deployment decision stratum
(docs/features/memory/decision-strata.md).

A namespace admin, the measurement owner, draws one task at a time by a stated rule,
recorded with the task: per origin, a precision sample of mined decisions and a labelling
sample of documents, each origin by its own first rows in the seeded hash order, so a
small origin is never crowded out by a large one. The documents are drawn from the
documents alone, never from what the miner made of them, so the sample is fixed before
any miner output is shown. A sampled document of the namespace itself takes up to
`LINKED_MAX` documents linked to it into its set; a document read through its own list
(a mirror's) is drawn alone. A rolling source's items are never drawn: they expire within
its window, and so would their labels.

A reply names an item by reference and only when the caller's own read admits it: an
item of the namespace through the op's role, a per-item item through the checked list
read every knowledge read runs. The rest are counted in `hidden_items`. A per-item item
reads as the namespace with `access: per_item`, never as its mirror.

A report scores the task against the decision quality gate, per origin and per source:
precision from the people's reviews of the precision sample, recall from the labelled
documents' settled gold, each figure with its interval. Its latest is stored with the task
and read back by `get`. It writes nothing else: whether mining stays on is the admin's
call.

Every write waits until every live process runs `DECISION_STRATA_MIGRATION`: an older
process's erasure and privacy purge have no step for the table.
"""

from __future__ import annotations

import asyncio
import json
import secrets
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from itertools import batched
from typing import Any, Final

from server.auth import machines
from server.auth.context import current_auth
from server.core import leases
from server.core.ch import get_client
from server.core.datetimes import naive_utc_now_seconds, to_naive_utc
from server.core.decision_origins import RELEASED_DEFAULT_ORIGINS, STRATUM_ORIGINS
from server.core.errors import (
    NotFoundError,
    OverloadedError,
    PreconditionFailedError,
    ValidationError,
)
from server.knowledge.api.models_decision_strata import (
    DecisionSampleInput,
    DecisionSampleOutput,
    OriginFigures,
    OriginProgress,
    SampledItemOut,
    SampleRuleIn,
    SourceFigures,
)
from server.knowledge.api.models_knowledge import KnowledgeListInput
from server.knowledge.app.document_reads import checked_knowledge_list
from server.knowledge.domain import addresses, kinds
from server.knowledge.domain import decision_strata as ds
from server.knowledge.domain import sources as source_rules
from server.knowledge.domain.date_range import date_range
from server.knowledge.domain.decision_strata import (
    DECISION_STRATA_MIGRATION,
    LINKED_MAX,
    ORIGIN_KEYS,
    TASK_DAYS,
    WINDOW_DAYS_DEFAULT,
    WINDOW_DAYS_MAX,
    SampleRule,
    progress_counts,
    rule_from_json,
    rule_text,
    rule_to_json,
    sampled_id,
)
from server.knowledge.domain.discussion import Turn, TurnMap
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.store import decision_strata as store
from server.knowledge.store import documents
from server.knowledge.store.discussion_turns import turn_maps_many
from server.knowledge.store.mirrors import mirrors_of
from server.knowledge.store.sources import list_sources
from server.memory.app import decision_sample
from server.memory.app.provenance import writer_actor
from server.memory.domain.lineage import origin_of
from server.memory.domain.provenance import source_class_for

# not a setting: the links read per sampled document, of which the first LINKED_MAX live
# documents of mining sources not drawn already join its set
LINKS_READ: Final = 32
# not a setting: how long one draw holds its namespace's claim, its reads and its insert
DRAW_CLAIM_S: Final = 120.0
# not a setting: the addresses one checked list read looks for, its `uri_prefix` bound
_CHECKED_PREFIXES: Final = 8
# not a setting: the rows one checked list read takes; an item past them reads as hidden
_CHECKED_ROWS: Final = 500
_NO_PEOPLE: Final = json.dumps({"maker": False, "owner": False, "due": False})


async def require_fleet() -> None:
    """503 `rollout_incomplete` until every live replica runs `DECISION_STRATA_MIGRATION`:
    an older replica's erasure and privacy purge have no step for loom.decision_strata."""
    await machines.require_fleet(get_client(), DECISION_STRATA_MIGRATION)


async def handle_decision_sample(input: DecisionSampleInput) -> DecisionSampleOutput:
    if input.action == "draw":
        return await draw(input)
    row = await _named_task(input)
    if row is None:
        return DecisionSampleOutput(
            state="none", public_default_origins=list(RELEASED_DEFAULT_ORIGINS)
        )
    if input.action == "report":
        return await report(input, row)
    if input.action == "close":
        row = await close(input.org, input.namespace, row)
    return await get(input, row)


def sample_audit_subject(input: DecisionSampleInput, response: dict[str, Any]) -> dict[str, Any]:
    """What the audit row records: the action, the task and its state, never an item."""
    return {
        "org": input.org,
        "namespace": input.namespace,
        "action": input.action,
        "task_id": str(response.get("task_id") or ""),
        "state": str(response.get("state") or ""),
    }


async def _named_task(input: DecisionSampleInput) -> dict[str, Any] | None:
    """The task `task_id` names, '' the latest; None when the namespace has none. A named
    task of another namespace, or of none, is missing (404)."""
    if not input.task_id:
        return await store.latest_task(input.org, input.namespace)
    row = await store.task(input.org, input.namespace, input.task_id)
    if row is None:
        raise NotFoundError("no decision sample task with this id in the namespace")
    return row


# --- draw -----------------------------------------------------------------------------------


async def draw(input: DecisionSampleInput) -> DecisionSampleOutput:
    """Draw a new task by `input.rule` and answer it as `get` does. 409 `task_open` while
    a task is open."""
    await require_fleet()
    org, namespace = input.org, input.namespace
    claim = "decision-strata:" + json.dumps([org, namespace])
    async with leases.holding(claim, ttl_s=DRAW_CLAIM_S) as held:
        if not held:
            raise OverloadedError(
                "another draw of this namespace is running; retry shortly", retry_after_s=5
            )
        latest = await store.latest_task(org, namespace)
        if latest is not None and latest["state"] == "open":
            raise PreconditionFailedError(
                "a decision sample task is open in this namespace; close it before drawing another",
                reason="task_open",
                task_id=latest["task_id"],
            )
        sources = await list_sources(org, namespace)
        rule = resolve_rule(input.rule or SampleRuleIn(), [s.name for s in sources])
        mining = [
            s.name for s in sources if mines(s) and (not rule.sources or s.name in rule.sources)
        ]
        mirrors = await mirrors_of(org, [namespace], live_only=True)
        rows = await _drawn_rows(org, namespace, rule, mining, mirrors)
        await store.insert_rows(rows)
    task = rows[0]
    return await get(input.model_copy(update={"task_id": task["task_id"]}), task)


def mines(src: KnowledgeSource) -> bool:
    """A source whose items a stratum draws: its `mine_decisions` switch is on, a mirrored
    source's too, and it is not rolling, since a rolling copy's expiry would take its labels
    with it. A source rolls when its kind's terms bound how long a copy is kept, unless a
    worker writes it."""
    spec = kinds.spec(src.kind)
    rolling = (
        spec is not None
        and spec.ceiling.storage == "bounded"
        and not source_rules.is_worker_source(src)
    )
    return src.mine_decisions and not rolling


def resolve_rule(asked: SampleRuleIn, names: Sequence[str]) -> SampleRule:
    """`asked` with every default filled in: all five origins, the 90 days before now, a
    fresh seed. 422 `window` for an empty window or one wider than `WINDOW_DAYS_MAX`
    days, `unknown_source` naming a source the namespace does not hold."""
    until = asked.until.astimezone(UTC) if asked.until else datetime.now(UTC)
    since = asked.since.astimezone(UTC) if asked.since else until - timedelta(WINDOW_DAYS_DEFAULT)
    if not since < until <= since + timedelta(WINDOW_DAYS_MAX):
        raise ValidationError(
            f"since must be before until, at most {WINDOW_DAYS_MAX} days before it",
            reason="window",
        )
    unknown = next((s for s in asked.sources if s not in names), None)
    if unknown is not None:
        raise ValidationError(
            "the namespace holds no source of this name", reason="unknown_source", source=unknown
        )
    return SampleRule(
        origins=tuple(o for o in STRATUM_ORIGINS if not asked.origins or o in asked.origins),
        precision_per_origin=asked.precision_per_origin,
        documents_per_origin=asked.documents_per_origin,
        linked=asked.linked,
        since=since,
        until=until,
        sources=tuple(dict.fromkeys(asked.sources)),
        seed=secrets.randbits(63) if asked.seed is None else asked.seed,
    )


def written_by() -> dict[str, Any]:
    """Who writes a row, from the request alone: its actor, its source class, and the user
    the token reads as."""
    auth = current_auth()
    return {
        "actor": writer_actor(),
        "source_class": source_class_for(default="observed"),
        "agent": "-",
        "user_id": (auth.read_user_id if auth is not None else "") or "-",
        "session_id": "-",
    }


class _Draw:
    """The rows of one draw: its task row first, then one row per item."""

    def __init__(self, org: str, namespace: str, rule: SampleRule) -> None:
        self.org, self.namespace, self.rule = org, namespace, rule
        self.task_id = secrets.token_hex(16)
        self.common = {
            "org": org,
            "namespace": namespace,
            "task_id": self.task_id,
            "labeller": "",
            **written_by(),
            "expires_at": naive_utc_now_seconds() + timedelta(days=TASK_DAYS),
        }
        self.rows: list[dict[str, Any]] = [
            {
                **self.common,
                "row_kind": "task",
                "item_id": "",
                "body": rule_to_json(rule),
                "state": "open",
            }
        ]
        self.drawn: set[tuple[str, str]] = set()  # (item_namespace, source_uri) of documents

    def item(
        self, kind: str, key_namespace: str, key: str, set_id: str = "", **columns: Any
    ) -> str:
        """Add an item row keyed by `key` (a decision's key or a document's address) in
        `key_namespace`; its set is `set_id`, else its own. Answers its id."""
        item_id = sampled_id(self.task_id, kind, key_namespace, key)
        self.rows.append(
            {
                **self.common,
                "row_kind": "item",
                "item_id": item_id,
                "item_kind": kind,
                "set_id": set_id or item_id,
                "state": "",
                **columns,
            }
        )
        return item_id


async def _drawn_rows(
    org: str,
    namespace: str,
    rule: SampleRule,
    mining: Sequence[str],
    mirrors: Mapping[str, str],
) -> list[dict[str, Any]]:
    out = _Draw(org, namespace, rule)
    namespaces = [namespace, *mirrors]
    await _precision(out, namespaces, mining, mirrors)
    sampled = await _labelling(out, namespaces, mining, mirrors)
    if rule.linked and sampled:
        await _linked(out, sampled, mining)
    return out.rows


async def _precision(
    out: _Draw, namespaces: list[str], mining: Sequence[str], mirrors: Mapping[str, str]
) -> None:
    """Each origin's first mined decisions in the hash order, by the item each was first
    said in, with the people fields its mined version states."""
    rule = out.rule
    found = await decision_sample.mined_candidates(
        out.org,
        namespaces,
        origins=rule.origins,
        per_origin=rule.precision_per_origin,
        seed=rule.seed,
        since=to_naive_utc(rule.since),
        until=to_naive_utc(rule.until),
        sources=mining,
    )
    stated = await decision_sample.people_stated(
        out.org, [(r["namespace"], r["memory_key"]) for r in found]
    )
    for r in found:
        people = stated.get((r["namespace"], r["memory_key"]))
        out.item(
            "precision",
            r["namespace"],
            r["memory_key"],
            origin=r["origin"],
            item_namespace=r["doc_namespace"],
            source_uri=r["source_uri"],
            revision=int(r["doc_revision"]),
            source_name=r["source_name"],
            per_item=int(r["doc_namespace"] in mirrors),
            memory_id=r["memory_id"],
            memory_key=r["memory_key"],
            body=json.dumps(people) if people is not None else _NO_PEOPLE,
        )


def _origin(row: Mapping[str, Any]) -> str:
    """A candidate document's origin, read from its origin keys alone."""
    return origin_of({k: row[k] for k in ORIGIN_KEYS if row[k]})


def _in_hash_order(rows: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(rows, key=lambda r: (int(r["h"]), r["namespace"], r["source_uri"]))


async def _labelling(
    out: _Draw, namespaces: list[str], mining: Sequence[str], mirrors: Mapping[str, str]
) -> list[tuple[str, str]]:
    """Each origin's first documents in the hash order, with the revision live now; one
    no longer live is left out, and the origin reads short. Answers the sampled documents
    of the namespace itself, as (item id, address), in the hash order."""
    rule = out.rule
    if rule.documents_per_origin <= 0:
        return []
    found = await store.document_candidates(
        out.org,
        namespaces,
        mining,
        seed=rule.seed,
        per=rule.documents_per_origin,
        dated=date_range(rule.since, rule.until),
    )
    taken: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in _in_hash_order(found):
        origin = _origin(r)
        if origin in rule.origins and len(taken[origin]) < rule.documents_per_origin:
            taken[origin].append(r)
    kept = _in_hash_order(r for rows in taken.values() for r in rows)
    heads = await live_heads(out.org, kept)
    sampled: list[tuple[str, str]] = []
    for r in kept:
        head = heads.get((r["namespace"], r["source_uri"]))
        if head is None:
            continue
        item_id = out.item(
            "labelling",
            r["namespace"],
            r["source_uri"],
            origin=_origin(r),
            item_namespace=r["namespace"],
            source_uri=r["source_uri"],
            revision=head.revision,
            source_name=r["source_name"],
            per_item=int(r["namespace"] in mirrors),
        )
        out.drawn.add((r["namespace"], r["source_uri"]))
        if r["namespace"] == out.namespace:
            sampled.append((item_id, r["source_uri"]))
    return sampled


async def live_heads(
    org: str, rows: Iterable[Mapping[str, Any]]
) -> dict[tuple[str, str], documents.RevisionHead]:
    """The live head of each row's address, one read per namespace under either authority."""
    by_namespace: dict[str, list[str]] = defaultdict(list)
    for r in rows:
        by_namespace[r["namespace"]].append(r["source_uri"])
    return {
        (ns, uri): head
        for ns, uris in by_namespace.items()
        for uri, head in (await documents.revision_heads(org, ns, uris)).items()
    }


async def _linked(out: _Draw, sampled: list[tuple[str, str]], mining: Sequence[str]) -> None:
    """Into each sampled document's set, in the hash order, up to `LINKED_MAX` live
    documents of the namespace's mining sources that one of its links names and no set
    holds yet. A link is followed under the process: every item it reaches is the
    namespace's own, which the op's role admits."""
    keys: dict[int, list[str]] = defaultdict(list)  # address key -> sampled item ids
    for item_id, uri in sampled:
        try:
            keys[addresses.key(out.org, addresses.canonical(uri))].append(item_id)
        except ValueError:
            continue  # an address no link can name
    links = await store.linked_addresses(
        out.org, out.namespace, list(keys), seed=out.rule.seed, per=LINKS_READ
    )
    named: dict[str, list[str]] = defaultdict(list)  # sampled item id -> linked addresses
    for r in links:
        for item_id in keys[int(r["end_key"])]:
            named[item_id].append(r["other_address"])
    wanted = sorted({uri for uris in named.values() for uri in uris})
    found = await store.document_candidates(
        out.org, [out.namespace], mining, seed=out.rule.seed, per=len(wanted) or 1, uris=wanted
    )
    heads = await live_heads(out.org, found)
    candidates = {
        r["source_uri"]: (r, head)
        for r in found
        if (head := heads.get((r["namespace"], r["source_uri"]))) is not None
    }
    for set_id, _uri in sampled:
        joined = 0
        for uri in named.get(set_id, ()):
            if joined == LINKED_MAX:
                break
            if (out.namespace, uri) in out.drawn or uri not in candidates:
                continue
            r, head = candidates[uri]
            out.item(
                "labelling",
                out.namespace,
                uri,
                set_id,
                origin=_origin(r),
                item_namespace=out.namespace,
                source_uri=uri,
                revision=head.revision,
                source_name=r["source_name"],
                per_item=0,
            )
            out.drawn.add((out.namespace, uri))
            joined += 1


# --- get and close --------------------------------------------------------------------------


async def close(org: str, namespace: str, row: dict[str, Any]) -> dict[str, Any]:
    """Close the task `row` reads: a newer task row with `state = 'closed'` that copies
    every column of it. A closed task is answered unchanged."""
    await require_fleet()
    if row["state"] == "closed":
        return row
    closed = {**row, "org": org, "namespace": namespace, "state": "closed"}
    await store.insert_rows([closed])
    return closed


def _drawn_at(row: Mapping[str, Any]) -> datetime:
    """When the task was drawn: its rows expire `TASK_DAYS` after it (UTC)."""
    expires: datetime = row["expires_at"]
    expires = expires.replace(tzinfo=UTC) if expires.tzinfo is None else expires
    return expires - timedelta(days=TASK_DAYS)


async def get(
    input: DecisionSampleInput,
    row: dict[str, Any],
    *,
    outcomes: Mapping[tuple[str, str], str] | None = None,
) -> DecisionSampleOutput:
    """The task `row` reads, its progress per origin, its stored latest report and, with
    `include_items`, a page of the items the caller's own read admits. `outcomes`: the
    sampled decisions' reviews when the caller read them already."""
    rule = rule_from_json(row["body"])
    task_id = str(row["task_id"])
    origins, stored = await asyncio.gather(
        _progress(input.org, input.namespace, task_id, rule, outcomes),
        store.stored_report(input.org, input.namespace, task_id),
    )
    out = DecisionSampleOutput(
        task_id=task_id,
        state=row["state"],
        # The body is the rule's JSON, every field `SampleRuleIn` names, filled in.
        rule=SampleRuleIn.model_validate_json(row["body"]),
        rule_text=rule_text(rule),
        drawn_at=_drawn_at(row),
        origins=origins,
        public_default_origins=list(RELEASED_DEFAULT_ORIGINS),
    )
    if stored is not None:
        _with_report(out, stored)
    if not input.include_items:
        return out
    page = await store.items_page(
        input.org, input.namespace, task_id, after=input.cursor, limit=input.limit + 1
    )
    more = len(page) > input.limit
    page = page[: input.limit]
    shown = await admitted(input.org, input.namespace, page)
    out.items = [item_out(input.namespace, r) for r in page if r["item_id"] in shown]
    out.hidden_items = len(page) - len(out.items)
    out.next_cursor = page[-1]["item_id"] if more else ""
    return out


def _with_report(out: DecisionSampleOutput, stored: Mapping[str, Any]) -> None:
    """Fill `out` with the stored report `stored` as it was computed."""
    body = json.loads(stored["body"])
    out.figures = {o: OriginFigures.model_validate(f) for o, f in body["figures"].items()}
    out.by_source = {s: SourceFigures.model_validate(f) for s, f in body["by_source"].items()}
    out.below_gate = list(body["below"])
    at: datetime = stored["ts"]
    out.reported_at = at.replace(tzinfo=UTC) if at.tzinfo is None else at


async def _progress(
    org: str,
    namespace: str,
    task_id: str,
    rule: SampleRule,
    outcomes: Mapping[tuple[str, str], str] | None = None,
) -> dict[str, OriginProgress]:
    """Per origin of the rule: what was drawn, what the draw found short of the rule, how
    far labelling and review got, and the items whose address holds no live document now,
    by one head read per namespace."""
    rows, marks = await asyncio.gather(
        store.progress(org, namespace, task_id), store.marks(org, namespace, task_id)
    )
    by_namespace: dict[str, set[str]] = defaultdict(set)
    for r in rows:
        by_namespace[r["item_namespace"]].update(r["uris"])
    refs = [(str(r["item_namespace"]), str(m)) for r in rows for m in r["memory_ids"]]
    head_reads = asyncio.gather(
        *(documents.revision_heads(org, ns, sorted(uris)) for ns, uris in by_namespace.items())
    )
    reviewed: Mapping[tuple[str, str], str]
    if outcomes is None:
        heads, reviewed = await asyncio.gather(
            head_reads, decision_sample.review_outcomes(org, refs)
        )
    else:
        heads, reviewed = await head_reads, outcomes
    live = {(ns, uri) for ns, found in zip(by_namespace, heads, strict=True) for uri in found}
    out = {origin: OriginProgress() for origin in rule.origins}
    for r in rows:
        p = out.setdefault(r["origin"], OriginProgress())
        p.precision_drawn += int(r["precision_drawn"])
        p.precision_reviewed += sum(
            reviewed.get((str(r["item_namespace"]), str(m)), "pending") != "pending"
            for m in r["memory_ids"]
        )
        p.documents_drawn += int(r["documents_drawn"])
        p.linked_drawn += int(r["linked_drawn"])
        p.left += sum((r["item_namespace"], uri) not in live for uri in r["uris"])
    for origin, (claimed, twice, adjudicated) in progress_counts(marks).items():
        p = out.setdefault(origin, OriginProgress())
        p.claimed, p.labelled_twice, p.adjudicated = claimed, twice, adjudicated
    for origin, p in out.items():
        if origin in rule.origins:
            p.short = max(0, rule.precision_per_origin - p.precision_drawn) + max(
                0, rule.documents_per_origin - p.documents_drawn
            )
    return out


def _listed_uri(row: Mapping[str, Any]) -> str:
    """The address a read serves an item at: a per-item copy's without the `#<source id>`
    its stored address ends with (the item address is the text before the last `#`)."""
    uri = str(row["source_uri"])
    return uri.rsplit("#", 1)[0] if row["per_item"] else uri


def item_out(namespace: str, row: Mapping[str, Any]) -> SampledItemOut:
    return SampledItemOut(
        item_id=row["item_id"],
        item_kind=row["item_kind"],
        origin=row["origin"],
        namespace=namespace,
        access="per_item" if row["per_item"] else "namespace",
        source_uri=_listed_uri(row),
        revision=int(row["revision"]),
        set_id=row["set_id"],
        memory_id=row["memory_id"],
        memory_key=row["memory_key"],
    )


async def admitted(org: str, namespace: str, items: Sequence[Mapping[str, Any]]) -> set[str]:
    """The ids of `items` the caller's own read admits: an item of the namespace by the
    op's role on it; a per-item item when the checked list read, run under the caller's
    request with its address as a prefix, lists exactly that address in the namespace.
    That is the mirror leg's check every knowledge read runs, so no second rule exists."""
    out = {str(r["item_id"]) for r in items if not r["per_item"]}
    by_uri: dict[str, list[str]] = defaultdict(list)
    for r in items:
        if r["per_item"]:
            by_uri[_listed_uri(r)].append(str(r["item_id"]))
    for part in batched(sorted(by_uri), _CHECKED_PREFIXES):
        listed = await checked_knowledge_list(
            KnowledgeListInput(
                org=org,
                namespace=namespace,
                uri_prefix=list(part),
                limit=_CHECKED_ROWS,
                fields=["namespace", "source_uri"],
            )
        )
        seen = {r.source_uri for r in listed.output.rows if r.namespace == namespace}
        out.update(i for uri in part if uri in seen for i in by_uri[uri])
    return out


# --- report ---------------------------------------------------------------------------------


async def report(input: DecisionSampleInput, row: dict[str, Any]) -> DecisionSampleOutput:
    """Score the task `row` reads, open or closed, store the result as its latest report,
    and answer as `get` does. Every figure is a count over items, so no reply names a
    per-item item's address, and nothing but the report row is written."""
    await require_fleet()
    org, namespace, task_id = input.org, input.namespace, str(row["task_id"])
    rule = rule_from_json(row["body"])
    rows = await store.task_sets(org, namespace, task_id)
    items = [r for r in rows if r["row_kind"] == "item"]
    precision = [r for r in items if r["item_kind"] == "precision"]
    heads = await live_heads(
        org, ({"namespace": ns, "source_uri": uri} for ns, uri in map(_address, items))
    )
    reviews, scored = await asyncio.gather(
        decision_sample.reviews(org, [_decision(r) for r in precision]),
        _scored(org, namespace, rows, heads),
    )
    reviewed = [_reviewed(r, reviews[_decision(r)]) for r in precision if _address(r) in heads]
    by_origin = ds.report_figures(
        ds.precision_figures(reviewed, checked=decision_sample.CHECKED_PEOPLE),
        scored.labelled,
        scored.lineage,
        rule.origins,
    )
    by_source = ds.source_figures(reviewed, scored.recalled)
    body = ds.report_to_json(by_origin, by_source, ds.below_gate(by_origin))
    await store.insert_rows(
        [
            {
                "org": org,
                "namespace": namespace,
                "task_id": task_id,
                "row_kind": "report",
                "item_id": "",
                "labeller": "",
                "body": body,
                "state": "",
                **written_by(),
                "expires_at": row["expires_at"],
            }
        ]
    )
    outcomes = {ref: r.outcome for ref, r in reviews.items()}
    return await get(input, row, outcomes=outcomes)


def _address(row: Mapping[str, Any]) -> tuple[str, str]:
    return str(row["item_namespace"]), str(row["source_uri"])


def _decision(row: Mapping[str, Any]) -> tuple[str, str]:
    return str(row["item_namespace"]), str(row["memory_id"])


def _reviewed(row: Mapping[str, Any], review: decision_sample.Review) -> ds.Reviewed:
    """A precision item with its review; its body says which people fields the mined
    version stated at the draw."""
    stated = json.loads(row["body"]) if row["body"] else {}
    return ds.Reviewed(
        origin=str(row["origin"]),
        source=str(row["source_name"]),
        outcome=review.outcome,
        stated=frozenset(k for k, v in stated.items() if v),
        corrected=review.corrected,
    )


@dataclass(slots=True)
class _LabelSet:
    """One labelling set's rows as a report scores them: its live items that did not
    drift, and every claim, label and adjudication on them."""

    items: dict[str, dict[str, Any]] = field(default_factory=dict)
    claims: list[ds.ClaimRow] = field(default_factory=list)
    # item id -> labeller -> their label, and their adjudication
    labels: dict[str, dict[str, ds.Label]] = field(default_factory=lambda: defaultdict(dict))
    adjudications: dict[str, dict[str, ds.Label]] = field(default_factory=lambda: defaultdict(dict))


def _label_sets(
    rows: Iterable[Mapping[str, Any]], heads: Mapping[tuple[str, str], documents.RevisionHead]
) -> dict[str, _LabelSet]:
    """The task's labelling sets. An item whose address holds no live document is in none
    of them; nor is one that drifted: marked so, or moved past its pinned revision with a
    label by a labeller who holds its set, which the next labelling action marks. An item
    that moved with no such label stays, unsettled, until labelling pins it again."""
    sets: dict[str, _LabelSet] = defaultdict(_LabelSet)
    for r in rows:
        if r["item_kind"] != "labelling":
            continue
        s, item_id, who = sets[str(r["set_id"])], str(r["item_id"]), str(r["labeller"])
        match r["row_kind"]:
            case "item":
                if _address(r) in heads and r["state"] != "drifted":
                    s.items[item_id] = dict(r)
            case "claim":
                s.claims.append(ds.ClaimRow(who, r["state"] == "held", r["ts"]))
            case "label":
                s.labels[item_id][who] = ds.label_from_json(str(r["body"]))
            case "adjudication":
                s.adjudications[item_id][who] = ds.label_from_json(str(r["body"]))
    for s in sets.values():
        held = set(ds.holders(s.claims))
        for item_id, r in list(s.items.items()):
            marked = set(s.labels.get(item_id, ())) | set(s.adjudications.get(item_id, ()))
            if heads[_address(r)].revision != int(r["revision"]) and marked & held:
                del s.items[item_id]
        s.labels = {i: by for i, by in s.labels.items() if i in s.items}
        s.adjudications = {i: by for i, by in s.adjudications.items() if i in s.items}
    return sets


class _Names:
    """Who a gold span names in its item at the pinned revision: a whole turn's speaker,
    from the item's turn map, or a span's characters, from its text, read only for the
    spans asked."""

    def __init__(
        self, org: str, rows: Mapping[str, Mapping[str, Any]], maps: Mapping[str, TurnMap]
    ) -> None:
        self.org, self.rows, self.maps = org, rows, maps
        self.texts: dict[str, str] = {}

    async def read(self, asked: Iterable[tuple[str, ds.Span]]) -> None:
        """Read the text of each item a span of characters among `asked` needs, once."""
        wanted = {i for i, span in asked if not span.whole_turn and i not in self.texts}
        by_namespace: dict[str, list[str]] = defaultdict(list)
        for i in wanted:
            ns, uri = _address(self.rows[i])
            by_namespace[ns].append(uri)
        found = await asyncio.gather(
            *(documents.get_many_by_uris(self.org, ns, uris) for ns, uris in by_namespace.items())
        )
        texts = {(d.namespace, d.source_uri): d.content for docs in found for d in docs}
        self.texts |= {i: texts.get(_address(self.rows[i]), "") for i in wanted}

    def turns(self, item_id: str) -> Sequence[Turn] | None:
        tm = self.maps.get(item_id)
        return tm.turns if tm is not None else None

    def __call__(self, item_id: str, span: ds.Span) -> str:
        return ds.person_named(span, self.texts.get(item_id, ""), self.turns(item_id))


def _nobody(item_id: str, span: ds.Span) -> str:
    return ""


@dataclass(frozen=True, slots=True)
class _Scored:
    """The labelling sample's half of a report."""

    # Every figure over the items with settled gold; the report takes their recall.
    labelled: dict[str, dict[str, ds.Figure]]
    # Every figure over the sets whose every item has settled gold; the report takes their
    # lineage figures.
    lineage: dict[str, dict[str, ds.Figure]]
    # Each settled gold decision's source, and whether a mined decision pairs with it.
    recalled: list[tuple[str, bool]]


async def _scored(
    org: str,
    namespace: str,
    rows: Sequence[Mapping[str, Any]],
    heads: Mapping[tuple[str, str], documents.RevisionHead],
) -> _Scored:
    """Score the mined decisions that quote the labelled documents against their settled
    gold. A quote's offsets count in its revision's whole text, so each is made relative
    to the turn holding its start before it is matched."""
    sets = _label_sets(rows, heads)
    by_item = {i: r for s in sets.values() for i, r in s.items.items()}
    keys = {i: (*_address(r), int(r["revision"])) for i, r in by_item.items()}
    maps = await turn_maps_many(org, list(keys.values()))
    names = _Names(org, by_item, {i: maps[k] for i, k in keys.items() if k in maps})
    await names.read(set().union(*(ds.settling_people(s.claims, s.labels) for s in sets.values())))
    settled: dict[str, tuple[ds.GoldDecision, ...]] = {}
    for s in sets.values():
        settled |= ds.settled_set(s.claims, s.labels, s.adjudications, person=names)
    items = {
        i: ds.label_item(
            i,
            origin=str(by_item[i]["origin"]),
            set_id=str(by_item[i]["set_id"]),
            scope=i if by_item[i]["per_item"] else str(by_item[i]["item_namespace"]),
            turns=names.turns(i),
            text_chars=0,
        )
        for i in settled
    }
    # A label's refs are its own; the item's id keeps them apart across the task.
    gold = [replace(g, ref=f"{i}/{g.ref}") for i, golds in settled.items() for g in golds]
    mined = await _mined(org, namespace, {i: by_item[i] for i in settled}, items, names)
    m = ds.match(items, gold, mined)
    await names.read(ds.figure_people(items, gold, mined, m))
    missed = set(m.missed)
    complete = {
        set_id for set_id, s in sets.items() if s.items and s.items.keys() <= settled.keys()
    }
    whole = {i: item for i, item in items.items() if item.set_id in complete}
    whole_gold = [g for g in gold if g.item in whole]
    per_set = _per_set(mined, whole)
    return _Scored(
        labelled=ds.figures(items, gold, mined, m, person=names),
        lineage=ds.figures(
            whole, whole_gold, per_set, ds.match(whole, whole_gold, per_set), person=_nobody
        ),
        recalled=[(str(by_item[g.item]["source_name"]), g.ref not in missed) for g in gold],
    )


async def _mined(
    org: str,
    namespace: str,
    rows: Mapping[str, Mapping[str, Any]],
    items: Mapping[str, ds.Item],
    names: _Names,
) -> list[ds.MinedDecision]:
    """The mined decisions of the namespace and of the items' namespaces that quote the
    items at their pinned revisions, each quote placed in its item's turns; a quote no
    turn holds is left out, and so is a decision with none left."""
    at = {_address(r): i for i, r in rows.items()}
    found = await decision_sample.mined_on_items(
        org,
        sorted({namespace, *(ns for ns, _ in at)}),
        [(*_address(r), int(r["revision"])) for r in rows.values()],
    )
    out: list[ds.MinedDecision] = []
    for d in found:
        quotes = tuple(
            (i, span)
            for ns, uri, start, end in d.quotes
            if (i := at.get((ns, uri))) is not None
            and (span := ds.revision_span(names.turns(i), start, end)) is not None
        )
        if quotes:
            origin = items[quotes[0][0]].origin
            out.append(
                ds.MinedDecision(
                    f"{d.namespace}/{d.memory_key}",
                    origin,
                    quotes,
                    maker=d.maker,
                    owner=d.owner,
                    due=d.due,
                )
            )
    return out


def _per_set(
    mined: Sequence[ds.MinedDecision], items: Mapping[str, ds.Item]
) -> list[ds.MinedDecision]:
    """Each mined decision's quotes on the items of one set as a decision of its own: gold
    pairs items within a set only, so only a pair of one set's items can be judged."""
    out: list[ds.MinedDecision] = []
    for d in mined:
        by_set: dict[str, list[tuple[str, ds.Span]]] = defaultdict(list)
        for i, span in d.quotes:
            if i in items:
                by_set[items[i].set_id].append((i, span))
        out += [replace(d, id=f"{d.id}#{s}", quotes=tuple(q)) for s, q in by_set.items()]
    return out
