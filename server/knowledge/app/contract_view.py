"""A source's contract as every answer shows it
(docs/architecture/source-contract.md#the-contract-view): how each data set is read and
why, the words the source is proven to keep, its lag bounds, its terms, its credential
mode and what reads do past its deletion bound. `knowledge.source.list`, `.inspect`, a
contract change and the catalogue's card all answer it from this module, so none can
disagree with another.

Built from what each caller has already read: the source, its sync state and the contract
columns of its card. Only a namespace admin is shown the qualification report, the spec
digest it judged, why a word is unproven, whether a run lost a word (`requalify`) and a
qualification asked for that no turn ran yet.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Any

from server.auth import sharing
from server.knowledge.api.models_catalog import (
    ContractView,
    DataSetView,
    LagBoundsView,
    ModeView,
    QualificationView,
    RungView,
    TermsView,
    WordView,
)
from server.knowledge.app import conformance
from server.knowledge.domain import contract_choice, modes, rolling
from server.knowledge.domain.contract_choice import CardContract
from server.knowledge.domain.source_contract import Capabilities, Contract, QualificationReport
from server.knowledge.domain.sources import NAMESPACE_ACCESS, KnowledgeSource, always_withholds
from server.observability import degradations
from server.settings import settings


def mode_flags(src: KnowledgeSource) -> dict[str, bool]:
    """What a rung of `src` relies on beyond its words: `service_auth` on a team
    credential (any but a person's connection, outside a personal namespace) and
    `document_permissions` over items not read by every reader of the namespace."""
    return {
        "team_namespace": src.credential_mode != "connected"
        and not sharing.is_personal(src.namespace),
        "permissioned": src.access != NAMESPACE_ACCESS,
    }


def _read(
    src: KnowledgeSource, detail: Mapping[str, Any]
) -> tuple[Contract, QualificationReport | None]:
    """The source's declared contract over the deployment's lag bounds for it, and the
    stored report of its spec, from one read of the report."""
    # catalog_stats reaches the sources module, which imports this one through catalog_admin.
    from server.knowledge.app.catalog_stats import bounds_for

    caps, report = conformance.qualified(src, detail)
    return conformance.contract_for(src, detail, caps, bounds=bounds_for(src)), report


def contract_of(src: KnowledgeSource, detail: Mapping[str, Any]) -> Contract:
    """The source's declared contract over the deployment's lag bounds for it."""
    return _read(src, detail)[0]


def rung_view(rung: modes.Rung) -> RungView:
    return RungView(name=rung.name, days=rung.days, ttl_s=rung.ttl_s)


def rung_of(view: RungView) -> modes.Rung:
    return modes.Rung(view.name, days=view.days, ttl_s=view.ttl_s)


def mode_view(found: modes.Mode) -> ModeView:
    return ModeView(
        computed=rung_view(found.computed),
        capability_ceiling=rung_view(found.capability_ceiling),
        terms_ceiling=rung_view(found.terms_ceiling),
        admin_choice=rung_view(found.admin_choice) if found.admin_choice else None,
        missing=list(found.missing),
    )


def card_mode(contract: ContractView) -> ModeView:
    """The mode a card shows for the whole source: its lowest data set's, so a card never
    shows more than every data set is read at."""
    return min(
        (ds.mode for ds in contract.data_sets), key=lambda m: modes.rung_key(rung_of(m.computed))
    )


def word_views(caps: Capabilities) -> dict[str, WordView]:
    return {
        word: WordView(
            declared=state.declared,
            proven=state.proven,
            proven_at=state.proven_at,
            reason=state.reason,
        )
        for word, state in caps.words.items()
    }


def _note(note: str) -> str:
    """The terms' note as an answer shows it: '' when a refusing rule of a card's text
    catches it now, a link among them. A declared note was never linted on its way in."""
    from server.knowledge.app.catalog_admin import note_refusals  # it imports this module

    return "" if note_refusals(note) else note


def view(
    src: KnowledgeSource, detail: Mapping[str, Any], stored: CardContract, *, admin: bool
) -> ContractView:
    """The contract view of `src`, its sync state `detail` and its card's contract
    columns `stored`, for an admin of its namespace or, without `admin`, any reader. A
    cache's time to live is read cut to the permission bound in force. A rolling Drive
    source's choice is its window (`rolling.rung_of`), not the card's."""
    contract, report = _read(src, detail)
    terms = contract_choice.effective_terms(contract.terms, stored)
    window = rolling.rung_of(src)
    deletion_max = int(settings.knowledge_source_deletion_lag_max_seconds)
    bounds = contract_choice.effective_bounds(contract.lag_bounds, stored, deletion_max)
    flags = mode_flags(src)
    data_sets = []
    for ds in contract.data_sets:
        choice = window or stored.choice(ds.name)
        bounded = contract_choice.within_bound(choice, bounds.permissions_s)
        found = modes.mode(contract.capabilities, ds, terms, bounded, **flags)
        mode = mode_view(dataclasses.replace(found, admin_choice=choice))
        data_sets.append(DataSetView(name=ds.name, mode=mode))
    caps = contract.capabilities
    digest = caps.spec_digest if admin and contract.engine == "worker" else ""
    return ContractView(
        engine=contract.engine,
        spec_digest=digest,
        words=word_views(caps if admin else conformance.shown(caps)),
        lag_bounds=LagBoundsView(
            content_s=bounds.content_s,
            permissions_s=bounds.permissions_s,
            discoverability_s=bounds.discoverability_s,
            deletion_s=bounds.deletion_s,
        ),
        terms=TermsView(**contract_choice.terms_json(terms) | {"note": _note(terms.note)}),
        credential_mode=contract.credential_mode,
        data_sets=data_sets,
        deletion_lag_action="withhold" if always_withholds(src) else stored.deletion_lag_action,
        qualification=(
            QualificationView(
                stage=report.stage,
                api_version=report.api_version,
                ran_at=report.ran_at,
                requalify=conformance.requalify_of(detail, report.spec_digest) is not None,
            )
            if admin and report is not None
            else None
        ),
        qualify_requested_at=conformance.requested(detail, digest) if digest else None,
    )


async def views(
    srcs: Sequence[KnowledgeSource],
    details: Mapping[str, Mapping[str, Any]],
    contracts: Mapping[str, CardContract],
    *,
    admin: Callable[[], Awaitable[bool]],
    op: str,
) -> dict[str, ContractView]:
    """{name: contract view} of one namespace's sources, from their sync states by name
    (`details`, {} for a source whose state was not read) and their cards' contract
    columns by name as `catalog_admin.cards_of` read them, for an admin of the namespace
    or anyone else as `admin`, the caller's role check, answers; it runs only when there
    is a view to show. {} when the cards could not be read, which notes the answer
    partial: no source's view is guessed without its admin's choice."""
    if not srcs:
        return {}
    if not contracts:
        degradations.partial(op, "contract_unread")
        return {}
    shown = await admin()
    return {
        s.name: view(s, details.get(s.name, {}), contracts[s.name], admin=shown)
        for s in srcs
        if s.name in contracts
    }
