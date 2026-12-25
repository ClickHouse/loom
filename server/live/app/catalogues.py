"""The entity catalogues live sources declare (docs/features/knowledge.md#entity-catalogues):
the approved declarations the catalogue worker runs, the checks a spec's declarations and
an entity kind's live binding pass before they are stored, and each catalogue's state as a
`live.source.list` row shows it.

A catalogue is part of its spec, so it runs only once `live.source.approve` approved the
spec's digest; a pending spec's catalogues never run.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from pydantic import ValidationError as ShapeError

from server.core import ch
from server.knowledge.domain.catalogue_declaration import CatalogueDeclaration
from server.knowledge.domain.entity_catalog import (
    ERROR_TEXT,
    CatalogState,
    CatalogueRef,
    Declarations,
    Problem,
    validate_declaration,
)
from server.live.api.models_catalogues import LiveCataloguePartition, LiveCatalogueState
from server.live.app import registrations
from server.live.domain import spec
from server.live.domain.model import SourceRow, Spec
from server.live.store import specs as spec_store
from server.memory.domain.entity_kinds import LiveBinding


def readable(stored: Sequence[Mapping[str, Any]]) -> tuple[list[CatalogueDeclaration], bool]:
    """The declarations of a stored header this build can read, and whether that is all
    of them: a later build's declaration is left out."""
    out: list[CatalogueDeclaration] = []
    for raw in stored:
        try:
            out.append(CatalogueDeclaration.model_validate(raw))
        except ShapeError:
            continue
    return out, len(out) == len(stored)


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


async def problems(org: str, namespace: str, head: SourceRow, parsed: Spec) -> list[Problem]:
    """Every problem of the catalogues `parsed` declares, for the live source `head` in
    `namespace`: checked against the spec's own operations and the namespace's entity
    kinds."""
    # Imported here: the identity app reads this module to check a kind's live binding.
    from server.identity.app.namespace_ontology import load_entity_kinds

    kinds = await load_entity_kinds(org, namespace)
    return [
        p
        for decl in spec.declarations(parsed)
        for p in validate_declaration(
            decl,
            kinds.get(decl.entity_kind),
            parsed.operations.get(decl.operation),
            head.credential_mode,
            namespace,
        )
    ]


async def binding_problem(org: str, namespace: str, kind: str, binding: LiveBinding) -> str | None:
    """Why the entity kind `kind` of `namespace` cannot bind to `binding`'s operation; None
    when it can: the live source is in the namespace, its approved spec has the operation,
    which has no audience, takes the key parameter and needs no other. Every reader of a
    record is handed its kind's binding."""
    reg = await registrations.head(org, namespace, binding.registration, fresh=True)
    if reg is None:
        return (
            f"entity kind {kind}: live binding names registration {binding.registration}, "
            f"which namespace {namespace} does not hold"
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
    if all(p.name != binding.key_param for p in op.params):
        return (
            f"entity kind {kind}: operation {binding.operation} takes no parameter "
            f"{binding.key_param}"
        )
    if any(p.required and p.name != binding.key_param for p in op.params):
        return (
            f"entity kind {kind}: operation {binding.operation} has parameters with no "
            f"default other than {binding.key_param}"
        )
    return None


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
                LiveCataloguePartition(name=name, rows=p.rows, accepted_at=p.accepted_at)
                for name, p in sorted(state.partitions.items())
            ],
            "last_error": state.last_error,
            "last_error_text": ERROR_TEXT.get(state.last_error, ""),
            "dropped": dict(state.dropped),
            "columns": decl.columns if decl is not None else None,
            "partition_column": (decl.partition_column or "") if decl is not None else "",
        }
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
    out: dict[str, list[LiveCatalogueState]] = {}
    for source, (decls, approved) in declared.items():
        cards = [
            _card(
                d.operation,
                d.entity_kind,
                states.get(f"{source}:{d.operation}"),
                d,
                approved=approved,
                admin=admin,
            )
            for d in decls
        ]
        named = {d.operation for d in decls}
        prefix = f"{source}:"
        for key, state in sorted(states.items()):
            operation = key.removeprefix(prefix)
            if key.startswith(prefix) and operation not in named:
                cards.append(_card(operation, "", state, None, approved=approved, admin=admin))
        out[source] = cards
    return out


async def namespace_cards(
    org: str,
    namespace: str,
    declared: Mapping[str, tuple[Sequence[CatalogueDeclaration], bool]],
    *,
    admin: bool,
) -> dict[str, list[LiveCatalogueState]]:
    """`card_states` of a namespace's live sources, from one read of its state rows."""
    # Imported here: the live plane loads no knowledge app module at import time.
    from server.knowledge.app import entity_catalog

    states = await entity_catalog.namespace_states(org, namespace) if declared else {}
    return card_states(states, declared, admin=admin)
