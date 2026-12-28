"""The reads of field-class masking (`server.knowledge.app.field_masking`): an org's
declared classes, from its sources' facet rules, and the facet values the items a read
serves hold under a hidden field. Both decide what a reader sees, so each is a decision
read (`ch.decision_reads`)."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Final, NamedTuple

from server.core import ch_params
from server.core.ch import decision_reads, query_step_tag, query_tag, sequential_reads
from server.core.field_classes import Declaration, facet_origin
from server.core.repo_base import _CHClient, _default_client
from server.knowledge.domain.item_links import FACET_ITEMS_TABLE
from server.knowledge.domain.source_profile import FACET_KIND
from server.knowledge.store.source_rules import TABLE as RULES

# not a setting: far above the facet rules of every source of an org; past it the read
# refuses, since a partial list of declarations would unmask values
DECLARATIONS_MAX: Final = 100_000

_DECLARATIONS: Final = (
    "SELECT namespace, source_name, JSONExtractString(value, 'id') AS facet_id, "
    "JSONExtractString(value, 'field') AS name, JSONExtractString(value, 'field_class') AS cls "
    f"FROM {RULES} FINAL "
    "WHERE org = {org:String} AND kind = {kind:String} AND state = 'active' "
    "AND JSONExtractString(value, 'field_class') != '' "
    "LIMIT {lim:UInt32}"
)
# Every value an item held under a hidden field at any revision, so a read of an older
# revision masks it too. `item_values` adds the terms of its two lists and the limit.
_ITEM_VALUES: Final = (
    "SELECT DISTINCT namespace, source_uri, field, value, toString(value_type) AS value_type "
    f"FROM {FACET_ITEMS_TABLE} "
    "WHERE org = {org:String} "
)
_PAIR: Final = "Tuple(String, String)"


class DeclarationsCapped(Exception):
    """The org declares more classed fields than one read takes."""


class ItemValue(NamedTuple):
    """One value an item holds under a hidden field."""

    namespace: str
    source_uri: str
    field: str
    value: str
    value_type: str


async def declarations(org: str, *, ch: _CHClient | None = None) -> list[Declaration]:
    """Every active facet rule of `org` that names a class, in the namespace its source is
    registered in. More than DECLARATIONS_MAX raises DeclarationsCapped."""
    with (
        query_step_tag("knowledge.field_classes.declarations"),
        sequential_reads(),
        decision_reads(),
    ):
        rows = await (ch or _default_client()).query_all(
            _DECLARATIONS, params={"org": org, "kind": FACET_KIND, "lim": DECLARATIONS_MAX + 1}
        )
    if len(rows) > DECLARATIONS_MAX:
        raise DeclarationsCapped
    return [
        Declaration(
            str(r["namespace"]),
            str(r["name"]),
            str(r["cls"]),
            facet_origin(str(r["source_name"]), str(r["facet_id"])),
        )
        for r in rows
    ]


async def item_values(
    org: str,
    items: Sequence[tuple[str, str]],
    pairs: Sequence[tuple[str, str]],
    *,
    limit: int,
    ch: _CHClient | None = None,
) -> list[ItemValue]:
    """The distinct values `items` (storage namespace, address) hold under the hidden
    (storage namespace, field) `pairs`, removed ones too, at most `limit`: one read keyed
    by item. One statement, so one limit bounds every row: each list is bound in as many
    parameters as it needs, each within one form field (`ch_params.one_of`), and a list
    that fits one field in one."""
    held, bound = ch_params.one_of("(namespace, source_uri)", list(items), "items", of=_PAIR)
    hidden, more = ch_params.one_of("(namespace, field)", list(pairs), "pairs", of=_PAIR)
    with query_tag("knowledge.field_classes.item_values"), decision_reads():
        rows = await (ch or _default_client()).query_all(
            f"{_ITEM_VALUES}AND {held} AND {hidden} LIMIT {{lim:UInt32}}",
            params={"org": org, **bound, **more, "lim": limit},
        )
    return [
        ItemValue(
            str(r["namespace"]),
            str(r["source_uri"]),
            str(r["field"]),
            str(r["value"]),
            str(r["value_type"]),
        )
        for r in rows
    ]
