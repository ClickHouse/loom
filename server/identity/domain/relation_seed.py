"""The relations every namespace starts from. A namespace copies one by registering its
name with relation fields, and hides it with `namespace.set_inherited_ontology`; it never
retires one, and a registered one stays a seed relation (`ontology_layers`). Each passes
the validator a registration does (`tests/unit/test_relation_seed.py`). `related_to` and
`backports` are the spellings tracker rows store, so those rows read under `references`
and `backport_of`.

The decision relations (those `reserved`, `relations.is_reserved`) are Loom's own: only
decision lineage writes them (`item_links_write.assert_lineage_links`), a namespace can
neither copy nor hide them for links, and their decision end is `addresses.DECISION_END`,
which the identity plane cannot import (`tests/unit/test_relation_seed.py` holds the two
equal)."""

from __future__ import annotations

from typing import Final

from server.identity.domain.relations import AttributeDef, RelationDef

_ITEM = ("item",)
_DECISION = ("item:decision",)

SEED: Final[tuple[RelationDef, ...]] = (
    RelationDef(
        "references",
        inverse="referenced_by",
        from_types=_ITEM,
        aliases=("related_to",),
        origin="seed",
        description="The item names or cites the other item or entity.",
    ),
    RelationDef(
        "duplicate_of",
        inverse="duplicated_by",
        from_types=_ITEM,
        to_types=_ITEM,
        origin="seed",
        description="The item repeats the other item, which is the one kept.",
    ),
    RelationDef(
        "parent_of",
        inverse="child_of",
        from_types=_ITEM,
        to_types=_ITEM,
        origin="seed",
        description="The item contains the other item as a part.",
    ),
    RelationDef(
        "blocks",
        inverse="blocked_by",
        from_types=_ITEM,
        to_types=_ITEM,
        origin="seed",
        description="The other item cannot finish before this one.",
    ),
    RelationDef(
        "fixes",
        inverse="fixed_by",
        from_types=_ITEM,
        to_types=_ITEM,
        origin="seed",
        description="The item, such as a change, resolves the other item, such as an issue.",
    ),
    RelationDef(
        "reverts",
        inverse="reverted_by",
        from_types=_ITEM,
        to_types=_ITEM,
        origin="seed",
        description="The item undoes the other item.",
    ),
    RelationDef(
        "backport_of",
        inverse="backported_as",
        from_types=_ITEM,
        to_types=_ITEM,
        aliases=("backports",),
        origin="seed",
        description="The item carries the other item's change to an older line.",
    ),
    RelationDef(
        "caused_by",
        inverse="causes",
        origin="seed",
        description="The item or entity happened because of the other one.",
    ),
    RelationDef(
        "mentions",
        inverse="mentioned_by",
        authority_class="lead",
        from_types=_ITEM,
        to_types=("item", "entity"),
        origin="seed",
        description="The item's text names the other item or entity in passing.",
    ),
    RelationDef(
        "member_of",
        inverse="has_member",
        # A board's status, and each declared field's value keyed by the field's id.
        attributes=(AttributeDef("status", "keyword"), AttributeDef("field.*", "keyword")),
        origin="seed",
        description="The item or entity belongs to the other one, such as a team or a set.",
    ),
    RelationDef(
        "moved_to",
        inverse="moved_from",
        from_types=_ITEM,
        to_types=_ITEM,
        origin="seed",
        description="The item now lives at the other item's address.",
    ),
    RelationDef(
        "continues",
        inverse="continued_by",
        from_types=_ITEM,
        to_types=_ITEM,
        origin="seed",
        description="The item goes on from the other item, the part of one thread before it.",
    ),
    RelationDef(
        "decided_in",
        inverse="decided_from",
        direction=("item", "item:decision"),
        authority_class="strong",
        from_types=_ITEM,
        to_types=_DECISION,
        origin="seed",
        reserved=True,
        description="A source item in which the decision was stated (decision lineage).",
    ),
    RelationDef(
        "supersedes",
        inverse="superseded_by",
        authority_class="strong",
        from_types=_DECISION,
        to_types=_DECISION,
        origin="seed",
        reserved=True,
        description="A version of a decision that replaced an earlier version.",
    ),
    RelationDef(
        "restates",
        inverse="restated_by",
        authority_class="strong",
        from_types=_DECISION,
        to_types=_DECISION,
        origin="seed",
        reserved=True,
        description="A decision in another scope that states an earlier-said decision again.",
    ),
    RelationDef(
        "revises",
        inverse="revised_by",
        authority_class="strong",
        from_types=_DECISION,
        to_types=_DECISION,
        origin="seed",
        reserved=True,
        description="A decision in another scope that changes an earlier-said decision.",
    ),
)
