"""Links stored as an item's derivation stores them, for the integration tests that read
them through a search: strong stated links through the store's builder, in one insert, so
the view writes both ends of each."""

from __future__ import annotations

import time
from typing import Any, NamedTuple

from server.core.datetimes import naive_utc_now_ms
from server.knowledge.domain.addresses import canonical
from server.knowledge.domain.item_links import (
    STATED_ASSERTER,
    Authority,
    Basis,
    ItemRef,
    LinkAssertion,
    Writer,
)
from server.knowledge.store.item_links import link_row


class Link(NamedTuple):
    """The item `owner` of `namespace` states `source -relation-> target`."""

    namespace: str
    owner: str
    source: str
    target: str
    relation: str = "fixes"


def write_links(ch_client: Any, org: str, *links: Link) -> None:
    """Store `links` in `org`, each strong and asserted now by its owner's text."""
    writer = Writer(actor="human:ana", source_class="derived", user_id="ana")
    rows = [
        link_row(
            ItemRef(org, link.namespace, link.owner, 1),
            LinkAssertion(
                link.relation,
                canonical(link.source),
                canonical(link.target),
                Basis.STATED,
                Authority.STRONG,
                STATED_ASSERTER,
            ),
            writer,
            asserted_at=naive_utc_now_ms(),
            version=time.time_ns(),
        )
        for link in links
    ]
    ch_client.insert(
        "loom.item_links",
        [list(r.values()) for r in rows],
        column_names=list(rows[0]),
        settings={"optimize_on_insert": 0},
    )
