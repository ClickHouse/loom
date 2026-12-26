"""One org's documents and the links between them, for the integration tests of a links
read: documents written through the API, link rows inserted into `loom.item_links`
through the store's builder as the link writer stores them (the end table's view copies
them), and a reader of the namespaces a test names.

Every time in a row goes to the client aware: the client sends a naive one as the time
of the host it runs on, which need not be UTC."""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterable, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

from server.core.datetimes import naive_utc_now_ms
from server.knowledge.domain.item_links import (
    STATED_ASSERTER,
    Authority,
    Basis,
    ItemRef,
    LinkAssertion,
    Writer,
)
from server.knowledge.store.item_links import link_row
from tests.integration._resources import past_rate_limit_sync, unique_org

RELATION = "references"
# knowledge_links_hub_degree's default: a node with more visible links is a hub
HUB_DEGREE = 200
_BULK = 500  # the most entries one knowledge.bulk_add takes
_WRITER = Writer(actor="human:ana", source_class="derived", user_id="ana")


def _aware(row: dict[str, Any]) -> dict[str, Any]:
    return {
        k: v.replace(tzinfo=UTC) if isinstance(v, datetime) and v.tzinfo is None else v
        for k, v in row.items()
    }


def insert_links(ch: Any, rows: Sequence[dict[str, Any]]) -> None:
    """`rows`, built by `link_row`, into `loom.item_links` in one insert."""
    sent = [_aware(r) for r in rows]
    ch.insert(
        "loom.item_links",
        [list(r.values()) for r in sent],
        column_names=list(sent[0]),
        settings={"optimize_on_insert": 0},
    )


def notes(uris: Iterable[str]) -> list[dict[str, str]]:
    """A `knowledge.bulk_add` entry for a document at each of `uris`, titled by its
    address."""
    return [
        {"source_uri": u, "title": f"Item {u}", "content": "A note of the release."} for u in uris
    ]


def state_links(
    ch: Any,
    org: str,
    ns: str,
    pairs: Iterable[tuple[str, str]],
    *,
    after_version: int = 0,
    asserted_at: datetime | None = None,
    removed_at: datetime | None = None,
    authority: Authority = Authority.STRONG,
) -> int:
    """For each `(owner, target)` of `pairs`, the item at `owner` in `ns` of `org` states
    that it references `target`, asserted a minute ago unless `asserted_at` says when,
    retracted at `removed_at`: one insert, the links at the versions after
    `after_version`, the last of which it answers."""
    at = asserted_at or naive_utc_now_ms() - timedelta(minutes=1)
    rows = []
    for version, (owner, target) in enumerate(pairs, after_version + 1):
        a = LinkAssertion(RELATION, owner, target, Basis.STATED, authority, STATED_ASSERTER)
        item = ItemRef(org, ns, owner, 1)
        rows.append(
            link_row(item, a, _WRITER, asserted_at=at, version=version, removed_at=removed_at)
        )
    insert_links(ch, rows)
    return after_version + len(rows)


class LinkOrg:
    """A fresh org with two namespaces, `pub` and `restricted`, and a writer of each."""

    def __init__(self, url: str, mint: Callable[..., str], ch: Any, label: str) -> None:
        self.url, self.mint, self.ch = url, mint, ch
        self.org = unique_org(label)
        tag = uuid.uuid4().hex[:6]
        self.pub, self.restricted = f"pub-{tag}", f"restricted-{tag}"
        self.version = 0

    def post(self, token: str, op: str, **body: Any) -> httpx.Response:
        """`op`'s answer to `body` in this org, sent again past a rate limit."""
        return past_rate_limit_sync(
            lambda: httpx.post(
                f"{self.url}/v1/{op}",
                json={"org": self.org, **body},
                headers={"Authorization": f"Bearer {token}"},
                timeout=180.0,
            )
        )

    def docs(self, ns: str, uris: Sequence[str]) -> None:
        """A document at each of `uris` in `ns`, titled by its address, as content from
        outside Loom (`labels: []`). Each call writes under a token of its own: a write is a
        read of its namespace, which would refuse that declaration in the other one."""
        writer = self.mint(org=self.org, namespaces=[ns], roles=["writer"], subject="ana")
        for start in range(0, len(uris), _BULK):
            batch = notes(uris[start : start + _BULK])
            entries = [{**entry, "labels": []} for entry in batch]
            r = self.post(writer, "knowledge.bulk_add", namespace=ns, entries=entries)
            assert r.status_code == 200, r.text[:400]

    def links(
        self,
        ns: str,
        pairs: Iterable[tuple[str, str]],
        *,
        asserted_at: datetime | None = None,
        removed_at: datetime | None = None,
        authority: Authority = Authority.STRONG,
    ) -> None:
        """`state_links` in `ns` of this org, each link at a version no earlier link of
        the org took."""
        self.version = state_links(
            self.ch,
            self.org,
            ns,
            pairs,
            after_version=self.version,
            asserted_at=asserted_at,
            removed_at=removed_at,
            authority=authority,
        )

    def link(self, ns: str, owner: str, target: str, **kw: Any) -> None:
        self.links(ns, [(owner, target)], **kw)

    def reader(self, *namespaces: str) -> str:
        """A viewer of `namespaces` alone."""
        subject = "reader-" + "-".join(sorted(namespaces))
        return self.mint(
            org=self.org, namespaces=list(namespaces), roles=["viewer"], subject=subject
        )

    def get(self, token: str, uri: str, **links: Any) -> dict[str, Any]:
        """The answer of `knowledge.get` of `uri` in `pub` with `links`."""
        r = self.post(token, "knowledge.get", namespace=self.pub, source_uri=uri, links=links)
        assert r.status_code == 200, r.text[:400]
        return dict(r.json())

    def get_many(
        self, token: str, items: Sequence[tuple[str, str]], **links: Any
    ) -> dict[str, Any]:
        """The answer of `knowledge.get`, sent to `pub`, of `items`, each `(namespace,
        address)`, with `links`."""
        named = [{"namespace": ns, "source_uri": uri} for ns, uri in items]
        r = self.post(token, "knowledge.get", namespace=self.pub, items=named, links=links)
        assert r.status_code == 200, r.text[:400]
        return dict(r.json())


def hops(graph: dict[str, Any]) -> dict[str, int]:
    """Each node's address and the hop it was reached at."""
    return {n["address"]: n["hop"] for n in graph["nodes"]}
