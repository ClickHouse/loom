"""The permission path an add of a source holding its own credential names, for a kind
that states the paths it offers (`KindSpec.permission_paths`): collection-wide reading
with the acknowledgement of what the source exposes, or another `access` it offers. An
add that names none is refused before its probe, naming the offers a dry run of it
answers. A dry run is never refused, since it answers the hash the acknowledgement sends,
and an update is not checked, since it takes no `access` and an acknowledgement it sends
names its path."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Final

from server.core.errors import ValidationError
from server.knowledge.app import conformance
from server.knowledge.app.collection_wide_ack import add_paths, wire_paths
from server.knowledge.domain import kinds
from server.knowledge.domain.kinds import PathOffer
from server.knowledge.domain.sources import (
    MIRRORED_ACCESS,
    NAMESPACE_ACCESS,
    OBSERVED_ACCESS,
    KnowledgeSource,
)

PERMISSION_PATH_MISSING: Final = "permission_path_missing"

# How the refusal names each offer it lists.
_NAMED: Final[Mapping[str, str]] = {
    NAMESPACE_ACCESS: (
        "acknowledge collection-wide reading (collection_wide_ack with the dry run's ack_hash)"
    ),
    OBSERVED_ACCESS: "register it observed (access: observed)",
    MIRRORED_ACCESS: "read it per item (access: mirrored)",
}
# Why observed access is not among the offers: the kind's release does not prove that it
# lists per person, or this replica serves no per-item path or an older build still runs.
_UNPROVEN: Final = (
    "Observed is not offered: the {kind} kind has not proved person listing in this release."
)
_UNSERVED: Final = (
    "Observed is offered once this deployment serves per-item paths and every Loom process "
    "runs this build."
)


def missing_text(kind: str, offers: Sequence[PathOffer]) -> str:
    """The refusal of an add of `kind` that names none of `offers`: each offer as the call
    names it, then, when observed access is not among them, why."""
    named = " or ".join(_NAMED[o.access] for o in offers)
    text = f"A shared {kind} source needs a permission path: {named}."
    if all(o.access != OBSERVED_ACCESS for o in offers):
        proven = conformance.kind_person_listing(kind).proven
        text += " " + (_UNSERVED if proven else _UNPROVEN.format(kind=kind))
    return text


async def require_path(
    src: KnowledgeSource, *, access: str | None, collection_wide_ack: str | None
) -> None:
    """422 `permission_path_missing` for an add of `src` whose kind states the paths it
    offers when the call names none: it sends no `collection_wide_ack`, and its `access`,
    left out or `namespace`, asks for collection-wide reading, which no offer takes without
    the acknowledgement. Any other `access` names its own path, which its own checks take
    or refuse. The detail's `paths` are the offers a dry run of the add answers
    (`collection_wide_ack.add_paths`); none, as for a connected source, refuses nothing."""
    spec = kinds.spec(src.kind)
    if spec is None or spec.permission_paths is None or collection_wide_ack is not None:
        return
    if (access or NAMESPACE_ACCESS) != NAMESPACE_ACCESS:
        return
    offers = await add_paths(src)
    if not offers or any(o.access == NAMESPACE_ACCESS and not o.needs_ack for o in offers):
        return
    raise ValidationError(
        missing_text(src.kind, offers),
        reason=PERMISSION_PATH_MISSING,
        paths=[p.model_dump() for p in wire_paths(offers)],
    )
