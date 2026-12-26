"""Entity-type filters of the facts reads (docs/features/entity-graph.md#entity-type-filters).

A filter names a type by its name or an alias. It resolves in the namespace's ontology
snapshot (`TypeTree.resolve`) and admits the type and its subtypes (`TypeTree.expand`), with
no read. A read checks the label it serves, the vote of `entity_type_rows.entity_types`,
against that set, so a served row's type always lies in it. The labels a request reads to
filter are bounded by its `LabelBudget`; past it, a read serves the rows it labelled and
says the answer is cut, never a refusal and never an unfiltered row. A type the answer only
shows is read apart from the budget (`facts.served_types`).

An unanchored `facts.list` has no name to start from: it reads the entities the type rows
give the set (`entity_set`), up to `TYPE_SET_MAX`, and refuses a broader type.

A search reads several namespaces, each with its own tree: `resolve_each` resolves the type
in every one and skips a namespace where it names no accepted type (`search.type_check`).
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final

from server.core.background import gather_or_cancel
from server.core.ch import get_client, query_step_tag
from server.core.ch_errors import TOO_MANY_ROWS_CODE, error_code
from server.core.errors import BackendUnavailableError, ValidationError
from server.core.listed_names import quoted_name
from server.identity.domain.ontology_layers import OntologySnapshot
from server.identity.domain.type_tree import TypeTree
from server.memory.store import entity_type_rows
from server.observability import degradations

# Entities an unanchored type set may name in a namespace; a type covering more is refused
# (`entity_type_too_broad`), since its set would not bind as a filter a statement carries.
# not a setting: the product's bound on a set a statement binds
TYPE_SET_MAX: Final = 10_000
# The label budget of one request: vote reads, the stored names they bind (each entity's
# cluster names counted, a name once a read), and the names one read binds. A filtered
# facts.list reads at most three pages (`facts.REFILLS`), each labelled once.
# not a setting: the bound of the reads one filtered request adds
LABEL_READS_MAX: Final = 4
LABEL_NAMES_MAX: Final = 4_000  # not a setting: as LABEL_READS_MAX
LABEL_CHUNK: Final = 1_000
# The accepted types an `entity_type_unknown` or `entity_type_pending` refusal lists.
LISTED_TYPES: Final = 20
# A refusal's call that lists every accepted type.
_LISTING = 'namespace.list_ontology {kind: "entity_type"} lists them all'
# The waits the two refusals of an unread filter ask for.
# not a setting: the wait their text names, part of the wire answer
_RETRY_S: Final = 10


class OntologyUnread(BackendUnavailableError):
    """A filtered read's namespace vocabulary could not be read: nothing was filtered."""

    def __init__(self) -> None:
        super().__init__(
            "The namespace's vocabulary could not be read; nothing was filtered. Retry in 10 s.",
            reason="ontology_unread",
            retry_after_s=_RETRY_S,
        )


class EntityTypesUnread(BackendUnavailableError):
    """A filtered read's entity types could not be read: nothing was filtered."""

    def __init__(self) -> None:
        super().__init__(
            "Entity types could not be read; nothing was filtered. Retry in 10 s.",
            reason="entity_types_unread",
            retry_after_s=_RETRY_S,
        )


@dataclass(frozen=True, slots=True)
class TypeFilter:
    asked: str  # the accepted type the spelling names
    names: frozenset[str]  # it and its subtypes
    subtype_hint: str  # one subtype, the first by name, for the too-broad refusal; "" none

    def admits(self, label: str | None) -> bool:
        """Whether a served label lies in the set; an unlabelled end never does."""
        return label is not None and label in self.names


@dataclass(frozen=True, slots=True)
class SearchTypeFilter:
    """A search's type in each namespace it reads (`resolve_each`)."""

    filters: Mapping[str, TypeFilter]  # each namespace where it names an accepted type
    accepted: Mapping[str, frozenset[str]]  # those namespaces' accepted types, as the vote reads
    skipped: tuple[str, ...]  # the namespaces where it is unknown or pending: not searched


async def filter_snapshot(org: str, namespace: str) -> OntologySnapshot:
    """The namespace's ontology snapshot for a read with a type filter, which never answers
    unfiltered: one that cannot be read refuses the read (503 `ontology_unread`)."""
    from server.identity.app.namespace_ontology import load_snapshot

    try:
        return await load_snapshot(org, namespace)
    except Exception as e:
        raise OntologyUnread() from e


async def resolve_each(org: str, namespaces: Sequence[str], spelling: str) -> SearchTypeFilter:
    """`spelling` resolved in the snapshot of each of `namespaces`, read concurrently (503
    `ontology_unread` when one cannot be). A namespace where it names no accepted type is
    skipped; when it names one in none, the first namespace's refusal is raised (`resolve`),
    so a search led by its addressed namespace answers in that namespace's words."""
    snapshots = await gather_or_cancel(*(filter_snapshot(org, ns) for ns in namespaces))
    filters: dict[str, TypeFilter] = {}
    accepted: dict[str, frozenset[str]] = {}
    refusals: list[ValidationError] = []
    for ns, snap in zip(namespaces, snapshots, strict=True):
        try:
            filters[ns] = resolve(snap.types, ns, spelling)
        except ValidationError as e:
            refusals.append(e)
            continue
        accepted[ns] = frozenset(snap.types.accepted)
    if refusals and not filters:
        raise refusals[0]
    skipped = tuple(ns for ns in namespaces if ns not in filters)
    return SearchTypeFilter(filters, accepted, skipped)


def resolve(types: TypeTree, namespace: str, spelling: str) -> TypeFilter:
    """The filter `spelling` names in `types`, the namespace's tree; refuses (422) a
    spelling that names no accepted type: unknown, retired, hidden or claimed by two types
    (`entity_type_unknown`), or pending (`entity_type_pending`)."""
    found = types.resolve(spelling)
    if found.state == "accepted":
        names = types.expand(found.name)
        below = sorted(names - {found.name})
        return TypeFilter(found.name, names, below[0] if below else "")
    listed = _accepted_list(types)
    where = quoted_name(namespace)
    if found.state == "pending":
        text = f"{found.name} is pending in {where}; an admin accepts it before it can filter."
        if listed:
            text += f" Accepted types: {listed}; {_LISTING}."
        raise ValidationError(text, reason="entity_type_pending", entity_type=spelling)
    if listed:
        text = f"No entity type {spelling} in {where}. Accepted types: {listed}; {_LISTING}."
    else:
        text = (
            f"{where} has no accepted entity types; an admin adds them with "
            "namespace.register_ontology."
        )
    raise ValidationError(text, reason="entity_type_unknown", entity_type=spelling)


def _accepted_list(types: TypeTree) -> str:
    """The first `LISTED_TYPES` accepted types by name, "…" after them when more are."""
    names = sorted(types.accepted)
    shown = ", ".join(names[:LISTED_TYPES])
    return f"{shown}, …" if len(names) > LISTED_TYPES else shown


def too_broad(f: TypeFilter, namespace: str) -> ValidationError:
    """The refusal of an unanchored read whose type covers more than `TYPE_SET_MAX`
    entities, naming a subtype when the type has one."""
    where = quoted_name(namespace)
    text = f"{f.asked} covers more than {TYPE_SET_MAX:,} entities in {where}; add subject, "
    text += "object or entity"
    if f.subtype_hint:
        text += f", or name a subtype ({f.subtype_hint})"
    return ValidationError(text, reason="entity_type_too_broad", entity_type=f.asked)


def _set_unread(f: TypeFilter, namespace: str) -> ValidationError:
    """The refusal of an unanchored read whose type set passed its row cap: the read scans
    the namespace's type rows of every type, so a subtype would not fit either."""
    where = quoted_name(namespace)
    text = f"Could not read the entities of {f.asked} in {where} within the read's row "
    text += "cap; add subject, object or entity"
    return ValidationError(text, reason="entity_type_too_broad", entity_type=f.asked)


class LabelBudget:
    """The labels one filtered request reads, each name once: at most `LABEL_READS_MAX`
    vote reads of at most `LABEL_CHUNK` stored names, `LABEL_NAMES_MAX` in all, a name the
    clusters of a read's entities share counted once, as the read binds it. Once a read
    would pass a bound, or a vote passes its row cap (code 158), the budget is `exhausted`:
    the request serves the rows it labelled, says its answer is cut and records
    `entity_types_capped`. Any other failed vote refuses the request (503
    `entity_types_unread`)."""

    def __init__(
        self, ch: Any, *, org: str, namespace: str, accepted: Collection[str], op: str
    ) -> None:
        self._ch = ch
        self._org = org
        self._namespace = namespace
        self._accepted = tuple(accepted)
        self._op = op
        self._labels: dict[str, str] = {}
        self._asked: set[str] = set()
        self._reads = 0
        self._names = 0
        self.exhausted = False

    async def labels(self, clusters: Mapping[str, Sequence[str]]) -> Mapping[str, str]:
        """The label of each entity of `clusters` (entity -> the stored names of its
        cluster) that has one, among every label the request read; the entities not asked
        before are read, in order, while the budget lasts."""
        pending = {e: tuple(names) or (e,) for e, names in clusters.items() if e not in self._asked}
        while pending and not self.exhausted:
            chunk = self._next_chunk(pending)
            if not chunk:
                self._run_out()
                break
            await self._vote(chunk)
        return self._labels

    def held(self, names: Collection[str]) -> tuple[dict[str, str], list[str]]:
        """Of `names`, the labels the request's votes read, and the names no vote read."""
        labels = {n: self._labels[n] for n in names if n in self._labels}
        return labels, [n for n in names if n not in self._asked]

    def _next_chunk(self, pending: dict[str, tuple[str, ...]]) -> dict[str, tuple[str, ...]]:
        """The next read's entities, taken from `pending`: as many as `LABEL_CHUNK` distinct
        names hold (a larger cluster alone), within the names and reads left; none once
        either is spent. Every name of one cluster labelled each on its own reads the
        cluster's names once."""
        chunk: dict[str, tuple[str, ...]] = {}
        if self._reads >= LABEL_READS_MAX:
            return chunk
        bound: set[str] = set()
        for entity, names in list(pending.items()):
            size = len(bound) + sum(1 for n in names if n not in bound)
            if self._names + size > LABEL_NAMES_MAX:
                break
            if chunk and size > LABEL_CHUNK:
                break
            chunk[entity] = names
            bound.update(names)
            del pending[entity]
        return chunk

    async def _vote(self, chunk: dict[str, tuple[str, ...]]) -> None:
        self._reads += 1
        self._names += len({n for names in chunk.values() for n in names})
        try:
            with query_step_tag("facts.type_labels"):
                got = await entity_type_rows.entity_types(
                    self._ch,
                    org=self._org,
                    namespace=self._namespace,
                    entities=list(chunk),
                    accepted=self._accepted,
                    clusters=chunk,
                )
        except Exception as e:  # past its row cap the rows labelled are served; else refuse
            if error_code(e) != TOO_MANY_ROWS_CODE:
                raise EntityTypesUnread() from e
            self._run_out(e)
            return
        self._labels.update(got)
        self._asked.update(chunk)

    def _run_out(self, reason: object = "") -> None:
        self.exhausted = True
        degradations.partial(self._op, "entity_types_capped", reason)


async def entity_set(ch: Any, org: str, namespace: str, f: TypeFilter) -> frozenset[str] | None:
    """The stored names a type row of `namespace` gives a type of `f`; None when more than
    `TYPE_SET_MAX` are. Refuses (422 `entity_type_too_broad`) when the read passes its
    row cap, and (503 `entity_types_unread`) on any other failure."""
    sql, params = entity_type_rows.type_set_sql(org, {namespace: f.names}, most=TYPE_SET_MAX + 1)
    try:
        with query_step_tag("facts.type_set"):
            rows = await ch.query_all(sql, params=params)
    except Exception as e:  # every failure refuses, a row cap with its own cause
        if error_code(e) == TOO_MANY_ROWS_CODE:
            raise _set_unread(f, namespace) from e
        raise EntityTypesUnread() from e
    held = [str(e) for r in rows for e in r["entities"]]
    if len(held) > TYPE_SET_MAX:
        return None
    return frozenset(held)


async def type_counts(org: str, namespace: str, accepted: Collection[str]) -> dict[str, int] | None:
    """The entities of each of `accepted`, the namespace's accepted entity types
    (`entity_type_rows.type_counts_sql`, approximate), 0 for a type with none; None when
    the count fails."""
    if not accepted:
        return {}
    sql, params = entity_type_rows.type_counts_sql(org, namespace, accepted)
    try:
        with query_step_tag("ontology.type_counts"):
            rows = await get_client().query_all(sql, params=params)
    except Exception as e:  # noqa: BLE001 — a count labels the list's chips; the list answers without it
        degradations.partial("namespace.list_ontology", "type_counts_unread", e)
        return None
    found = {str(r["entity_type"]): int(r["n"]) for r in rows}
    return {name: found.get(name, 0) for name in sorted(accepted)}
