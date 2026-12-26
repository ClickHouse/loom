"""The entity catalogues live sources declare (docs/features/knowledge.md#entity-catalogues):
the approved declarations the catalogue worker runs, the checks a spec's declarations and
an entity kind's live binding pass before they are stored, the check that keeps a spec
from giving a bound operation an audience, each catalogue's state as a
`live.source.list` row shows it, and the columns a catalogue fills its records from,
which a read of a record is masked by.

A catalogue is part of its spec, so it runs only once `live.source.approve` approved the
spec's digest; a pending spec's catalogues never run. A namespace admin confirms a
partition the removal guard holds through `live.catalogue.confirm`.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence
from typing import Final

from server.core import ch
from server.core.errors import NotFoundError
from server.core.listed_names import quoted_name
from server.core.logging_config import request_id_var
from server.knowledge.domain.catalogue_declaration import (
    CatalogueColumns,
    CatalogueDeclaration,
    readable,
)
from server.knowledge.domain.entity_catalog import (
    ERROR_TEXT,
    CatalogState,
    CatalogueRef,
    Declarations,
    HeldPartition,
    Problem,
    catalogue_key,
    catalogue_of,
    split_key,
    validate_declaration,
)
from server.live.api.models_catalogues import (
    HeldView,
    LiveCatalogueConfirmInput,
    LiveCatalogueConfirmOutput,
    LiveCataloguePartition,
    LiveCatalogueState,
)
from server.live.app import registrations
from server.live.domain import spec
from server.live.domain.model import SourceRow, Spec, op_mode
from server.live.store import specs as spec_store
from server.memory.app.provenance import writer_actor
from server.memory.domain.entity_kinds import EntitySpec, LiveBinding


async def declarations() -> Declarations:
    """Every catalogue the approved spec of each live source declares, across the
    deployment, from one read; not `complete` when the read was cut or held a declaration
    this build cannot read, so its absences prove nothing."""
    found, complete = await spec_store.approved_catalogues(ch=ch.get_client())
    refs: list[CatalogueRef] = []
    for a in found:
        decls, whole = readable(a.catalogues)
        complete = complete and whole
        refs += [CatalogueRef(a.org, a.namespace, a.source_name, a.spec_digest, d) for d in decls]
    return Declarations(refs, complete)


async def still_approved(ref: CatalogueRef) -> bool:
    """Whether the spec `ref` was declared by is still its live source's approved one, read
    past this process's cache, which then serves the run's own read of the operation: an
    approval since, which may drop the catalogue or change its operation, withdraws the
    consent the run was read under."""
    reg = await registrations.head(ref.org, ref.namespace, ref.source_name, fresh=True)
    return reg is not None and reg.active_spec == ref.spec_digest


async def record_columns(org: str, namespace: str, origin: str) -> CatalogueColumns | None:
    """The columns the catalogue that owns records as `origin` in `namespace` fills them
    from, as its live source's approved spec declares it now, from the registration
    caches; None when `origin` is no catalogue's, or that spec declares no such
    catalogue this build can read. A store error raises."""
    named = catalogue_of(origin)
    if named is None:
        return None
    source, operation = named
    reg = await registrations.head(org, namespace, source)
    active = await registrations.active_spec(reg) if reg is not None else None
    if active is None:
        return None
    decls, _ = readable(active.header.get(spec.CATALOGUES, ()))
    return next((d.columns for d in decls if d.operation == operation), None)


async def entity_kinds(org: str, namespace: str) -> Mapping[str, EntitySpec]:
    """The namespace's entity kinds a spec is checked against, read past this process's
    cache, so a kind or a binding another replica registered a moment ago is known."""
    # Imported here: the identity app reads this module to check a kind's live binding.
    from server.identity.app.namespace_ontology import load_entity_kinds

    return await load_entity_kinds(org, namespace, fresh=True)


def problems(
    kinds: Mapping[str, EntitySpec],
    states: Mapping[str, CatalogState],
    namespace: str,
    head: SourceRow,
    parsed: Spec,
) -> list[Problem]:
    """Every problem of the catalogues `parsed` declares, for the live source `head` in
    `namespace`: checked against the spec's own operations, each with the credential mode
    it runs under (`op_mode`), the namespace's entity kinds (`entity_kinds`) and the kind
    each catalogue's records are of, from the namespace's catalogue states `states`
    (`namespace_states`)."""
    found: list[Problem] = []
    for decl in spec.declarations(parsed):
        op = parsed.operations.get(decl.operation)
        found += validate_declaration(
            decl,
            kinds.get(decl.entity_kind),
            op,
            op_mode(op, head),
            namespace,
            states.get(catalogue_key(head.source_name, decl.operation)),
        )
    return found


# The parameter types a record's key, a string, binds as (`spec.bind`).
_KEY_TYPES: Final = frozenset({"string", "enum"})


async def binding_problem(org: str, namespace: str, kind: str, binding: LiveBinding) -> str | None:
    """Why the entity kind `kind` of `namespace` cannot bind to `binding`'s operation; None
    when it can: the live source is in the namespace, its approved spec has the operation,
    which has no audience, takes the key parameter as a string and needs no other. Every
    reader of a record is handed its kind's binding."""
    reg = await registrations.head(org, namespace, binding.registration, fresh=True)
    if reg is None:
        return (
            f"entity kind {kind}: live binding names registration {binding.registration}, "
            f"which namespace {quoted_name(namespace)} does not hold"
        )
    active = await registrations.active_spec(reg)
    op = active.operations.get(binding.operation) if active is not None else None
    if op is None:
        return (
            f"entity kind {kind}: registration {binding.registration} has no approved "
            f"operation {binding.operation}"
        )
    if op.audience:
        return (
            f"entity kind {kind}: operation {binding.operation} has an audience; every reader "
            "of the kind's records is handed its live binding"
        )
    key = next((p for p in op.params if p.name == binding.key_param), None)
    if key is None:
        return (
            f"entity kind {kind}: operation {binding.operation} takes no parameter "
            f"{binding.key_param}"
        )
    if key.type not in _KEY_TYPES:
        return (
            f"entity kind {kind}: operation {binding.operation} takes {key.name} as "
            f"{key.type}; a record's key is a string"
        )
    if any(p.required and p.name != binding.key_param for p in op.params):
        return (
            f"entity kind {kind}: operation {binding.operation} has parameters with no "
            f"default other than {binding.key_param}"
        )
    return None


def has_audience(parsed: Spec) -> bool:
    """Whether an operation of `parsed` has an audience: only such a spec can hide an
    operation a kind binds to from a reader of the kind's records (`bound_audiences`)."""
    return any(op.audience for op in parsed.operations.values())


def bound_audiences(kinds: Mapping[str, EntitySpec], source_name: str, parsed: Spec) -> list[str]:
    """Why `parsed` cannot be the spec of the live source `source_name`: a sentence for each
    operation one of the namespace's entity kinds `kinds` (`entity_kinds`) binds to
    (`EntitySpec.live`) that `parsed` gives an audience, since every reader of the kind's
    records is handed the binding."""
    held = {op_id for op_id, op in parsed.operations.items() if op.audience}
    return [
        f"entity kind {name} binds to operation {b.operation}, which has an audience here; "
        "every reader of the kind's records is handed the binding, so drop the audience or "
        "the kind's live binding first"
        for name, k in sorted(kinds.items())
        if (b := k.live) is not None and b.registration == source_name and b.operation in held
    ]


def _card(
    operation: str,
    entity_kind: str,
    state: CatalogState | None,
    decl: CatalogueDeclaration | None,
    *,
    approved: bool,
    admin: bool,
) -> LiveCatalogueState:
    """One catalogue's card: a declared one with no state row waits for approval or its
    first run; the rest of the detail is a namespace admin's alone."""
    if state is None:
        shown = "first_run" if approved else "awaiting_approval"
        state = CatalogState(state=shown, entity_kind=entity_kind)
    card = LiveCatalogueState(
        operation=operation,
        entity_kind=entity_kind or state.entity_kind,
        state=state.state,
        rows=state.rows,
        last_accepted_at=state.last_accepted_at,
        last_run_at=state.last_run_at,
        failures=state.failures,
    )
    if not admin:
        return card
    return card.model_copy(
        update={
            "partitions": [
                LiveCataloguePartition(
                    name=name,
                    rows=p.rows,
                    accepted_at=p.accepted_at,
                    held=_held_view(state.held.get(name), p.baseline),
                )
                for name, p in sorted(state.partitions.items())
            ],
            "last_error": state.last_error,
            "last_error_text": ERROR_TEXT.get(state.last_error, ""),
            "dropped": dict(state.dropped),
            "columns": decl.columns if decl is not None else None,
            "partition_column": (decl.partition_column or "") if decl is not None else "",
        }
    )


def _held_view(h: HeldPartition | None, baseline: int) -> HeldView | None:
    if h is None:
        return None
    return HeldView(
        accepted=baseline,
        proposed=h.proposed,
        first_held_at=h.first_held_at,
        agreeing_runs=h.agreeing_runs,
    )


def card_states(
    states: Mapping[str, CatalogState],
    declared: Mapping[str, tuple[Sequence[CatalogueDeclaration], bool]],
    *,
    admin: bool,
) -> dict[str, list[LiveCatalogueState]]:
    """source name -> the cards of its catalogues: each one its spec declares
    (`declared`: the declarations and whether that spec is approved), then each one with
    a state row the spec no longer declares, from `states`, the namespace's state rows by
    `<source_name>:<operation>`."""
    # source name -> operation -> state
    by_source: dict[str, dict[str, CatalogState]] = defaultdict(dict)
    for key, state in states.items():
        source, operation = split_key(key)
        by_source[source][operation] = state
    out: dict[str, list[LiveCatalogueState]] = {}
    for source, (decls, approved) in declared.items():
        kept = by_source.get(source, {})
        cards = [
            _card(
                d.operation, d.entity_kind, kept.get(d.operation), d, approved=approved, admin=admin
            )
            for d in decls
        ]
        named = {d.operation for d in decls}
        cards += [
            _card(operation, "", state, None, approved=approved, admin=admin)
            for operation, state in sorted(kept.items())
            if operation not in named
        ]
        out[source] = cards
    return out


async def namespace_states(org: str, namespace: str) -> dict[str, CatalogState]:
    """The namespace's catalogue states by `<source_name>:<operation>`, from one read."""
    # Imported here: the live plane loads no knowledge app module at import time.
    from server.knowledge.app import entity_catalog

    return await entity_catalog.namespace_states(org, namespace)


async def handle_live_catalogue_confirm(
    input: LiveCatalogueConfirmInput,
) -> LiveCatalogueConfirmOutput:
    """A namespace admin's dry run, or confirmation, of a held catalogue partition: the
    live source must hold an approved spec that declares the catalogue
    (`entity_catalog.confirm` says the rest)."""
    # Imported here: the live plane loads no knowledge app module at import time.
    from server.knowledge.app import entity_catalog

    org, ns, name, operation = input.org, input.namespace, input.source_name, input.operation
    reg = await registrations.head(org, ns, name, fresh=True)
    if reg is None:
        raise NotFoundError(f"no live source named {quoted_name(name)} in {quoted_name(ns)}")
    active = await registrations.active_spec(reg)
    if active is None or all(d.operation != operation for d in spec.declarations(active)):
        raise NotFoundError(
            f"live source {quoted_name(name)} declares no catalogue {quoted_name(operation)}"
        )
    answer = await entity_catalog.confirm(
        org,
        ns,
        name,
        operation,
        input.partition,
        preview_sha256=input.preview_sha256,
        actor=writer_actor(),
        request_id=request_id_var.get() or "",
    )
    plan = answer.plan
    return LiveCatalogueConfirmOutput(
        source_name=name,
        operation=operation,
        partition=input.partition,
        accepted_rows=plan.accepted_rows,
        proposed_rows=plan.proposed_rows,
        would_retire=plan.would_retire,
        preview_sha256=plan.preview_sha256,
        confirmed=answer.confirmed,
        refresh_requested=answer.confirmed,
    )
