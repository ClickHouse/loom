"""A namespace admin's contract fields of `knowledge.source.update` and
`knowledge.source.worker_assign` (docs/architecture/source-contract.md#the-admins-choice):
`modes`, the rung each data set is read at; `lag_bounds`, each clock's bound; `terms`; and
`deletion_lag_action`, what reads do past the deletion bound. Each is checked against the
source's declared contract and the words it is proven to keep (`contract_choice`), and the
terms' note is linted as a card's text is, then written as columns of the source's card by
the one card write (`catalog_admin.write_changes`), beside any other card field of the
call. A refusal answers 422 and writes nothing. Nothing here writes."""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, Final

from pydantic_core import to_jsonable_python

from server.core.errors import BadConfigError
from server.knowledge.api.models_contract import change_of
from server.knowledge.app import contract_view
from server.knowledge.domain import contract_choice, kinds, rolling
from server.knowledge.domain import sources as domain
from server.settings import settings

if TYPE_CHECKING:
    from server.knowledge.app.catalog_admin import CardContext

CONTRACT_FIELDS: Final = ("modes", "lag_bounds", "terms", "deletion_lag_action")


def changes(ctx: CardContext, sent: Mapping[str, Any]) -> dict[str, Any]:
    """The contract columns of `ctx.src`'s card after `sent`, from `ctx.stored` and the
    sync state `ctx.detail` read under the sources lease; {} when nothing changes. A
    terms note a card's lint refuses raises its 422 (`catalog_admin.check_note`), and a
    change the contract does not allow 422 BAD_CONFIG with the refusal's reason and what
    it names (`contract_choice.validate_change`). A rolling Drive source refuses a rung
    for a data set (reason `rolling_days`): its window is its mode."""
    from server.knowledge.app import catalog_admin  # it imports this module

    src = ctx.src
    assert src is not None  # a repository set's card takes text fields alone (`_place_card`)
    if (terms := sent.get("terms")) is not None:
        catalog_admin.check_note(terms.note)
    modes = sent.get("modes") or {}
    if any(choice is not None for choice in modes.values()) and rolling.rung_of(src) is not None:
        # A connected or crawl source takes no kind options: its window is the default.
        takes = kinds.takes_options(src.kind, src.credential_mode)
        how = ": set kind_options.rolling_days" if takes else ""
        raise BadConfigError(
            f"a Drive source's mode is its rolling_days{how}", reason="rolling_days"
        )
    stored = contract_choice.card_contract(ctx.stored)
    try:
        new = contract_choice.validate_change(
            change_of(
                sent.get("modes"),
                sent.get("lag_bounds"),
                sent.get("terms"),
                sent.get("deletion_lag_action"),
            ),
            contract=contract_view.contract_of(src, ctx.detail),
            stored=stored,
            deletion_max_s=int(settings.knowledge_source_deletion_lag_max_seconds),
            assigned=domain.is_assigned(src),
            kind=src.kind,
            always_withhold=domain.always_withholds(src),
            **contract_view.mode_flags(src),
        )
    except contract_choice.ChoiceRefused as e:
        raise BadConfigError(str(e), reason=e.reason, **e.extra) from None
    return contract_choice.columns_of(new, stored)


def audited(sent: Mapping[str, Any]) -> dict[str, Any]:
    """The contract values a call sent, as JSON: admin settings the audit row names. The
    terms' note is text, kept on the card as a description is, so the row names only
    whether one was sent."""
    out = {f: to_jsonable_python(sent[f]) for f in CONTRACT_FIELDS if sent.get(f) is not None}
    if "terms" in out:
        out["terms"] = {**out["terms"], "note": bool(out["terms"].get("note"))}
    return out
