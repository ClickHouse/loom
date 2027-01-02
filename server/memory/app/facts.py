"""Facts plane handlers — query the (subject, relation, object) triple graph."""

from __future__ import annotations

import asyncio
import hashlib
import logging
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping, Sequence
from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Final, NamedTuple

from pydantic import BaseModel

from server.core import governance_journal
from server.core.ch import get_client, query_step_tag
from server.core.ch_params import chunks, fitting, none_of, one_of
from server.core.datetimes import iso_utc_ms, utc_now
from server.core.past_time import kind_coverage, todays_coverage
from server.core.ttl_cache import TtlCache
from server.identity.domain import relation_map
from server.identity.domain.relation_map import Anchor, Forms, RelationMap, stored_form
from server.memory.api.models_facts import (
    FactRow,
    FactsExpireByAdapterInput,
    FactsExpireByAdapterOutput,
    FactsListInput,
    FactsListOutput,
    FactsPathInput,
    FactsPathOutput,
    FactsRelatedInput,
    FactsRelatedOutput,
    FactsTraverseInput,
    FactsTraverseOutput,
    SourceRef,
    _PathEdge,
    _RelatedEntity,
    _TraversalNode,
)
from server.memory.api.models_identity import IdentityEntry
from server.memory.app import identity as identity_app
from server.memory.app.facts_served import anchor_of, asked_forms, serve_edges, serve_rows
from server.memory.app.identity import EntityIdentity
from server.memory.app.provenance import writer_actor
from server.memory.app.type_filter import (
    LabelBudget,
    OntologyUnread,
    TypeFilter,
    entity_set,
    filter_snapshot,
    resolve,
    too_broad,
)
from server.memory.domain.entity_identity import not_current_across_names
from server.memory.domain.expire_reasons import ANONYMIZED_REASON
from server.memory.domain.graph_quality import entity_spellings, fits_entity
from server.memory.store import entity_type_rows, fact_relations
from server.memory.store.fact_graph import (
    _HUB_DEGREE_SQL,
    _edge_set_sql,
    _path_frontier_sql,
    _traverse_hop_sql,
)
from server.memory.store.graph_support import SOURCE_KEYS
from server.observability import degradations, metrics
from server.settings import settings

if TYPE_CHECKING:
    from server.identity.domain.ontology_layers import OntologySnapshot
    from server.memory.app.facts_closure import Closure
    from server.memory.app.graph_write_marks import LastWrite

log = logging.getLogger(__name__)

# The step an oriented `facts.list` read (`_oriented_list_sql`) adds after the request's tag
# in `system.query_log.log_comment`, on its page and source statements.
ORIENTED_TAG: Final = "facts.oriented"


def query_relation(raw: str) -> str:
    """Caller-supplied relation, normalized EXACTLY like the write path
    (memory_projections.write_entity_triples: canonicalize_verb -> canonical_relation).
    Falls back to plain lowercase when canonicalization empties the verb
    (pure copula) so an odd query still filters on something."""
    from server.memory.domain.graph_quality import canonical_relation
    from server.memory.domain.search_text import canonicalize_verb

    return canonical_relation(canonicalize_verb(raw)).verb or raw.strip().lower()


async def _snapshot_for_read(org: str, namespace: str, op: str) -> OntologySnapshot | None:
    """The namespace's ontology snapshot (a cache hit, mostly), for the registered names a
    read serves; None when it cannot be read, and the read serves the verbs as stored."""
    try:
        return await filter_snapshot(org, namespace)
    except OntologyUnread as e:
        degradations.partial(op, "ontology_unread", e.__cause__)
        log.warning("%s: ontology unread (%s); serving the verbs as stored", op, e.__cause__)
        return None


async def _relation_map_for_read(org: str, namespace: str, op: str) -> RelationMap:
    """The relation map of the namespace's snapshot (`_snapshot_for_read`); the map that
    holds no verb when the snapshot cannot be read."""
    snapshot = await _snapshot_for_read(org, namespace, op)
    return snapshot.relation_map if snapshot is not None else relation_map.IDENTITY


def walked_relations(rmap: RelationMap, relations: Iterable[str]) -> tuple[list[Forms], list[str]]:
    """(the forms of each relation a typed walk names that the map holds, every stored form
    the walk reads): a registered verb's name, aliases and inverse, and any other relation
    as a write stores it (`query_relation`)."""
    asked: list[Forms] = []
    stored: dict[str, None] = {}
    for relation in relations:
        forms = asked_forms(rmap, relation)
        if forms is None:
            stored[query_relation(relation)] = None
            continue
        asked.append(forms)
        stored.update(dict.fromkeys(sorted(forms.fwd | forms.bwd)))
    return asked, list(stored)


def _past_params(as_of: datetime) -> dict[str, Any]:
    """What a list, a neighbour read, a walk or a path binds for `as_of`: the time its
    intervals are tested at, and the prefix an expiry stamps on the version it
    anonymizes, by which the support test counts no link of a version of the key at or
    below that one (`store.graph_support`). A read the test is not placed in, such as a
    path with `labeled` or `relations`, names the time alone."""
    return {"as_of": as_of, "anonymized": ANONYMIZED_REASON}


def _dated[T: BaseModel](out: T, input: Any) -> T:
    """`out` with the coverage block of a graph read that sent `as_of`: the graph is
    today's, filtered by that date, since the graph keeps no history. `out` itself for a
    read with no `as_of`. The block goes on a copy: a remembered walk is left as it was."""
    if input.as_of is None:
        return out
    block = todays_coverage(
        input.as_of,
        namespace=input.namespace,
        kind=kind_coverage("graph"),
        todays=["graph", "access"],
        now=utc_now(),
    )
    return out.model_copy(update={"coverage": block})


async def handle_facts_list(input: FactsListInput) -> FactsListOutput:
    """The relations of a namespace. A relation is listed only while a live row's
    current value states it (`store.graph_support`), once the relink pass has gone past
    the namespace; inside the replication window after the namespace's last graph write
    the read is sequential, as a walk. A request that reads none of the namespace's graph
    (`graph_support.withheld`) is served no relation."""
    if await _withheld(input.org, input.namespace):
        return _dated(FactsListOutput(rows=[]), input)
    out = await _reads_own_graph_writes(
        "facts.list", input.org, input.namespace, lambda: _facts_list(input)
    )
    return _dated(out, input)


async def _reads_own_graph_writes[T](
    op: str, org: str, namespace: str, read: Callable[[], Awaitable[T]]
) -> T:
    """`read()` after the namespace's graph projections in flight, with sequential
    consistency inside the replication window after its last graph write, as a walk
    reads. A read never fails on the marks: unread, it reads at once."""
    from server.core.ch import sequential_reads, sequential_reads_active
    from server.memory.store import read_your_writes_enabled

    settling = False
    try:
        settling = _settling(await _after_own_projections(org, namespace))
    except Exception as e:  # noqa: BLE001 — a graph read never fails on the graph marks
        degradations.partial(op, "graph_marks_unread", e)
        log.warning("%s: graph marks unread (%s); reading now", op, e)
    if settling and read_your_writes_enabled() and not sequential_reads_active():
        with sequential_reads():
            return await read()
    return await read()


def _asked(input: FactsListInput) -> dict[str, str]:
    """The names a `facts.list` filters by, by parameter. `entity` ORs across subject and
    object; when set it overrides them, so the caller cannot write a contradictory
    filter set."""
    if input.entity is not None:
        return {"ent": input.entity}
    return {
        n: raw for n, raw in (("subj", input.subject), ("obj", input.object)) if raw is not None
    }


def _list_filters(
    input: FactsListInput, identity: EntityIdentity, *, oriented: bool = False
) -> tuple[list[str], dict[str, Any], str] | None:
    """(the predicates over a relation's raw rows, their parameters, the test of its
    summed rows) of a `facts.list`, or None when a name it filters by matches no stored
    name: one with no canonical form is no node, and a hidden one is no entity.
    `oriented`: a read over a registered relation's halves, which bind the names and the
    relation each in its own way (`fact_relations.oriented_list_sql`): their predicates are
    left out, their names' parameters bound."""
    where = ["org = {org:String}", "namespace = {ns:String}"]
    params: dict[str, Any] = {"org": input.org, "ns": input.namespace, "lim": input.limit + 1}
    # A name matches its cluster in the namespace's identity, in every spelling a stored
    # node can have for it (`entity_spellings`): "repos" finds "repo", "Tomas" a row an
    # older version stored as "toma", "sarah" a row stored under "sarah chen" joined to it.
    column = {"subj": "subject", "obj": "object"}
    for name, raw in _asked(input).items():
        if not (names := identity.matching(raw)):
            return None
        params[name] = list(names)
        if oriented:
            continue
        where.append(
            "(subject IN {ent:Array(String)} OR object IN {ent:Array(String)})"
            if name == "ent"
            else f"{column[name]} IN {{{name}:Array(String)}}"
        )
    if input.relation is not None and not oriented:
        # Stored relations went through canonicalize_verb and canonical_relation at
        # write time ("works_at" -> "work_at"), so the read normalizes the same way.
        where.append("relation = {rel:String}")
        params["rel"] = query_relation(input.relation)
    where.append(fact_relations.interval_sql(past=input.as_of is not None))
    if input.as_of is not None:
        params |= _past_params(input.as_of)
    if input.provenance:
        # An empty provenance reads as inferred.
        tiers: set[str] = set(input.provenance)
        if "inferred" in tiers:
            tiers.add("")
        where.append("provenance IN {prov:Array(String)}")
        params["prov"] = sorted(tiers)
    having = ""
    if input.min_co_occur > 1:
        having = "HAVING co_occur >= {min_co:UInt32}"
        params["min_co"] = int(input.min_co_occur)
    return where, params, having


async def labels_of(
    budget: LabelBudget, names: Iterable[str], identity: EntityIdentity
) -> dict[str, str]:
    """The label of each of `names`, stored names, that `budget` read, each by the votes of
    its cluster's names in `identity`."""
    clusters = {n: identity.names_for(n) for n in names}
    got = await budget.labels(clusters)
    return {n: got[n] for n in clusters if n in got}


def _types_asked(input: FactsListInput) -> bool:
    return input.subject_type is not None or input.object_type is not None


def _admitted(f: TypeFilter | None, labels: Mapping[str, str], name: str) -> bool:
    """Whether the end `name` passes `f`; every end passes no filter."""
    return f is None or f.admits(labels.get(name))


@dataclass
class _TypedList:
    """The entity-type filters of a `facts.list`, by the end of the served row each tests,
    the relation map its rows are served by, and the request's labels."""

    subject: TypeFilter | None
    object: TypeFilter | None
    rmap: RelationMap
    budget: LabelBudget
    ch: Any

    @property
    def filters(self) -> bool:
        """Whether a filter is left for the rows read to pass."""
        return self.subject is not None or self.object is not None

    async def narrow(
        self,
        input: FactsListInput,
        identity: EntityIdentity,
        oriented: bool,
        where: list[str],
        params: dict[str, Any],
    ) -> list[tuple[str, str]] | None:
        """Narrow the read before it runs. A side anchor serves itself on its own side in
        every row, so a filter of that side is decided before the read, by the labels of
        the stored names the anchor matches: the read binds those in the set and the filter
        is dropped (None: none is, and no fact is read). An unanchored read binds each
        filter's entities on the end it is served on, as tests of `where`, or of each half
        of an oriented read (returned); None when no entity has the type. Refuses a type
        whose entities it cannot bind (`entity_type_too_broad`)."""
        anchor = anchor_of(input)
        metrics.record_type_filter(kind="set" if anchor == "none" else "anchored")
        if anchor == "none":
            return await self._bind_sets(input, oriented, where, params)
        if anchor != "side":
            return []
        raw, own, bound = (
            (input.subject, self.subject, "subj")
            if input.subject is not None
            else (input.object, self.object, "obj")
        )
        if own is None or raw is None:
            return []
        # Each stored name on its own cluster, as `served_types` types a row's end: "repo"
        # and "repos" stored as two entities can be of two types.
        asked = params[bound]
        labels = await labels_of(self.budget, asked, identity)
        kept = [n for n in asked if own.admits(labels.get(n))]
        if not kept:
            return None
        params[bound] = kept
        if bound == "subj":
            self.subject = None
        else:
            self.object = None
        return []

    async def _bind_sets(
        self, input: FactsListInput, oriented: bool, where: list[str], params: dict[str, Any]
    ) -> list[tuple[str, str]] | None:
        """`narrow`'s unanchored case. A fact stored under an inverse is served swapped,
        so on the statement that reads stored rows the set tests the stored other end of
        those facts; an oriented read swaps them in its backward half."""
        inv = sorted(self.rmap.inverse_stored())
        halves: list[tuple[str, str]] = []
        for f, end, other, name in (
            (self.subject, "subject", "object", "tsubj"),
            (self.object, "object", "subject", "tobj"),
        ):
            if f is None:
                continue
            found = await entity_set(self.ch, input.org, input.namespace, f)
            if found is None:
                raise too_broad(f, input.namespace)
            if not found:
                return None
            served, bound = one_of(end, sorted(found), name)
            swapped, _ = one_of(other, sorted(found), name)
            params |= bound
            if oriented:
                halves.append((served, swapped))
            elif inv:
                stated, kept = none_of("relation", inv, "inv")
                inverse, _ = one_of("relation", inv, "inv")
                params |= kept
                where.append(f"(({served} AND {stated}) OR ({swapped} AND {inverse}))")
            else:
                where.append(served)
        return halves

    def keep(
        self, identity: EntityIdentity, *, asked: Forms | None, anchor: Anchor, oriented: bool
    ) -> Keep:
        """`_visible`'s check of the rows read: each kept row's ends, as served, pass the
        filters by their labels. An oriented page's rows are read as served; another row is
        served with its ends swapped when `serve_rows` swaps them. Only the ends a filter
        tests are labelled through the budget; `served_types` reads the others' types."""

        async def kept(rows: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], bool]:
            ends: list[tuple[str, str]] = []
            tested: dict[str, None] = {}  # in row order, so a short budget labels the first
            for r in rows:
                subject, obj = str(r["subject"]), str(r["object"])
                if not oriented and relation_map.swapped(
                    str(r["relation"]), self.rmap, asked=asked, anchor=anchor
                ):
                    subject, obj = obj, subject
                ends.append((subject, obj))
                if self.subject is not None:
                    tested[subject] = None
                if self.object is not None:
                    tested[obj] = None
            labels = await labels_of(self.budget, tested, identity)
            out = [
                r
                for r, (subject, obj) in zip(rows, ends, strict=True)
                if _admitted(self.subject, labels, subject) and _admitted(self.object, labels, obj)
            ]
            return out, self.budget.exhausted

        return kept


async def _typed_list(input: FactsListInput, ch: Any) -> _TypedList:
    """The type filters of a `facts.list`, resolved in the namespace's snapshot, which must
    be read (503 `ontology_unread`); refuses a spelling that names no accepted type."""
    snap = await filter_snapshot(input.org, input.namespace)

    def pick(spelling: str | None) -> TypeFilter | None:
        return resolve(snap.types, input.namespace, spelling) if spelling is not None else None

    return _TypedList(
        subject=pick(input.subject_type),
        object=pick(input.object_type),
        rmap=snap.relation_map,
        budget=LabelBudget(
            ch,
            org=input.org,
            namespace=input.namespace,
            accepted=snap.types.accepted,
            op="facts.list",
        ),
        ch=ch,
    )


async def _facts_list(input: FactsListInput) -> FactsListOutput:
    """A page of relations, each served under its registered name: a `relation` with
    aliases or an inverse reads its halves in one statement (`_oriented_list_sql`), any
    other read `list_sql`'s statement, whose rows are named and merged after the read
    (`facts_served.serve_rows`)."""
    asked_names = list(_asked(input).values())
    ch = get_client()
    # A type filter resolves, or is refused, before the facts are read.
    typed = await _typed_list(input, ch) if _types_asked(input) else None
    identity = await identity_app.resolve(
        input.org, input.namespace, asked_names, op="facts.list", ch=ch
    )
    identity_app.note_capped("facts.list", identity, asked_names)
    block = identity.block() or None
    rmap = (
        typed.rmap
        if typed is not None
        else await _relation_map_for_read(input.org, input.namespace, "facts.list")
    )
    asked = asked_forms(rmap, input.relation)
    anchor = anchor_of(input)
    oriented = asked.read_by(anchor) if asked is not None and not asked.trivial(anchor) else None
    filters = _list_filters(input, identity, oriented=oriented is not None)
    if filters is None:
        return FactsListOutput(rows=[], identity=block)
    where, params, having = filters
    typed_ends = (
        await typed.narrow(input, identity, oriented is not None, where, params)
        if typed is not None
        else []
    )
    if typed_ends is None:  # no entity of the type, or the anchor is outside it
        return FactsListOutput(
            rows=[], truncated=typed is not None and typed.budget.exhausted, identity=block
        )
    supported = await _needs_support(input.org, input.namespace)
    cut_short = False
    if oriented is not None:
        metrics.record_oriented_read()
        first, second, sql = _oriented_list_sql(
            input, oriented, where, params, supported, typed_ends
        )
    elif supported:
        named = (input.entity, input.subject, input.object, input.relation)
        first, second = fact_relations.list_statements(
            where,
            having=having,
            sort_by=input.sort_by,
            past=input.as_of is not None,
            named=any(name is not None for name in named),
        )
    else:
        sql = fact_relations.list_sql(where, having=having, sort_by=input.sort_by)

    async def relations(lim: int) -> list[dict[str, Any]]:
        nonlocal cut_short
        at = {**params, "lim": lim}
        with query_step_tag(ORIENTED_TAG) if oriented is not None else nullcontext():
            if not supported:
                return await ch.query_all(sql, params=at)
            rows = await _supported_rows(ch, "facts.list", first, second, at)
        # A read of the whole namespace that is still short found fewer supported
        # relations than a page among the candidates it may test: what it found is
        # served as a truncated answer.
        cut_short = any(r.get("short") for r in rows)
        return [r for r in rows if r.get("ok", True)]

    rows, refill_cut = await _visible(
        relations,
        input.limit + 1,
        identity,
        sides=("subject", "object"),
        op="facts.list",
        ch=ch,
        keep=(
            typed.keep(identity, asked=asked, anchor=anchor, oriented=oriented is not None)
            if typed is not None and typed.filters
            else None
        ),
    )
    # Labels that ran out before the read left anchor names out of it.
    has_more = (
        len(rows) > input.limit or refill_cut or (typed is not None and typed.budget.exhausted)
    )
    page = rows[: input.limit]

    types = await served_types(
        ch,
        input,
        {str(r[side]) for r in page for side in ("subject", "object")},
        identity,
        budget=typed.budget if typed is not None else None,
        op="facts.list",
    )
    sources, status_of = await _page_sources(ch, input, page, supported=supported, asked=oriented)

    def _row(r: dict[str, Any]) -> FactRow:
        key = _triple_of(r)
        keys = sources.get(key, [])
        refs = (
            [SourceRef(memory_key=k, status=status_of.get(k, "")) for k in keys]
            if input.include_source_status
            else []
        )
        # A relation the support test served has a row behind it. Only one served on its
        # interval alone can be open with no live row.
        unbacked = not supported or bool(r.get("facet_only"))
        row = FactRow(
            provenance=str(r.get("provenance_tier") or ""),
            subject=key[0],
            relation=key[1],
            object=key[2],
            co_occur=int(r["co_occur"]),
            last_seen=r["last_seen"],
            subject_type=types.get(key[0], ""),
            object_type=types.get(key[2], ""),
            source_keys=keys if input.include_sources else [],
            sources=refs,
            stale=unbacked and triple_is_stale([ref.status for ref in refs]),
        )
        return _marked(row, r, oriented)

    served = [_row(r) for r in page]
    if oriented is None:
        await _one_current_across_names(input, served, identity)
        served = serve_rows(served, rmap, asked=asked, anchor=anchor)
    else:
        # Cardinality holds per stored subject, so a row read the other way is not probed.
        # A stated row's forms are those the spelling asked reads as stated: the verb's name
        # and aliases, which share its declared cardinality, or its inverse's one form. The
        # first of them reads it.
        await _one_current_across_names(input, served, identity, probe=lambda r: r._stored[0])
    return FactsListOutput(rows=served, truncated=has_more or cut_short, identity=block)


def _marked(row: FactRow, read: dict[str, Any], oriented: Forms | None) -> FactRow:
    """`row` with the stored forms behind it, and on a row an oriented page read (served
    as read: its ends and relation are the ones asked) the marks of its halves."""
    if oriented is None:
        row._stored = (row.relation,)
        return row
    row._stored = tuple(str(f) for f in read["stored_relations"])
    row.via_inverse = bool(read["via_inverse"])
    row.read_from = oriented.read_from if row.via_inverse else None
    shown = stored_form(oriented.shown)
    row.relation_stored = next((f for f in row._stored if f != shown), None)
    return row


async def _page_sources(
    ch: Any,
    input: FactsListInput,
    page: list[dict[str, Any]],
    *,
    supported: bool,
    asked: Forms | None,
) -> tuple[dict[tuple[str, str, str], list[str]], dict[str, str]]:
    """(the keys of the memories behind each relation of `page`, the status of each key)
    as `include_sources` and `include_source_status` ask. A relation read under the
    support test carries the keys of the rows behind it; one no row link is read for is
    listed by the keys that name it, those of an oriented page's (`asked`) stored triples
    in both orientations."""
    sources: dict[tuple[str, str, str], list[str]] = {}
    if not (input.include_sources or input.include_source_status) or not page:
        return sources, {}
    keyed = [r for r in page if not supported or r.get("facet_only")]
    if keyed:
        sources = await (
            _oriented_source_keys(ch, input, keyed, asked)
            if asked is not None
            else _source_keys_for(ch, input, keyed)
        )
    for r in page:
        if supported and not r.get("facet_only"):
            sources[_triple_of(r)] = [str(k) for k in r.get("source_keys") or []]
    status_of: dict[str, str] = {}
    if input.include_source_status and sources:
        status_of = await _source_statuses_for(ch, input, sources)
    return sources, status_of


def _oriented_list_sql(
    input: FactsListInput,
    asked: Forms,
    where: list[str],
    params: dict[str, Any],
    supported: bool,
    typed: Sequence[tuple[str, str]] = (),
) -> tuple[str, str, str]:
    """(the first read, the read made when the first is short, the read with no support
    test) of a `facts.list` over `asked`'s halves (as `Forms.read_by` narrows them), whose
    parameters it binds in `params`; the reads the page does not make are "". `typed`
    holds an unanchored type set's test of each half, its parameters already bound."""
    backward = bool(asked.bwd)
    params |= {"fwd": sorted(asked.fwd), "shown": asked.shown}
    if backward:
        params["bwd"] = sorted(asked.bwd)
    shape: dict[str, Any] = {
        "ends": list(_asked(input)),
        "backward": backward,
        "symmetric": asked.symmetric,
        "min_co": input.min_co_occur > 1,
        "sort_by": input.sort_by,
        "typed": typed,
    }
    if supported:
        first, second = fact_relations.oriented_statements(
            where, past=input.as_of is not None, **shape
        )
        return first, second, ""
    return "", "", fact_relations.oriented_list_sql(where, **shape)


# not a setting: the times a page that hidden rows shortened is read again, each time
# with twice the limit
REFILLS: Final = 2


# What a filtered read keeps of the rows it read: (the rows, whether its label budget ran
# out, so rows it could not label were left out).
Keep = Callable[[list[dict[str, Any]]], Awaitable[tuple[list[dict[str, Any]], bool]]]


async def _visible(
    read: Callable[[int], Awaitable[list[dict[str, Any]]]],
    lim: int,
    identity: EntityIdentity,
    *,
    sides: tuple[str, ...],
    op: str,
    ch: Any,
    keep: Keep | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    """(the first `lim` rows of `read(n)`, a statement cut at `n` rows, that name no name
    a person hides in `sides` and that `keep`, a type filter, keeps; whether the store may
    hold more of them). Whether a far side is hidden, or of the type, is known only once
    its rows are read, so they take places under the statement's limit: when they did and
    the statement was full, it is read again with twice the limit, until `lim` rows are
    visible or the store has no more, at most `REFILLS` times. Once `keep`'s labels run
    out the rows it kept are the answer, and the store may hold more."""
    n = lim
    hidden: set[str] = set()
    checked: set[str] = set()
    visible: list[dict[str, Any]] = []
    for _ in range(REFILLS + 1):
        rows = await read(n)
        names = {str(r[side]) for r in rows for side in sides} - checked
        hidden |= await identity_app.hidden_among(identity, names, op=op, ch=ch)
        checked |= names
        visible = [r for r in rows if not any(str(r[side]) in hidden for side in sides)]
        if keep is not None:
            visible, spent = await keep(visible)
            if spent:
                return visible[:lim], True
        if len(visible) >= lim or len(rows) < n:
            return visible[:lim], False
        n *= 2
    return visible, True


async def _one_current_across_names(
    input: FactsListInput,
    rows: list[FactRow],
    identity: EntityIdentity,
    *,
    probe: Callable[[FactRow], str] = lambda r: r.relation,
) -> None:
    """Mark older values of a single-valued relation that the identity joins under one
    entity as not current: for each (cluster, relation), the value seen last stays
    current, and a different value stated under another stored name of the cluster is
    `current: false`, with the reason. Rows are served under their stored names and
    nothing is written. `probe` names the stored form a row's declared cardinality is
    read by; a row read the other way (`via_inverse`) has the other end as its stored
    subject and is left as it is."""
    from server.identity.app.namespace_ontology import load_relation_cardinality
    from server.memory.domain.graph_quality import is_single_valued_relation

    stated = [r for r in rows if not r.via_inverse]
    replaced = not_current_across_names(
        ((r.subject, r.relation, r.object, r.last_seen) for r in stated), identity.by_name
    )
    if not replaced:
        return
    declared = await load_relation_cardinality(input.org, input.namespace)
    for row in stated:
        current = replaced.get((row.subject, row.relation, row.object))
        if current is None or not is_single_valued_relation(probe(row), declared):
            continue
        display = identity.display(row.subject)
        other = display if display != row.subject else current[0]
        row.current = False
        row.not_current_reason = f"identity: {row.subject} is the same entity as {other}"


def _triple_of(r: Mapping[str, Any]) -> tuple[str, str, str]:
    return (str(r["subject"]), str(r["relation"]), str(r["object"]))


async def _source_keys_for(
    ch: Any, input: FactsListInput, page: list[dict[str, Any]]
) -> dict[tuple[str, str, str], list[str]]:
    """The keys that name each relation of `page`, at most `graph_support.SOURCE_KEYS` a
    relation, in one read (`fact_relations.key_sources_sql`)."""
    triples = [_triple_of(r) for r in page]
    sql, lists = fact_relations.key_sources_sql(
        sorted({s for s, _, _ in triples}),
        sorted({r for _, r, _ in triples}),
        sorted({o for _, _, o in triples}),
    )
    src_rows = await ch.query_all(sql, params={"org": input.org, "ns": input.namespace, **lists})
    return {_triple_of(r): list(r.get("source_keys") or []) for r in src_rows}


async def _oriented_source_keys(
    ch: Any, input: FactsListInput, page: list[dict[str, Any]], asked: Forms
) -> dict[tuple[str, str, str], list[str]]:
    """`_source_keys_for` of an oriented page: the keys of its stored triples, each served
    row's pair under its stored forms in the orientations `asked` reads, by the row they
    are served in: a stored triple both orientations match is the forward half's, as the
    page reads it (`fact_relations._oriented_halves`)."""
    pairs = {(str(r["subject"]), str(r["object"])) for r in page}
    ends = sorted({end for pair in pairs for end in pair})
    stored = sorted({str(f) for r in page for f in r["stored_relations"]})
    sql, lists = fact_relations.key_sources_sql(ends, stored, ends)
    with query_step_tag(ORIENTED_TAG):
        src_rows = await ch.query_all(
            sql, params={"org": input.org, "ns": input.namespace, **lists}
        )
    out: dict[tuple[str, str, str], list[str]] = {}
    for src in src_rows:
        subject, relation, obj = _triple_of(src)
        for pair, half in (((subject, obj), asked.fwd), ((obj, subject), asked.bwd)):
            if relation in half and pair in pairs:
                out.setdefault((pair[0], asked.shown, pair[1]), []).extend(
                    str(k) for k in src.get("source_keys") or []
                )
                break
    return {key: list(dict.fromkeys(keys))[:SOURCE_KEYS] for key, keys in out.items()}


async def _source_statuses_for(
    ch: Any, input: FactsListInput, sources: dict[tuple[str, str, str], list[str]]
) -> dict[str, str]:
    """The rows behind the relations, by status. A relation listed before the support
    test applies to its namespace can be open while every row behind it is deleted or
    superseded: its sources then say so, and the relation is `stale`."""
    all_keys = sorted({k for ks in sources.values() for k in ks})
    if not all_keys:
        return {}
    st_rows = await ch.query_all(
        fact_relations.SOURCE_STATUSES_SQL,
        params={"org": input.org, "ns": input.namespace, "keys": all_keys},
    )
    return {str(r["memory_key"]): source_status(list(r.get("statuses") or [])) for r in st_rows}


_LIVE_STATUSES = frozenset({"active", "conflicted"})


def source_status(statuses: list[str]) -> str:
    """One status for a key that has several rows (one per session): live
    wins over retired, so a key with any active row reads `active`."""
    ss = [str(x) for x in statuses if x]
    if not ss:
        return ""
    for live in ("active", "conflicted"):
        if live in ss:
            return live
    for retired in ("superseded", "duplicate", "deleted"):
        if retired in ss:
            return retired
    return ss[0]


def triple_is_stale(statuses: list[str]) -> bool:
    """An open triple whose every known source row is retired: the planes
    disagree. No sources, or an unknown status, is not evidence either way."""
    known = [s for s in statuses if s]
    return bool(known) and not any(s in _LIVE_STATUSES for s in known)


async def handle_facts_related(input: FactsRelatedInput) -> FactsRelatedOutput:
    """Return the entities that co-occur with `input.entity` via any
    relation, ranked by total co_occur (DESC). Read as `facts.list` is: a relation
    counts only while a live row's current value states it, and the read is sequential
    inside the replication window after the namespace's last graph write. A request that
    reads none of the namespace's graph (`graph_support.withheld`) is served no neighbour."""
    if await _withheld(input.org, input.namespace):
        return _dated(FactsRelatedOutput(entity=_related_name(input.entity), related=[]), input)
    out = await _reads_own_graph_writes(
        "facts.related", input.org, input.namespace, lambda: _facts_related(input)
    )
    return _dated(out, input)


async def _facts_related(input: FactsRelatedInput) -> FactsRelatedOutput:
    """The neighbours `handle_facts_related` returns, with no coverage block.

    The statement reads `entity_triples` in both directions, subject=entity and
    object=entity, and answers one row a neighbour, ranked and cut at `top_k`: its
    `co_occur` summed over both directions and the direction it appeared in (`role`),
    so callers can distinguish "alice WORKS_AT acme" (acme is object) from "acme
    EMPLOYS alice" (acme is subject); `both` when both are stated.
    """

    name = _related_name(input.entity)
    if not name:
        return FactsRelatedOutput(entity="", related=[])  # no canonical form, no node
    ch = get_client()
    # A type filter resolves, or is refused, before the neighbours are read.
    typed = await _typed_neighbours(input, ch) if input.neighbor_type is not None else None
    identity = await identity_app.resolve(
        input.org, input.namespace, [input.entity], op="facts.related", ch=ch
    )
    identity_app.note_capped("facts.related", identity, [input.entity])
    block = identity.block() or None
    names = identity.matching(input.entity)
    if not names:
        return FactsRelatedOutput(entity=name, related=[], identity=block)
    params: dict[str, Any] = {
        "org": input.org,
        "ns": input.namespace,
        "ent": list(names),
        "lim": input.top_k,
    }
    if input.as_of is not None:
        params |= _past_params(input.as_of)
    past = input.as_of is not None
    # A relation stored under an inverse reads the other way round: its neighbour takes
    # the other side of the entity.
    inverse = ""
    rmap = (
        typed.rmap
        if typed is not None
        else await _relation_map_for_read(input.org, input.namespace, "facts.related")
    )
    if inv := rmap.inverse_stored():
        inverse, bound = one_of("relation", sorted(inv), "inv")
        params.update(bound)
    supported = await _needs_support(input.org, input.namespace)
    first, second = (
        fact_relations.related_statements(past=past, inverse=inverse) if supported else ("", "")
    )

    async def neighbours(lim: int) -> list[dict[str, Any]]:
        at = {**params, "lim": lim}
        if supported:
            return await _supported_rows(ch, "facts.related", first, second, at)
        return await ch.query_all(fact_relations.related_sql(past=past, inverse=inverse), params=at)

    # A list whose refills ran out is served short and says so: more than three in four of
    # the strongest four times `top_k` neighbours are hidden or of another type.
    rows, cut = await _visible(
        neighbours,
        input.top_k,
        identity,
        sides=("neighbor",),
        op="facts.related",
        ch=ch,
        keep=typed.keep(identity) if typed is not None else None,
    )
    # The type of the entity returned, from its cluster's votes: another spelling can be
    # another entity ("mar"). Under `neighbor_type` each neighbour served shows its type too.
    named = [name] if typed is None else [name, *(str(r["neighbor"]) for r in rows)]
    types = await served_types(
        ch,
        input,
        named,
        identity,
        budget=typed.budget if typed is not None else None,
        op="facts.related",
    )
    related = [
        _RelatedEntity(
            entity=str(r["neighbor"]),
            co_occur=int(r["co_occur"]),
            role=r["role"],
            entity_type=types.get(str(r["neighbor"]), "") if typed is not None else "",
        )
        for r in rows
    ]
    return FactsRelatedOutput(
        entity=name,
        entity_type=types.get(name, ""),
        related=related,
        truncated=cut,
        identity=block,
    )


@dataclass(frozen=True, slots=True)
class _TypedNeighbours:
    """`facts.related`'s `neighbor_type`, the relation map its sides are read by, and the
    request's labels."""

    neighbor: TypeFilter
    rmap: RelationMap
    budget: LabelBudget

    def keep(self, identity: EntityIdentity) -> Keep:
        """`_visible`'s check: each kept neighbour's label lies in the filter's set."""

        async def kept(rows: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], bool]:
            labels = await labels_of(self.budget, (str(r["neighbor"]) for r in rows), identity)
            out = [r for r in rows if self.neighbor.admits(labels.get(str(r["neighbor"])))]
            return out, self.budget.exhausted

        return kept


async def _typed_neighbours(input: FactsRelatedInput, ch: Any) -> _TypedNeighbours:
    """`neighbor_type` resolved in the namespace's snapshot, which must be read (503
    `ontology_unread`); refuses a spelling that names no accepted type."""
    assert input.neighbor_type is not None
    snap = await filter_snapshot(input.org, input.namespace)
    metrics.record_type_filter(kind="anchored")
    return _TypedNeighbours(
        resolve(snap.types, input.namespace, input.neighbor_type),
        snap.relation_map,
        LabelBudget(
            ch,
            org=input.org,
            namespace=input.namespace,
            accepted=snap.types.accepted,
            op="facts.related",
        ),
    )


async def read_cluster_types(
    ch: Any, org: str, namespace: str, entities: Collection[str], identity: EntityIdentity
) -> dict[str, str]:
    """The type of each of `entities` that has one (`entity_type_rows.entity_types`), of
    the types the namespace's ontology snapshot accepts, from the votes of every name of
    its cluster that `identity` gathered; no read when the namespace accepts no entity
    type. Raises when a read fails."""
    from server.identity.app.namespace_ontology import load_snapshot

    if not entities:
        return {}
    types = (await load_snapshot(org, namespace)).types
    if types.empty:
        return {}
    return await entity_type_rows.entity_types(
        ch,
        org=org,
        namespace=namespace,
        entities=entities,
        accepted=types.accepted,
        clusters={e: identity.names_for(e) for e in entities},
    )


async def _types_or[T](
    read: Awaitable[dict[str, str]], failed: T, *, op: str
) -> dict[str, str] | T:
    """The types `read` answers, or `failed` when it fails, noted `entity_types_unread`."""
    try:
        return await read
    except Exception as e:  # noqa: BLE001 — a type labels an entity; the read answers without it
        degradations.partial(op, "entity_types_unread", e)
        log.warning("%s: entity types unread (%s); answering without them", op, e)
        return failed


async def memory_entity_types(
    org: str, namespace: str, entities: Collection[str], *, op: str
) -> dict[str, str] | None:
    """The type of each of `entities`, the names a memory row of `namespace` stores, that
    has one, as the facts reads label an entity (`read_cluster_types`, over the cluster the
    namespace's identity gathers for each name); None when a read fails, so an answer
    tells a failed read from no type."""
    return await _types_or(_memory_types(org, namespace, entities, op=op), None, op=op)


async def _memory_types(
    org: str, namespace: str, entities: Collection[str], *, op: str
) -> dict[str, str]:
    """`memory_entity_types`'s read, which raises when a read fails. While the namespace
    accepts no entity type the vote reads nothing, so the identity is not read either."""
    from server.identity.app.namespace_ontology import load_snapshot

    if not entities or (await load_snapshot(org, namespace)).types.empty:
        return {}
    identity = await identity_app.resolve_stored(org, namespace, list(entities), op=op)
    return await read_cluster_types(get_client(), org, namespace, entities, identity)


async def cluster_types(
    ch: Any, input: Any, entities: Collection[str], identity: EntityIdentity, *, op: str
) -> dict[str, str]:
    """`read_cluster_types` in `input`'s namespace, and none when a read fails."""
    read = read_cluster_types(ch, input.org, input.namespace, entities, identity)
    return await _types_or(read, {}, op=op)


async def served_types(
    ch: Any,
    input: Any,
    names: Collection[str],
    identity: EntityIdentity,
    *,
    budget: LabelBudget | None,
    op: str,
) -> dict[str, str]:
    """The type of each of `names`, the entities an answer serves, that has one: the labels
    a type filter's `budget` read, and by `cluster_types` the names it did not read. Those
    are read apart from the budget, so a served entity keeps its type when the filter's
    labels ran out, and a type read only to be shown never cuts the answer."""
    if budget is None:
        return await cluster_types(ch, input, names, identity, op=op)
    types, unread = budget.held(names)
    if unread:
        types |= await cluster_types(ch, input, unread, identity, op=op)
    return types


async def _needs_support(org: str, namespace: str) -> bool:
    """Whether a graph read serves a pair or a relation only while a row stands behind
    it (`store.graph_support`): once a sweep of the relink pass that keys the
    namespace's links has gone past it. Before that the namespace reads every open
    fact. Raises when the pass's cursor cannot be read: the read fails, as on any
    failed statement."""
    from server.memory.app import graph_support

    return await graph_support.applies(org, namespace)


async def _withheld(org: str, namespace: str) -> bool:
    """Whether the request reads none of the namespace's graph (`graph_support.withheld`)."""
    from server.memory.app import graph_support

    return bool(await graph_support.withheld(org, [namespace]))


async def _supported_rows(
    ch: Any, op: str, windowed: str, whole: str, params: dict[str, Any]
) -> list[dict[str, Any]]:
    """The rows of one hop, one path frontier, one page of relations or the neighbours
    of one entity under the support test. `windowed` tests only the facts the read can
    keep (`store.graph_support.window_sql`, `store.fact_relations.list_sql`,
    `store.fact_relations.related_window_sql`) and is the answer unless a row is
    `short`: supported facts may then lie past the window, and the read is made again by
    `whole`. Those second reads are counted (`loom.memory.graph.support_rereads`)."""
    rows: list[dict[str, Any]] = await ch.query_all(windowed, params=params)
    if any(r.get("short") for r in rows):
        metrics.record_graph_support_reread(op=op)
        rows = await ch.query_all(whole, params=params)
    return rows


def _settling(marks: LastWrite) -> bool:
    """Whether a graph read reads with sequential consistency: a write that counts at the
    read (`write_now`) settles it exactly when the window is open, and the last graph
    write settles it inside the replication window of its store's clock."""
    window = timedelta(seconds=float(settings.ch_read_your_writes_window_s))
    return (marks.write_now and window > timedelta(0)) or (
        marks.written is not None and marks.started - marks.written < window
    )


async def _after_own_projections(org: str, ns: str) -> LastWrite:
    """Wait (at most `memory_facts_projection_wait_s`) for the graph projections of
    (org, ns) in flight, so a walk sees the edges a write just made. Returns
    `graph_write_marks.last_write`'s marks."""
    import time

    from server.memory.app import after_write
    from server.memory.app import graph_write_marks as marks

    t0 = time.monotonic()
    await after_write.settle(org, ns, timeout_s=settings.memory_facts_projection_wait_s)
    return await marks.last_write(
        org, ns, wait_s=settings.memory_facts_projection_wait_s - (time.monotonic() - t0)
    )


class _Walked(NamedTuple):
    expires: datetime
    started: datetime
    generation: int | None
    walk: FactsTraverseOutput


# Walks remembered per seed and arguments, checked against the graph-write marks. The
# expiry and the start are the marks' store's clock, as its stamps are, and the start is
# read before the walk is; the generation is Postgres's, None under the ClickHouse
# authority.
_walks: TtlCache[tuple[Any, ...], _Walked] = TtlCache(
    lambda: settings.memory_facts_traverse_ttl_s, name="memory.facts_walks", maxsize=512
)


async def _remembered_walk(
    input: FactsTraverseInput,
    *,
    follow: Closure | None,
    rmap: RelationMap,
    types: NodeTypes | None = None,
) -> FactsTraverseOutput:
    """The walk, from the memo when one is kept; `follow` is what a closure's relation
    resolved to, None for a walk that is not a closure, `rmap` the relation map a typed
    walk serves its edges by, and `types` what its `node_types` resolved to."""
    from server.core.ch import sequential_reads, sequential_reads_active
    from server.memory.store import read_your_writes_enabled

    org, ns = input.org, input.namespace
    try:
        marks = await _after_own_projections(org, ns)
    except Exception as e:  # noqa: BLE001 — a walk never fails on its memo's marks
        degradations.partial("facts.traverse", "graph_marks_unread", e)
        log.warning("facts.traverse: graph marks unread (%s); walking without the memo", e)
        return await _handle_facts_traverse_uncached(input, follow=follow, rmap=rmap, types=types)
    started = marks.started
    key = _traverse_key(input, follow=follow, rmap=rmap, types=types)
    hit = _walks.get(key)
    if (
        hit is not None
        and not marks.write_now
        and hit.expires > started
        and hit.generation == marks.generation
        # A write in the walk's own millisecond retires it (`>`).
        and (marks.written is None or hit.started > marks.written)
    ):
        return hit.walk.model_copy(deep=True)
    settling = _settling(marks)
    with degradations.unit():
        if settling and read_your_writes_enabled() and not sequential_reads_active():
            with sequential_reads():
                out = await _handle_facts_traverse_uncached(
                    input, follow=follow, rmap=rmap, types=types
                )
        else:
            out = await _handle_facts_traverse_uncached(
                input, follow=follow, rmap=rmap, types=types
            )
        whole = degradations.keepable()  # a walk a read left smaller is not kept
    # A seed too long to be an entity is not kept either: no writer stores a node of that
    # length, and the walk answers the seed as sent.
    if settling or marks.write_now or not whole or not fits_entity(input.seed_entity):
        return out
    expires = started + timedelta(seconds=settings.memory_facts_traverse_ttl_s)
    _walks.put(key, _Walked(expires, started, marks.generation, out.model_copy(deep=True)))
    return out


def reset_traverse_cache() -> None:
    """Tests: forget remembered walks."""
    _walks.clear()


# A closure walks the field's cap unless it sends fewer hops: its node cap, not the hop
# count, bounds what it reads.
CLOSURE_HOPS = 4


def walk_hops(input: FactsTraverseInput) -> int:
    """The hops a walk takes: `max_hops`, whose default is 2, except for a closure that
    did not send it, which walks `CLOSURE_HOPS`."""
    if input.closure and "max_hops" not in input.model_fields_set:
        return CLOSURE_HOPS
    return int(input.max_hops)


def _traverse_key(
    input: FactsTraverseInput,
    *,
    follow: Closure | None,
    rmap: RelationMap,
    types: NodeTypes | None = None,
) -> tuple[Any, ...]:
    """A digest of the walk's seed and arguments, so the key does not follow the arguments
    a request sent; the org and the namespace stay as text. The hops are those the walk
    takes, so a closure that sent no `max_hops` and one that sent 4 share an entry. A
    closure keeps no per-parent top-K, stops at no hub and ranks by `co_occur` alone, so
    closures that differ only in those fields share an entry too. A closure also keys by
    `follow`, the stored forms, the direction and the names its relation resolved to in
    the relation map, and a typed walk by the map's fingerprint: a register that changes a
    verb's aliases or inverse changes what a walk reads and the names it serves. A walk
    with `node_types` keys by the types they admit and the type tree's fingerprint, so a
    register that moves a type under another is not answered from a walk read before it."""
    trim: tuple[Any, ...] = ()
    if not input.closure:
        # The EFFECTIVE hub thresholds: a request that leaves them unset must not read a
        # walk cached under others.
        trim = (int(input.top_k_per_hop), _hub_policy_for(input), _rank_by_for(input))
    walk = (
        input.seed_entity.strip().lower(),
        walk_hops(input),
        int(input.min_co_occur),
        int(input.max_nodes),
        input.as_of.isoformat() if input.as_of is not None else "",
        tuple(sorted(query_relation(r) for r in input.relations)),
        bool(input.labeled),
        trim,
        input.closure or "",
        follow.key() if follow is not None else (),
        rmap.fingerprint,
        (tuple(sorted(types.names)), types.fingerprint) if types is not None else (),
    )
    digest = hashlib.blake2b(repr(walk).encode(), digest_size=16)
    return (input.org, input.namespace, digest.hexdigest())


async def handle_facts_traverse(input: FactsTraverseInput) -> FactsTraverseOutput:
    """A walk is remembered for a minute per seed and arguments. The Graph page re-walks the
    same seed on every hover and re-click, and a two-hop walk reads tens of MB of
    entity_triples (26–54 MB measured). Same seed, same minute, no graph write between: the
    same nodes.

    Read-your-writes, across the server's processes: a walk first waits (bounded) for the
    graph projections of its namespace that began before it and are still being written
    beside a `memory.set` response, in this process and in the others that share the marks
    (server/memory/app/graph_write_marks.py); one still in flight after the wait counts as a
    write. A remembered walk read before the namespace's last graph write is not served, a
    walk inside the replication window after that write reads with sequential consistency,
    and such a walk is not remembered — its edges may still be landing.

    A closure's relation is checked first, against the namespace's ontology snapshot: a
    relation unmarked or retired is refused at once, never served from the memo, and the
    refusal neither waits for the graph projections nor reads the seed. A request that reads
    none of the namespace's graph (`graph_support.withheld`) walks no node and never reads
    the memo."""
    follow: Closure | None = None
    rmap = relation_map.IDENTITY
    types: NodeTypes | None = None
    snap: OntologySnapshot | None = None
    if input.node_types:
        # Resolved, or refused, before the walk: an unread snapshot refuses it.
        snap = await filter_snapshot(input.org, input.namespace)
        types = NodeTypes.of(snap, input.namespace, input.node_types)
        metrics.record_type_filter(kind="anchored")
    if input.closure:
        # Imported here: the closure module imports this one.
        from server.memory.app.facts_closure import require_transitive

        follow = await require_transitive(input)
    elif snap is not None:
        rmap = snap.relation_map
    elif input.labeled or input.relations:
        rmap = await _relation_map_for_read(input.org, input.namespace, "facts.traverse")
    if await _withheld(input.org, input.namespace):
        return _dated(FactsTraverseOutput(seed=_spelled(input.seed_entity)[0], nodes=[]), input)
    return _dated(await _remembered_walk(input, follow=follow, rmap=rmap, types=types), input)


# A walk with `node_types` reads this many times each parent's `top_k_per_hop`, so that the
# nodes its labels drop leave room for the parent's K of the types asked.
# not a setting: the over-read the label budget is sized for
NODE_TYPES_OVER_READ: Final = 4


@dataclass(frozen=True, slots=True)
class NodeTypes:
    """A walk's `node_types`: the types they admit, each with its subtypes; the types the
    namespace accepts, which label the nodes; and the fingerprint of its type tree, which
    keys the walk's memo."""

    names: frozenset[str]
    accepted: tuple[str, ...]
    fingerprint: int

    @classmethod
    def of(cls, snap: OntologySnapshot, namespace: str, spellings: Iterable[str]) -> NodeTypes:
        """Each of `spellings` resolved in `snap`'s type tree (`type_filter.resolve`), which
        refuses one that names no accepted type."""
        names = frozenset[str]().union(
            *(resolve(snap.types, namespace, s).names for s in spellings)
        )
        return cls(names, tuple(snap.types.accepted), snap.types.fingerprint)

    def gate(self, ch: Any, input: FactsTraverseInput) -> NodeTypeGate:
        """The gate of one walk, with its own label budget."""
        budget = LabelBudget(
            ch,
            org=input.org,
            namespace=input.namespace,
            accepted=self.accepted,
            op="facts.traverse",
        )
        return NodeTypeGate(self.names, budget, int(input.top_k_per_hop))


@dataclass
class NodeTypeGate:
    """What a walk with `node_types` keeps of each hop: the names labelled with a type it
    admits (`admit`), at most `per_parent` a parent (`trim`); `labels` holds the label of
    each name admitted."""

    names: frozenset[str]
    budget: LabelBudget
    per_parent: int
    labels: dict[str, str] = field(default_factory=dict)

    async def admit(self, clusters: Mapping[str, tuple[str, ...]]) -> dict[str, tuple[str, ...]]:
        """Of `clusters`, each name a hop reached with its cluster's names as `see` answers
        them, those labelled with an admitted type. A name the budget left unlabelled is
        left out too."""
        got = await self.budget.labels(clusters)
        kept: dict[str, tuple[str, ...]] = {}
        for name, names in clusters.items():
            label = got.get(name)
            if label in self.names:
                self.labels[name] = label
                kept[name] = names
        return kept

    def trim(self, rows: list[dict[str, Any]], admitted: Collection[str]) -> list[dict[str, Any]]:
        """Of a hop's `rows`, in the order the hop read them (each parent's ranked by the
        walk's `rank_by`, best first), those that reach an `admitted` name, at most
        `per_parent` a parent: the K a walk with no `node_types` keeps of each parent, of
        the types asked. A name cut here stays reachable from another parent."""
        taken: dict[str, int] = {}
        out: list[dict[str, Any]] = []
        for r in rows:
            parent = str(r["src"])
            n = taken.get(parent, 0)
            if n < self.per_parent and str(r["dst"]) in admitted:
                taken[parent] = n + 1
                out.append(r)
        return out


async def _handle_facts_traverse_uncached(
    input: FactsTraverseInput,
    *,
    follow: Closure | None,
    rmap: RelationMap,
    types: NodeTypes | None = None,
) -> FactsTraverseOutput:
    """N-hop entity graph walk, one bounded ClickHouse query per hop; a hop under the
    support test whose window cannot answer is read a second time (`_supported_rows`).

    The walk trims BEFORE it expands. Each hop sends the current frontier (at most
    `top_k_per_hop` entities per parent of the previous hop) as an IN list, aggregates the
    bidirectional edge set per (src, dst) pair, drops anything already visited, and keeps the
    top-K strongest pairs per parent with `LIMIT K BY src`. Only those K children become the
    next frontier, each with the names of its cluster (at most `READABLE_CAP` a node), so
    a hop-h frontier has at most K^h nodes per name of the seed's cluster (the first
    frontier) and the whole walk at most `max_nodes` rows. A single WITH RECURSIVE CTE
    that expands every qualifying neighbour and trims afterwards returns tens of thousands
    of nodes for a two-hop walk from a hub, and exceeds the ClickHouse memory limit at
    three hops on a graph of ~1.7M edges.

    entity_edges is plain MergeTree holding one raw row per observation
    (the write path inserts co_occur=1 each time; the engine never
    collapses them), so the edge set aggregates sum(co_occur) per
    (src, dst) pair at read time: `min_co_occur` compares against the
    pair's observation total, `via_co_occur` reports that total. The
    validity filter applies to the raw rows BEFORE the sum — valid_from /
    valid_to vary per row, so an engine-level merge could not honor the
    `as_of` window.

    The visited set is global to the walk (an entity is reported once, at
    the first hop that reaches it, via its strongest parent), so `path` is
    the shortest chain the walk found and a reader can draw the result as
    a tree.

    A typed walk reads every stored form of a registered relation it names and serves
    each edge under the name asked (`facts_served.serve_edges`, over `rmap`).

    A closure follows one transitive relation in one direction instead, over `follow`,
    what `handle_facts_traverse` resolved its relation to (`facts_closure.closure_walk`).

    With `types` (`node_types`) a hop reads `NODE_TYPES_OVER_READ` times each parent's
    top-K and keeps, per parent, the first K names of the types asked in the hop's rank
    order (`NodeTypeGate`); the seed is never labelled. A hop the label budget cannot label
    whole ends the walk, `truncated`.
    """
    ch = get_client()
    gate = types.gate(ch, input) if types is not None else None
    if input.closure:
        # Imported here: the closure module imports this one.
        from server.memory.app.facts_closure import closure_walk

        # Never a typed walk over `relations`: that would answer a different question.
        assert follow is not None, "handle_facts_traverse resolves every closure's relation"
        return await closure_walk(input, follow, ch, gate=gate)
    setup = await walk_setup(input, ch)
    if setup.hidden:
        return setup.unwalked()
    params, supported = setup.params, setup.supported
    if gate is not None:
        params["top_k_per_hop"] = NODE_TYPES_OVER_READ * int(input.top_k_per_hop)
    asked: list[Forms] = []
    if input.relations:
        asked, params["rels"] = walked_relations(rmap, input.relations)
    typed = bool(input.labeled or input.relations)
    # Typed walk: the edge set comes from entity_triples, carrying the relation and its
    # direction, with an optional label filter. Same aggregation, same trim: only the
    # edge source changes.
    hop: dict[str, Any] = {
        "typed": typed,
        "relation_predicate": RELATIONS_SQL if input.relations else "",
        "validity_predicate": setup.validity,
        "rank_by": _rank_by_for(input),
        "supported": supported,
        "past": setup.past,
    }
    sql = _traverse_hop_sql(**hop)
    windowed = _traverse_hop_sql(**hop, windowed=True) if supported else ""

    async def _hop(frontier: list[str], visited: list[str]) -> list[dict[str, Any]]:
        # A cluster's names make long lists. Each part of the frontier fits one form field
        # and reads its own parents' top-K. `visited` only spares the statement rows the
        # walk drops anyway, so past one field its first names are bound.
        skip = fitting(visited)

        async def part(names: list[str]) -> list[dict[str, Any]]:
            at = {**params, "frontier": names, "visited": skip}
            if supported:
                return await _supported_rows(ch, "facts.traverse", windowed, sql, at)
            return await ch.query_all(sql, params=at)

        found = await asyncio.gather(*(part(names) for names in chunks(frontier)))
        rows = [r for rows in found for r in rows]
        return serve_edges(rows, asked, rmap) if typed else rows

    hub_degree, hub_share = _hub_policy_for(input)
    seed, nodes, truncated, hubs = await _walk(
        _hop,
        seed_spellings=setup.seeds,
        max_hops=int(input.max_hops),
        max_nodes=int(input.max_nodes),
        hub_fn=(
            _hub_lookup(ch, input.org, input.namespace, hub_degree, hub_share)
            if (hub_degree or hub_share)
            else None
        ),
        see=setup.see,
        gate=gate,
    )
    seed_cid = await colour_by_community(ch, input.org, input.namespace, seed, nodes)
    return FactsTraverseOutput(
        seed=seed,
        seed_community_id=seed_cid,
        nodes=nodes,
        truncated=truncated,
        hubs=hubs,
        identity=setup.block,
    )


# The relation filter of a typed walk over `params["rels"]`, the stored forms of the
# relations it names (`walked_relations`), as facts.path and facts.list filter it: a plain
# lower-case form would miss every inflected verb (`works_at` is stored `work_at`).
RELATIONS_SQL = "AND relation IN {rels:Array(String)}"


@dataclass
class WalkSetup:
    """What a walk and a closure share before their first hop: the seed in the namespace's
    identity, and the parameters and predicates of the hop statement."""

    seed: str  # the seed's canonical form
    hidden: bool  # a person hides the seed: the walk answers no node
    block: list[IdentityEntry] | None  # the answer's identity block
    seeds: list[str]  # the names the first hop leaves from: the seed's cluster
    # Each name a hop reached with its cluster's names, the display name first; the hidden
    # ones left out.
    see: Callable[[list[str]], Awaitable[dict[str, tuple[str, ...]]]]
    params: dict[str, Any]
    validity: str  # the validity predicate of the edge rows
    supported: bool  # a fact is followed only while a row stands behind it
    past: bool  # `as_of` was sent

    def unwalked(self) -> FactsTraverseOutput:
        """The answer for a hidden seed: no node."""
        return FactsTraverseOutput(seed=self.seed, nodes=[], identity=self.block)


async def walk_setup(input: FactsTraverseInput, ch: Any) -> WalkSetup:
    """The seed and its identity, and the hop statement's parameters.

    The seed is canonicalised the way the WRITE path stores entities (articles and
    possessives stripped, head noun singularised, first person -> "user"), exactly as
    facts.path does: a bare lower() would make "Alice's" and "The user" miss the rows
    written for "alice" and "user", and memory.ask's expansion step passes seeds in the
    question's own words. The walk leaves from every name of the seed's cluster in the
    namespace's identity, in every spelling a node can have for it."""
    spellings = _spelled(input.seed_entity)
    identity = await identity_app.resolve(
        input.org, input.namespace, [input.seed_entity], op="facts.traverse", ch=ch
    )
    identity_app.note_capped("facts.traverse", identity, [input.seed_entity])
    block = identity.block() or None
    hidden = identity.hidden(spellings[0])
    seeds = list(identity.matching(input.seed_entity)) or spellings

    async def see(names: list[str]) -> dict[str, tuple[str, ...]]:
        """Each name a hop reached with its cluster's names, the display name first;
        the hidden ones left out. One more round of the identity for each hop."""
        nonlocal identity
        identity = await identity_app.widen(identity, names, op="facts.traverse", ch=ch)
        hidden = await identity_app.hidden_among(identity, names, op="facts.traverse", ch=ch)
        return {
            n: tuple(dict.fromkeys((identity.display(n), *identity.names_for(n))))
            for n in names
            if n not in hidden
        }

    params: dict[str, Any] = {
        "org": input.org,
        "ns": input.namespace,
        "top_k_per_hop": int(input.top_k_per_hop),
        "min_co": int(input.min_co_occur),
    }
    if input.as_of is not None:
        params |= _past_params(input.as_of)
    # Both typed and untyped edges use half-open validity intervals.
    interval = fact_relations.interval_sql(past=input.as_of is not None)
    validity_predicate = f"""
              AND {interval}
    """
    return WalkSetup(
        seed=spellings[0],
        hidden=hidden,
        block=block,
        seeds=seeds,
        see=see,
        params=params,
        validity=validity_predicate,
        # A hidden seed is walked no further: its support is not read.
        supported=not hidden and await _needs_support(input.org, input.namespace),
        past=input.as_of is not None,
    )


def _rank_by_for(input: FactsTraverseInput) -> str:
    """What this walk's trim ranks by: the request's `rank_by` when given, else the
    deployment default."""
    if input.rank_by:
        return str(input.rank_by)
    from server.settings import settings

    return settings.facts_traverse_rank_by


def _hub_policy_for(input: FactsTraverseInput) -> tuple[int, float]:
    """The hub thresholds this walk applies: the request's values when given,
    else the deployment default share (the absolute `hub_degree` rule runs only
    when the request asks for it). (0, 0.0) = expand all."""
    from server.settings import settings

    degree = max(0, int(input.hub_degree or 0))
    if input.hub_share is not None:
        share = float(input.hub_share)
    else:
        share = max(0.0, float(settings.facts_traverse_hub_share))
    return degree, share


def is_hub(pair_co_occur: int, degree: int, *, hub_degree: int, hub_share: float) -> bool:
    """The hub decision for one reached node: its degree is at or above `hub_degree`, or the
    edge that reached it is at most `hub_share` of that degree. A node the degree table does
    not know (degree 0) is never a hub. Pure."""
    if degree <= 0:
        return False
    if hub_degree > 0 and degree >= hub_degree:
        return True
    return hub_share > 0 and (float(pair_co_occur) / float(degree)) <= hub_share


def _hub_lookup(ch: Any, org: str, namespace: str, hub_degree: int, hub_share: float) -> Any:
    """Hub policy: which of the entities a hop
    reached are hubs, and every one's degree. One read per hop, over the
    hop's new nodes only. Fails open — a namespace whose degree table is
    missing or unreadable walks as if the policy were off, and says so in
    the log."""

    async def _hubs(
        pairs: list[tuple[str, int, int | None]],
    ) -> tuple[set[str], dict[str, int]]:
        # A hop ranked by specificity already joined the degrees; only the nodes that arrived
        # without one are read.
        degree_of = {e: int(d) for e, _, d in pairs if d is not None}
        missing = [e for e, _, d in pairs if d is None]
        if missing:
            try:
                rows = await ch.query_all(
                    _HUB_DEGREE_SQL, params={"org": org, "ns": namespace, "ents": missing}
                )
            except Exception as e:  # noqa: BLE001 — the policy is additive
                degradations.partial("facts.traverse", "hub_policy_off", e)
                log.warning("facts.traverse: hub degree lookup failed (open): %s", e)
                rows = []
            degree_of.update({str(r["entity"]): int(r["d"] or 0) for r in rows})
        held = {
            e
            for e, w, _ in pairs
            if is_hub(int(w), degree_of.get(e, 0), hub_degree=hub_degree, hub_share=hub_share)
        }
        return held, degree_of

    return _hubs


def _new_nodes(rows: list[dict[str, Any]], *, seen: Collection[str]) -> list[dict[str, Any]]:
    """One row per entity a hop reached for the first time: the strongest
    edge that reached it wins, strongest first, name as the tie-break."""
    best: dict[str, dict[str, Any]] = {}
    for r in rows:
        dst = str(r["dst"])
        if dst in seen:
            continue
        cur = best.get(dst)
        if cur is None or int(r["pair_co_occur"]) > int(cur["pair_co_occur"]):
            best[dst] = r
    return sorted(best.values(), key=lambda r: (-int(r["pair_co_occur"]), str(r["dst"])))


@dataclass
class _Reached:
    """The stored names a walk reached, each with its node's weight and path, and in
    `visited` the names it left out too: the hop SQL skips them all."""

    visited: dict[str, None]
    weight_of: dict[str, float]
    path_of: dict[str, list[str]]

    @classmethod
    def seeds(cls, names: list[str]) -> _Reached:
        return cls(dict.fromkeys(names), dict.fromkeys(names, 1.0), {s: [s] for s in names})

    def mark(self, names: Iterable[str], weight: float, path: list[str]) -> list[str]:
        """Record `names` as reached at `weight` along `path`; the ones new to the walk."""
        new = [n for n in dict.fromkeys(names) if n not in self.weight_of]
        for name in new:
            self.weight_of[name] = weight
            self.path_of[name] = path
            self.visited[name] = None
        return new


def _by_cluster(
    rows: list[dict[str, Any]],
    names: Mapping[str, tuple[str, ...]],
    nodes: Collection[str],
    room: int,
) -> tuple[dict[str, dict[str, Any]], list[tuple[str, str]], bool]:
    """A hop's new rows, strongest first, by cluster: the row that makes each new node
    (its cluster's strongest, while there is `room` for nodes), the (entity, stored
    name) of each row whose cluster already is a node, and whether a node was left out
    for room."""
    fresh: dict[str, dict[str, Any]] = {}
    merged: list[tuple[str, str]] = []
    capped = False
    for r in rows:
        dst = str(r["dst"])
        entity = names.get(dst, (dst,))[0]
        if entity in nodes or entity in fresh:
            merged.append((entity, dst))
        elif len(fresh) < room:
            fresh[entity] = r
        else:
            capped = True
    return fresh, merged, capped


async def _walk(
    hop_fn: Any,
    *,
    seed_spellings: list[str],
    max_hops: int,
    max_nodes: int,
    hub_fn: Any = None,
    see: Callable[[list[str]], Awaitable[Mapping[str, tuple[str, ...]]]] | None = None,
    gate: NodeTypeGate | None = None,
) -> tuple[str, list[Any], bool, list[str]]:
    """The hop loop of facts.traverse: the first hop leaves from every name of the seed
    at once (each one a parent, none of them reported as a node), then the walk expands
    frontier by frontier until max_hops, an empty frontier, or the node ceiling.
    Returns (the seed: the first name with an edge, else the first; nodes ordered by
    hop then weight; truncated; hubs). A path starts at the stored name its first edge
    is stored on, which is another entity when two names share a spelling ("mars",
    "mar"), and then names each node by its `entity`.

    `hub_fn`, when given, takes the hop's new (entity, via_co_occur) pairs and names which
    are hubs, with every node's degree; hubs are reported like any other node but leave the
    frontier, so the walk does not continue through them. The seed is never asked about: the
    caller chose it. None = every node expands.

    `see`, when given, maps each name a hop reached to its cluster's names, the display
    name first, and leaves out the hidden ones: a hidden name is no node, and joins
    `visited` so later hops spend no place on it. The names of one cluster are one node,
    shown under the display name and listing the stored names the walk reached in
    `spellings`; the cluster's other names join the frontier and are not reported
    again.

    `gate`, when given with `see` (`node_types`), keeps of the names `see` kept those of
    the types asked, which a later hop does not reach again either, and of the hop's rows
    to them the first K a parent in its rank order; once its label budget runs out the
    walk ends after the hop, `truncated`."""

    rows: list[dict[str, Any]] = await hop_fn(list(seed_spellings), list(seed_spellings))
    with_edges = {str(r["src"]) for r in rows}
    seed = next((s for s in seed_spellings if s in with_edges), seed_spellings[0])
    nodes: list[Any] = []
    by_entity: dict[str, Any] = {}
    hubs: list[str] = []
    reached = _Reached.seeds(seed_spellings)
    hop = 1
    capped = False
    while True:
        new_rows = _new_nodes(rows, seen=reached.visited)
        names: Mapping[str, tuple[str, ...]] = {}
        if see is not None and new_rows:
            dsts = [str(r["dst"]) for r in new_rows]
            names = await see(dsts)
            if gate is not None:
                names = await gate.admit(names)
            reached.visited.update(dict.fromkeys(n for n in dsts if n not in names))
            if gate is None:
                new_rows = [r for r in new_rows if str(r["dst"]) in names]
            else:
                # Each parent's K are cut from the hop's rows in its own rank order, as the
                # hop cuts a walk with no `node_types`; they then merge as its rows do.
                new_rows = _new_nodes(gate.trim(rows, names), seen=())
        fresh, merged, capped = _by_cluster(new_rows, names, by_entity, max_nodes - len(nodes))
        capped = capped or (gate is not None and gate.budget.exhausted)
        held, degree_of = await _hubs_of(list(fresh.values()), hub_fn)
        frontier: dict[str, None] = {}
        for entity, r in fresh.items():
            parent, dst = str(r["src"]), str(r["dst"])
            cw = reached.weight_of.get(parent, 1.0) + 1.0 / float(hop)
            path = [*reached.path_of.get(parent, [parent]), entity]
            new_names = reached.mark((dst, *names.get(dst, ())), cw, path)
            held_here = dst in held
            if held_here:
                hubs.append(entity)
            else:
                frontier.update(dict.fromkeys(new_names))
            node = _TraversalNode(
                entity=entity,
                spellings=[dst],
                hop=hop,
                cumulative_weight=cw,
                via_co_occur=int(r["pair_co_occur"]),
                via_relation=str(r.get("relation") or ""),
                via_direction=str(r.get("direction") or ""),
                via_inverse=bool(r.get("via_inverse")),
                read_from=r.get("read_from"),
                relation_stored=r.get("relation_stored"),
                via_provenance=str(r.get("provenance") or ""),
                valid_from=iso_utc_ms(r.get("valid_from")),
                valid_to=iso_utc_ms(r.get("valid_to")),
                hub=held_here,
                degree=int(degree_of.get(dst, 0)),
                path=path,
                entity_type=gate.labels.get(dst, "") if gate is not None else "",
            )
            by_entity[entity] = node
            nodes.append(node)
        for entity, dst in merged:
            node = by_entity[entity]
            if dst not in node.spellings:
                node.spellings.append(dst)
            new_names = reached.mark([dst], node.cumulative_weight, node.path)
            if new_names and entity in fresh and not node.hub:
                frontier[dst] = None  # a node of this hop leaves from all its names
        if capped or not frontier or hop >= max_hops:
            break
        hop += 1
        rows = await hop_fn(list(frontier), list(reached.visited))
    nodes.sort(key=lambda n: (n.hop, -n.cumulative_weight, n.entity))
    return seed, nodes, capped, hubs


async def _hubs_of(kept: list[dict[str, Any]], hub_fn: Any) -> tuple[set[str], dict[str, int]]:
    """The hubs among a hop's kept rows and every node's degree: the degrees the hop SQL
    joined, and those `hub_fn` read. No hub without `hub_fn`."""
    degree_of = {str(r["dst"]): int(r["degree"]) for r in kept if r.get("degree") is not None}
    if hub_fn is None or not kept:
        return set(), degree_of
    held, more = await hub_fn(
        [(str(r["dst"]), int(r["pair_co_occur"]), degree_of.get(str(r["dst"]))) for r in kept]
    )
    degree_of.update(more)
    return set(held), degree_of


async def colour_by_community(
    ch: Any, org: str, namespace: str, seed: str, nodes: list[Any]
) -> int | None:
    """Colour by community: one lookup for the seed and every node, fail-open; a namespace
    the communities worker has not visited answers with None everywhere."""
    if not nodes:
        return None
    try:
        from server.memory.app.entity_communities import community_assignment

        assignment = await community_assignment(
            ch, org=org, namespaces=[namespace], entities=[seed, *(n.entity for n in nodes)]
        )
        for n in nodes:
            n.community_id = assignment.get(n.entity)
        return assignment.get(seed)
    except Exception as e:  # noqa: BLE001 — communities are additive
        degradations.partial("facts.traverse", "communities_dropped", e)
        log.debug("facts.traverse: community lookup skipped: %s", e)
        return None


async def handle_facts_path(input: FactsPathInput) -> FactsPathOutput:
    """`_facts_path`; a request that reads none of the namespace's graph
    (`graph_support.withheld`) finds no path."""
    if await _withheld(input.org, input.namespace):
        return _dated(_no_path(_spelled(input.entity_a)[0], _spelled(input.entity_b)[0]), input)
    return _dated(await _facts_path(input), input)


def _spelled(raw: str) -> list[str]:
    """The spellings a stored node can have for the asked name `raw` (`entity_spellings`),
    or `raw` lower-cased when it has no canonical form."""
    return entity_spellings(raw) or [raw.strip().lower()]


def _related_name(raw: str) -> str:
    """The name `facts.related` answers for the asked name `raw`: its first spelling
    (`entity_spellings`), '' when it has no canonical form, which names no node."""
    return next(iter(entity_spellings(raw)), "")


def _no_path(a_text: str, b_text: str) -> FactsPathOutput:
    """The answer of a path search between `a_text` and `b_text` that found none."""
    return FactsPathOutput(
        entity_a=a_text, entity_b=b_text, found=False, path=[], edges=[], hops=0, truncated=False
    )


async def _facts_path(input: FactsPathInput) -> FactsPathOutput:
    """A path between two entities: bidirectional bounded BFS.

    Each step fetches ONE frontier from ClickHouse — the neighbours of the
    smaller side's frontier over the aggregated, validity-filtered edge set
    facts.traverse walks (sum of raw observation rows per pair, `min_co_occur`
    against the total, per-src top-k trim) — and the meeting test runs in
    Python (memory/domain/graph_path). `max_hops` bounds the total path length, so
    each side explores at most ceil(max_hops / 2) hops: the explored set is
    ~2·b^(d/2) instead of b^d.

    Validity mirrors facts.traverse exactly: `as_of` = interval containment;
    default = edges whose valid_to is open or in the future. Both entities are
    canonicalised the way the write path stores them (canonical_entity_text),
    so "Alice's" finds "alice" and "error:Timeouts" finds "error:timeouts", and each
    side starts from every spelling a stored node can have for its name
    (`entity_spellings`): "repos" leaves from "repo" too, "Tomas" from a stored "toma".
    `path` names each node by its cluster's display name, so it can start or end in such
    a spelling. Two names with one canonical form are one entity, a zero-hop path; two
    that only offer each other as a spelling ("Mars", "Mar") are two, each searched from
    its own form.

    A path over co-occurrence pairs crosses a pair only while a row stands behind it,
    as a walk follows it (`store.graph_support`), now and with `as_of`. Every path,
    typed or not, reads with sequential consistency inside the replication window after
    the namespace's last graph write, as a walk does.
    """
    return await _reads_own_graph_writes(
        "facts.path", input.org, input.namespace, lambda: _path_between(input)
    )


async def _path_between(input: FactsPathInput) -> FactsPathOutput:
    """`_facts_path` once the graph projections in flight landed: each end is its
    cluster in the namespace's identity, and a hidden end is no node."""
    a_spellings, b_spellings = _spelled(input.entity_a), _spelled(input.entity_b)
    a_text, b_text = a_spellings[0], b_spellings[0]
    asked = [input.entity_a, input.entity_b]
    identity = await identity_app.resolve(
        input.org, input.namespace, asked, op="facts.path", ch=get_client()
    )
    identity_app.note_capped("facts.path", identity, asked)
    block = identity.block() or None
    a_names = list(identity.matching(input.entity_a)) or a_spellings
    b_names = list(identity.matching(input.entity_b)) or b_spellings
    ends = _no_path(a_text, b_text).model_copy(update={"identity": block})
    if identity.hidden(a_text) or identity.hidden(b_text):
        return ends
    if identity.display(a_text) == identity.display(b_text):
        # one canonical form, or one cluster: one entity, a zero-hop path
        return ends.model_copy(update={"found": True, "path": [identity.display(a_text)]})
    return await _path_search(input, a_names, b_names, identity)


async def _path_relations(
    input: FactsPathInput, params: dict[str, Any]
) -> tuple[RelationMap, list[Forms], str]:
    """(the relation map a typed path serves its edges by, the forms of the relations it
    names, its relation filter), binding the stored forms it reads in `params`. A path
    over pairs reads no map."""
    if not (input.labeled or input.relations):
        return relation_map.IDENTITY, [], ""
    rmap = await _relation_map_for_read(input.org, input.namespace, "facts.path")
    if not input.relations:
        return rmap, [], ""
    asked, params["rels"] = walked_relations(rmap, input.relations)
    return rmap, asked, "AND relation IN {rels:Array(String)}"


async def _path_search(
    input: FactsPathInput,
    a_spellings: list[str],
    b_spellings: list[str],
    identity: EntityIdentity,
) -> FactsPathOutput:
    """The search of `_facts_path` between two different entities, each given as the
    names of its cluster, every spelling a stored node can have for them included, the
    canonical form first. Each name a step reaches brings the other names of its
    cluster, reached the same way, and `path` names each node by its cluster's display
    name; `edges` keep the stored names. A name a person hides is crossed by no path."""
    from server.memory.domain import graph_path as gp

    a_text, b_text = a_spellings[0], b_spellings[0]
    block = identity.block() or None

    ch = get_client()
    params: dict[str, Any] = {
        "org": input.org,
        "ns": input.namespace,
        "top_k_per_hop": int(input.top_k_per_hop),
        "min_co": int(input.min_co_occur),
    }
    if input.as_of is not None:
        params |= _past_params(input.as_of)

    interval = fact_relations.interval_sql(past=input.as_of is not None)
    validity_predicate = f"""
              AND {interval}
    """
    typed = bool(input.labeled or input.relations)
    rmap, asked, relation_predicate = await _path_relations(input, params)
    supported = not typed and await _needs_support(input.org, input.namespace)
    past = input.as_of is not None
    edge_union = _edge_set_sql(
        typed=typed,
        relation_predicate=relation_predicate,
        validity_predicate=validity_predicate,
        open_ended=supported and past,
    )
    frontier_sql = _path_frontier_sql(edge_union, supported=supported, past=past)
    windowed = (
        _path_frontier_sql(edge_union, supported=True, past=past, windowed=True)
        if supported
        else ""
    )

    # A spelling both names can have ("mars" and "mar" each offer the other) belongs to
    # neither side: the ends are two entities, and only the stored edges can join them.
    a = gp.Side(root=a_text, spellings=tuple(s for s in a_spellings[1:] if s not in b_spellings))
    b = gp.Side(root=b_text, spellings=tuple(s for s in b_spellings[1:] if s not in a_spellings))

    async def part(names: list[str]) -> list[dict[str, Any]]:
        at = {**params, "frontier": names}
        if supported:
            return await _supported_rows(ch, "facts.path", windowed, frontier_sql, at)
        return await ch.query_all(frontier_sql, params=at)

    trimmed = False
    hops_explored = 0
    while a.depth + b.depth < int(input.max_hops):
        side = gp.pick_side(a, b)
        if not side.frontier:
            break
        # A cluster's names make long frontiers. Each part fits one form field and reads
        # its own parents' top-K; the rows are taken in src order, as one statement
        # orders them, so a name two parents reach keeps the same parent.
        found = await asyncio.gather(*(part(names) for names in chunks(side.frontier)))
        rows = sorted((r for got in found for r in got), key=lambda r: str(r["src"]))
        if typed:
            rows = serve_edges(rows, asked, rmap)
        if any(int(r.get("degree") or 0) > int(input.top_k_per_hop) for r in rows):
            trimmed = True
        # Each name reached brings its cluster: one more read of the identity per step.
        reached = {str(r["dst"]) for r in rows}
        identity = await identity_app.widen(identity, reached, op="facts.path", ch=ch)
        hidden = await identity_app.hidden_among(identity, reached, op="facts.path", ch=ch)
        new = gp.absorb(side, [r for r in rows if str(r["dst"]) not in hidden])
        new = gp.join(side, {n: identity.names_for(n) for n in new})
        hops_explored += 1
        other = b if side is a else a
        hit = gp.meet(a, b, (n for n in new if n in other.visited))
        if hit is not None:
            nodes, edges = hit
            return FactsPathOutput(
                entity_a=a_text,
                entity_b=b_text,
                found=True,
                path=[identity.display(n) for n in nodes],
                edges=[_PathEdge.model_validate(e, from_attributes=True) for e in edges],
                hops=len(edges),
                truncated=False,
                identity=block,
            )
    exhausted_budget = bool(a.frontier and b.frontier)
    return FactsPathOutput(
        entity_a=a_text,
        entity_b=b_text,
        found=False,
        path=[],
        edges=[],
        hops=hops_explored,
        truncated=exhausted_budget or trimmed,
        identity=block,
    )


async def handle_facts_expire_by_adapter(
    input: FactsExpireByAdapterInput,
) -> FactsExpireByAdapterOutput:
    ch = get_client()
    conf_threshold = float(input.max_confidence) + 1e-6
    params = {
        "org": input.org,
        "ns": input.namespace,
        "adapter": input.adapter_name,
        "conf": conf_threshold,
    }

    cnt_row = await ch.query_one(
        """
        SELECT
            (SELECT count() FROM loom.entity_triples
             WHERE org = {org:String} AND namespace = {ns:String}
               AND adapter_name = {adapter:String}
               AND confidence < {conf:Float32}) AS t_count,
            (SELECT count() FROM loom.entity_triple_memories
             WHERE org = {org:String} AND namespace = {ns:String}
               AND adapter_name = {adapter:String}
               AND confidence < {conf:Float32}) AS tm_count
        """,
        params=params,
    )
    t_count = int(cnt_row["t_count"] if cnt_row else 0)
    tm_count = int(cnt_row["tm_count"] if cnt_row else 0)

    if t_count == 0 and tm_count == 0:
        return FactsExpireByAdapterOutput(expired_triples=0, expired_triple_memories=0)
    async with governance_journal.removal(
        "facts.expire_by_adapter",
        org=input.org,
        namespace=input.namespace,
        body={"adapter": input.adapter_name, "below_confidence": conf_threshold},
        actor=writer_actor(),
    ):
        if t_count > 0:
            await ch.execute(
                "ALTER TABLE loom.entity_triples "
                "DELETE WHERE org = {org:String} "
                "  AND namespace = {ns:String} "
                "  AND adapter_name = {adapter:String} "
                "  AND confidence < {conf:Float32}",
                params=params,
            )
        if tm_count > 0:
            await ch.execute(
                "ALTER TABLE loom.entity_triple_memories "
                "DELETE WHERE org = {org:String} "
                "  AND namespace = {ns:String} "
                "  AND adapter_name = {adapter:String} "
                "  AND confidence < {conf:Float32}",
                params=params,
            )
        # A mutation is no INSERT, so the client's graph-write mark does not see it; without
        # the mark a walk remembered before the delete keeps serving the expired triples.
        from server.memory.app import graph_write_marks as _graph_marks

        _graph_marks.note_write(input.org, input.namespace)

    return FactsExpireByAdapterOutput(
        expired_triples=t_count,
        expired_triple_memories=tm_count,
    )
