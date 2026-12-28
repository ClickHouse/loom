"""A source's trust policy (docs/architecture/links.md#profiles-and-trust): which of its
items' links are strong. Every contributor builds the origin of a link with `origin_of`
and asks `decide`; the relation's authority class is settled once afterwards, by the link
writer's plan, so a `lead` relation stays a lead whatever the policy says. Pure: no I/O."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from server.knowledge.domain import source_fields
from server.knowledge.domain.item_links import Authority, DeriveInput
from server.knowledge.domain.source_profile import TrustEntry


@dataclass(frozen=True, slots=True)
class Origin:
    """Where a link comes from."""

    # The field rule id; `text` for a link stated in text; a later rule kind's id.
    rule: str
    # The metadata field; '' for a link stated in text.
    field: str
    # The owning item's canonical address.
    container: str
    # The item's author, case-folded; '' when unknown.
    author: str = ""


def origin_of(item: DeriveInput, *, rule: str, field: str, author: str | None = None) -> Origin:
    """The one builder of an origin: the item's own address as its container, and its
    stored author unless the contributor names one."""
    who = author if author is not None else str(item.metadata.get(source_fields.AUTHOR_KEY) or "")
    return Origin(rule=rule, field=field, container=item.owner_address, author=who.casefold())


def decide(policy: Sequence[TrustEntry], origin: Origin) -> tuple[Authority, str]:
    """(`strong`, the id of the first entry that matches `origin`), or (`lead`, '') when
    none does. An entry matches when every field it sets does: `container` as a prefix of
    the owning item's address, `author` case-folded."""
    for e in policy:
        if (
            (e.rule is None or e.rule == origin.rule)
            and (e.field is None or e.field == origin.field)
            and (e.container is None or origin.container.startswith(e.container))
            and (e.author is None or e.author.casefold() == origin.author)
        ):
            return Authority.STRONG, e.id
    return Authority.LEAD, ""
