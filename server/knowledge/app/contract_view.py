"""A source's contract as every answer shows it (docs/architecture/source-contract.md#the-
contract-view): how each data set is read and why, the words the source is proven to
keep, its lag bounds, its terms and its credential mode. `knowledge.source.list`,
`.inspect`, a contract change and the catalogue's card all answer it from this module, so
none can disagree with another.

Built from what each caller has already read: the source, its sync state and the contract
columns of its card. Only a namespace admin is shown the qualification report and why a
word is unproven.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from server.auth import sharing
from server.knowledge.api.models_catalog import (
    ContractView,
    DataSetView,
    LagBoundsView,
    ModeView,
    QualificationView,
    RungView,
    SourceCardSummary,
    TermsView,
    WordView,
)
from server.knowledge.app import conformance
from server.knowledge.domain import contract_choice, modes
from server.knowledge.domain.contract_choice import CardContract
from server.knowledge.domain.source_contract import Capabilities, Contract
from server.knowledge.domain.sources import NAMESPACE_ACCESS, KnowledgeSource, is_worker_source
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


def contract_of(src: KnowledgeSource, detail: Mapping[str, Any]) -> Contract:
    """The source's declared contract over the deployment's lag bounds for it."""
    # catalog_stats reaches the sources module, which imports this one through catalog_admin.
    from server.knowledge.app.catalog_stats import bounds_for

    return conformance.contract_for(src, detail, bounds=bounds_for(src))


def rung_view(rung: modes.Rung) -> RungView:
    return RungView(name=rung.name, days=rung.days, ttl_s=rung.ttl_s)


def mode_view(found: modes.Mode) -> ModeView:
    return ModeView(
        computed=rung_view(found.computed),
        capability_ceiling=rung_view(found.capability_ceiling),
        terms_ceiling=rung_view(found.terms_ceiling),
        admin_choice=rung_view(found.admin_choice) if found.admin_choice else None,
        missing=list(found.missing),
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


def _qualification(src: KnowledgeSource, detail: Mapping[str, Any]) -> QualificationView | None:
    report = conformance.report_of(src, detail) if is_worker_source(src) else None
    if report is None:
        return None
    return QualificationView(
        stage=report.stage, api_version=report.api_version, ran_at=report.ran_at
    )


def view(
    src: KnowledgeSource, detail: Mapping[str, Any], stored: CardContract, *, admin: bool
) -> ContractView:
    """The contract view of `src`, its sync state `detail` and its card's contract
    columns `stored`, for an admin of its namespace or, without `admin`, any reader."""
    contract = contract_of(src, detail)
    terms = contract_choice.effective_terms(contract.terms, stored)
    flags = mode_flags(src)
    data_sets = [
        DataSetView(
            name=ds.name,
            mode=mode_view(
                modes.mode(contract.capabilities, ds, terms, stored.choice(ds.name), **flags)
            ),
        )
        for ds in contract.data_sets
    ]
    deletion_max = int(settings.knowledge_source_deletion_lag_max_seconds)
    bounds = contract_choice.effective_bounds(contract.lag_bounds, stored, deletion_max)
    shown = (
        contract.capabilities if admin else conformance.capabilities_for(src, detail, admin=False)
    )
    return ContractView(
        engine=contract.engine,
        spec_digest=contract.capabilities.spec_digest if contract.engine == "worker" else "",
        words=word_views(shown),
        lag_bounds=LagBoundsView(
            content_s=bounds.content_s,
            permissions_s=bounds.permissions_s,
            discoverability_s=bounds.discoverability_s,
            deletion_s=bounds.deletion_s,
        ),
        terms=TermsView(**contract_choice.terms_json(terms)),
        credential_mode=contract.credential_mode,
        data_sets=data_sets,
        qualification=_qualification(src, detail) if admin else None,
    )


def views(
    srcs: Sequence[KnowledgeSource],
    details: Mapping[str, Mapping[str, Any]],
    cards: Mapping[str, SourceCardSummary],
    *,
    admin: bool,
    op: str,
) -> dict[str, ContractView]:
    """{name: contract view} of one namespace's sources, from their sync states by name
    (`details`, {} for a source whose state was not read) and their cards by name as
    `catalog_admin.cards_of` answered them. {} when the cards could not be read, which
    notes the answer partial: no source's view is guessed without its admin's choice."""
    if srcs and not cards:
        degradations.partial(op, "contract_unread")
        return {}
    return {
        s.name: view(s, details.get(s.name, {}), cards[s.name].stored_contract, admin=admin)
        for s in srcs
        if s.name in cards
    }
