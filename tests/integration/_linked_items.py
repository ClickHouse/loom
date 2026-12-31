"""A small world of documents and links for the cases of a search's `expand.links`,
written against a running server and its ClickHouse.

`pub` holds `p`, whose text alone carries `word`, and `q`; `restricted` holds `r` and `s`.
`p` links to `q` and to `r`, and `s` states a link from `q` to `p`: a reader of `pub`
alone may read the first link only, one that also reads `restricted` all three. The
documents are written through `knowledge.add`, the link rows through the store's builder
in one insert (`insert_links`; `item_link_ends` gets its rows through its view).
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

import httpx

from tests.integration._resources import unique_org


@dataclass(frozen=True)
class LinkedWorld:
    org: str
    pub: str
    restricted: str
    # The word only `p`'s text holds.
    word: str
    p: str
    q: str
    r: str
    s: str

    def reader(self, mint: Callable[..., str], *namespaces: str) -> str:
        """A viewer's token for `namespaces`."""
        subject = f"reader-{'-'.join(namespaces)}@example.com"
        return mint(org=self.org, namespaces=list(namespaces), roles=["viewer"], subject=subject)


def post(base: str, token: str, op: str, body: dict[str, Any]) -> dict[str, Any]:
    r = httpx.post(
        f"{base}/v1/{op}",
        json=body,
        headers={"Authorization": f"Bearer {token}"},
        timeout=120.0,
    )
    assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:600]}"
    return dict(r.json())


def insert_links(ch_client: Any, org: str, links: Sequence[tuple[str, str, str, str]]) -> None:
    """Write each `(namespace, owner, from, to)`: the item `owner` stored in `namespace`
    states a strong `references` link from `from` to `to`, in one insert."""
    from server.core.datetimes import naive_utc_now_ms
    from server.knowledge.domain.item_links import (
        Authority,
        Basis,
        ItemRef,
        LinkAssertion,
        Writer,
    )
    from server.knowledge.store.item_links import link_row

    writer = Writer(actor="human:ana", source_class="derived", user_id="ana")
    rows = [
        link_row(
            ItemRef(org, ns, owner, 1),
            LinkAssertion("references", a, b, Basis.DECLARED, Authority.STRONG, "field:refs"),
            writer,
            asserted_at=naive_utc_now_ms(),
            version=version,
        )
        for version, (ns, owner, a, b) in enumerate(links, start=1)
    ]
    ch_client.insert(
        "loom.item_links", [list(r.values()) for r in rows], column_names=list(rows[0])
    )


def linked_world(base: str, mint: Callable[..., str], ch_client: Any) -> LinkedWorld:
    org, tag = unique_org("linked-items"), uuid.uuid4().hex[:6]
    world = LinkedWorld(
        org=org,
        pub=f"pub-{tag}",
        restricted=f"restricted-{tag}",
        word=f"quillmark{tag}",
        p=f"docs/p-{tag}.md",
        q=f"docs/q-{tag}.md",
        r=f"docs/r-{tag}.md",
        s=f"docs/s-{tag}.md",
    )
    admin = mint(
        org=org,
        namespaces=["*"],
        roles=["org_admin", "admin", "writer"],
        subject="ana@example.com",
        is_service_account=False,
    )
    for ns, uri, text in (
        (world.pub, world.p, f"The {world.word} runbook rotates the signing key each quarter."),
        (world.pub, world.q, "The checklist names who approves a key rotation."),
        (world.restricted, world.r, "The review of the last rotation and what it missed."),
        (world.restricted, world.s, "The audit that ties the checklist to the runbook."),
    ):
        body = {"org": org, "namespace": ns, "source_uri": uri, "title": uri, "content": text}
        post(base, admin, "knowledge.add", body)
    insert_links(
        ch_client,
        org,
        [
            (world.pub, world.p, world.p, world.q),
            (world.pub, world.p, world.p, world.r),
            (world.restricted, world.s, world.q, world.p),
        ],
    )
    return world


def hit_of(results: list[dict[str, Any]], uri: str) -> dict[str, Any]:
    """The hit of `uri` among `results`."""
    found = [h for h in results if h.get("source_uri") == uri]
    assert found, (uri, [h.get("source_uri") for h in results])
    return found[0]


def linked_to(hit: dict[str, Any]) -> list[str]:
    """The addresses at the other end of a hit's linked items."""
    return [item["node"]["address"] for item in hit.get("linked", [])]
