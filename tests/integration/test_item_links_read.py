"""`knowledge.get` with `links` against a running server, over link and alias rows
written into the tables through the store's builders, as the link writer stores them:
each item owns a lookup alias of its own address. A link is served only to a reader of
the item that asserts it and of both its ends; a link toward an item the reader cannot
read is absent and uncounted, the graph the same as with no such row, its cut and
remainder included; an item stored after its link, in a namespace neither the link's
asserter nor the seed is in, resolves on the next read; each read prunes by its
primary key on the server's tables; and a read of an item's links at depth 1 stays
within its latency budget.

A defect these fail on: an owner namespace the statement does not filter, an end
resolved in a namespace the reader does not read, a count taken before the ends are
checked, a read that stops pruning by its key, or one that adds round trips.

Skips without LOOM_BASE_URL and LOOM_CH_HOST.
"""

from __future__ import annotations

import asyncio
import json
import statistics
import time
import uuid
from collections.abc import Callable, Sequence
from typing import Any

import httpx
import pytest

from server.knowledge.app.item_links_read import LinkScope, authority_terms
from server.knowledge.domain.addresses import key
from server.knowledge.domain.item_links import (
    STATED_ASSERTER,
    AliasReason,
    Authority,
    Basis,
    ItemRef,
    LinkAssertion,
    LinkPosition,
    Writer,
)
from server.knowledge.store import item_links as store
from server.knowledge.store.item_links import alias_row, link_row
from tests.fixtures.links.index_analysis import assert_key_read, explain_sql, key_reads
from tests.integration._resources import past_rate_limit_sync, unique_org
from tests.unit.ch_fake import RecordingCH

pytestmark = pytest.mark.usefixtures("ch_target_required")

_WRITER = Writer(actor="human:ana", source_class="derived", user_id="ana")


def _now() -> Any:
    from server.core.datetimes import naive_utc_now_ms

    return naive_utc_now_ms()


class _World:
    """One org's documents, written through the API in `pub` and `restricted`, and the
    link and alias rows written into the tables."""

    def __init__(self, url: str, mint: Callable[..., str], ch_client: Any, label: str) -> None:
        self.url, self.mint, self.ch = url, mint, ch_client
        self.org = unique_org(label)
        tag = uuid.uuid4().hex[:6]
        self.pub, self.restricted = f"pub-{tag}", f"restricted-{tag}"
        self.writer = mint(
            org=self.org, namespaces=["*"], roles=["admin", "writer"], subject="ana@acme.com"
        )
        self.version = 0

    def _next(self) -> int:
        self.version += 1
        return self.version

    def _insert(self, table: str, rows: Sequence[dict[str, Any]]) -> None:
        """`rows` in one insert, so a read finds them in one part."""
        self.ch.insert(
            table,
            [list(row.values()) for row in rows],
            column_names=list(rows[0]),
            settings={"optimize_on_insert": 0},
        )

    def post(self, token: str, op: str, **body: Any) -> httpx.Response:
        return httpx.post(
            f"{self.url}/v1/{op}",
            json={"org": self.org, **body},
            headers={"Authorization": f"Bearer {token}"},
            timeout=120.0,
        )

    def call(self, token: str, op: str, **body: Any) -> httpx.Response:
        """`op`'s answer, sent again past a rate limit's refusal."""
        return past_rate_limit_sync(lambda: self.post(token, op, **body))

    def docs(self, ns: str, uris: Sequence[str]) -> list[str]:
        """Store each of `uris` in `ns`, with the lookup alias of its address it owns."""
        for uri in uris:
            r = self.call(
                self.writer,
                "knowledge.add",
                namespace=ns,
                source_uri=uri,
                title=f"Notes {uri}",
                content=f"Notes of {uri}.",
            )
            assert r.status_code == 200, r.text[:400]
        aliases = [
            alias_row(
                ItemRef(self.org, ns, uri, 1),
                _WRITER,
                alias_address=uri,
                canonical_address=uri,
                reason=AliasReason.LOOKUP_FORM,
                asserted_at=_now(),
                version=self._next(),
            )
            for uri in uris
        ]
        self._insert("loom.address_aliases", aliases)
        return list(uris)

    def doc(self, ns: str, uri: str) -> str:
        return self.docs(ns, [uri])[0]

    def links(
        self, ns: str, owner: str, source: str, targets: Sequence[str], *, removed: bool = False
    ) -> None:
        """`owner` in `ns` asserts `source -references-> target` for each of `targets`;
        `removed` retracts them."""
        rows = [
            link_row(
                ItemRef(self.org, ns, owner, 1),
                LinkAssertion(
                    "references", source, target, Basis.STATED, Authority.STRONG, STATED_ASSERTER
                ),
                _WRITER,
                asserted_at=_now(),
                version=self._next(),
                removed_at=_now() if removed else None,
            )
            for target in targets
        ]
        self._insert("loom.item_links", rows)

    def link(self, ns: str, owner: str, source: str, target: str, *, removed: bool = False) -> None:
        self.links(ns, owner, source, [target], removed=removed)

    def reader(self, *namespaces: str) -> str:
        return self.mint(
            org=self.org,
            namespaces=list(namespaces),
            roles=["viewer"],
            subject="reader-" + "-".join(sorted(namespaces)),
        )

    def get(self, token: str, ns: str, uri: str, **links: Any) -> dict[str, Any]:
        r = self.call(token, "knowledge.get", namespace=ns, source_uri=uri, links=links)
        assert r.status_code == 200, r.text[:400]
        return dict(r.json()["graph"])


def _edges(graph: dict[str, Any]) -> list[tuple[str, str]]:
    return [(e["from"], e["to"]) for e in graph["edges"]]


def _without_cursor(graph: dict[str, Any]) -> dict[str, Any]:
    """`graph` without its cursor, which holds the time of its read."""
    copy = json.loads(json.dumps(graph))
    for holder in (copy, copy["nodes"][0]):
        if "cut" in holder:
            holder["cut"]["next"]["arguments"]["links"].pop("cursor")
    return copy


def test_a_link_is_served_only_to_a_reader_of_its_owner_and_both_ends(
    control_plane_url: str, mint_test_token: Callable[..., str], ch_client: Any
) -> None:
    w = _World(control_plane_url, mint_test_token, ch_client, "linkread")
    a, b = w.doc(w.pub, "kb://docs/a.md"), w.doc(w.pub, "kb://docs/b.md")
    c = w.doc(w.restricted, "kb://docs/c.md")
    w.link(w.pub, a, b, c)  # A, in pub, asserts B -references-> C, which is restricted
    pub, restricted = w.reader(w.pub), w.reader(w.restricted)
    both = w.reader(w.pub, w.restricted)

    alone = w.get(pub, w.pub, b)
    assert _edges(alone) == [] and alone["nodes"][0]["degree"] == 0
    assert _edges(w.get(both, w.pub, b)) == [(b, c)]
    assert _edges(w.get(both, w.restricted, c)) == [(b, c)]
    # A reader of C who cannot read A, the item that asserts the link, is shown nothing.
    other = w.get(restricted, w.restricted, c)
    assert _edges(other) == [] and other["nodes"][0]["degree"] == 0


def test_a_link_toward_an_unreadable_item_is_absent_and_uncounted(
    control_plane_url: str, mint_test_token: Callable[..., str], ch_client: Any
) -> None:
    w = _World(control_plane_url, mint_test_token, ch_client, "linkuncounted")
    p = w.doc(w.pub, "kb://docs/p.md")
    targets = [w.doc(w.pub, f"kb://docs/t{i}.md") for i in range(3)]
    r = w.doc(w.restricted, "kb://docs/r.md")
    for t in (*targets, r):
        w.link(w.pub, p, p, t)
    pub = w.reader(w.pub)

    first = w.get(pub, w.pub, p, limit=2)
    w.link(w.pub, p, p, r, removed=True)  # the same world with no link toward R
    without = w.get(pub, w.pub, p, limit=2)

    assert _without_cursor(first) == _without_cursor(without)
    seed = first["nodes"][0]
    assert (seed["degree"], seed["cut"]["remaining"]) == (3, 1)
    assert r not in json.dumps(first)
    rest = w.call(pub, "knowledge.get", **seed["cut"]["next"]["arguments"])
    assert rest.status_code == 200, rest.text[:400]
    served = [e["to"] for e in first["edges"] + rest.json()["graph"]["edges"]]
    assert sorted(served) == targets


def test_a_document_pushed_into_a_third_namespace_resolves_on_the_next_read(
    control_plane_url: str, mint_test_token: Callable[..., str], ch_client: Any
) -> None:
    """B links T's address before T exists; T is then pushed into `restricted`, neither
    the namespace of B, which asserts the link, nor the seed's. A reader of both sees T
    live on the first read after the push, with no job between, through the lookup alias
    of its own address T owns; a reader of `pub` alone gets the graph it got before T
    existed."""
    w = _World(control_plane_url, mint_test_token, ch_client, "linkthird")
    b, t = w.doc(w.pub, "kb://docs/b.md"), "kb://docs/t.md"
    w.link(w.pub, b, b, t)
    pub, both = w.reader(w.pub), w.reader(w.pub, w.restricted)
    alone = w.get(pub, w.pub, b)
    assert _edges(w.get(both, w.pub, b)) == []

    w.doc(w.restricted, t)

    graph = w.get(both, w.pub, b)
    assert _edges(graph) == [(b, t)]
    assert [(n["address"], n["namespace"], n["state"]) for n in graph["nodes"][1:]] == [
        (t, w.restricted, "live"),
    ]
    assert w.get(pub, w.pub, b) == alone


def test_each_read_prunes_by_its_primary_key(
    control_plane_url: str, mint_test_token: Callable[..., str], ch_client: Any
) -> None:
    w = _World(control_plane_url, mint_test_token, ch_client, "linkindex")
    seed = w.doc(w.pub, "kb://docs/seed.md")
    target = w.doc(w.pub, "kb://docs/target.md")
    w.link(w.pub, seed, seed, target)
    k = key(w.org, seed)
    terms = authority_terms(LinkScope(w.org, (w.pub,), 0, None, (), None), "strong")  # type: ignore[arg-type]

    def analysed(statement: Callable[[RecordingCH], Any]) -> list[Any]:
        rec = RecordingCH(strict=False)
        asyncio.run(statement(rec))
        (call,) = rec.calls
        lines = ch_client.query(explain_sql(call.sql), parameters=call.params).result_rows
        return key_reads(line for (line,) in lines)

    def ends(after: Any) -> Callable[[RecordingCH], Any]:
        return lambda rec: store.end_rows(
            w.org, [k], [w.pub], pairs=[], direction="both", terms=terms,
            after=after, per_end=201, ch=rec,
        )  # fmt: skip

    for after in ({}, {k: LinkPosition(2, 0, "references", 1, key(w.org, target))}):
        assert_key_read(analysed(ends(after)), "loom.item_link_ends", ("org", "end_key"))
    aliases = analysed(lambda rec: store.alias_rows(w.org, [k], [w.pub], ch=rec))
    assert_key_read(aliases, "loom.address_aliases", ("org", "alias_key"))
    owned = analysed(lambda rec: store.owned_alias_addresses(w.org, w.pub, seed, [seed], ch=rec))
    assert_key_read(owned, "loom.address_alias_owners", ("org", "namespace", "owner_uri"))


@pytest.mark.slow
def test_a_depth_1_read_meets_its_latency_budget(
    control_plane_url: str, mint_test_token: Callable[..., str], ch_client: Any
) -> None:
    """Fails when a depth-1 read of an item with 120 links takes more than 300 ms at the
    95th percentile of 50 reads: a guard against a read that adds statements or round
    trips, not a measure at scale."""
    w = _World(control_plane_url, mint_test_token, ch_client, "linkbudget")
    seed = w.doc(w.pub, "kb://docs/hub.md")
    targets = w.docs(w.pub, [f"kb://docs/t{i:03d}.md" for i in range(120)])
    w.links(w.pub, seed, seed, targets)
    reader = w.reader(w.pub)

    def read() -> float:
        """One read's seconds, the send a rate limit refused left out."""
        took = 0.0

        def send() -> httpx.Response:
            nonlocal took
            started = time.perf_counter()
            r = w.post(reader, "knowledge.get", namespace=w.pub, source_uri=seed, links={})
            took = time.perf_counter() - started
            return r

        r = past_rate_limit_sync(send)
        assert r.status_code == 200, r.text[:400]
        assert len(r.json()["graph"]["edges"]) == 120
        return took

    for _ in range(5):  # the caches a first read fills
        read()
    took = [read() for _ in range(50)]
    p95 = statistics.quantiles(took, n=20)[18]
    assert p95 <= 0.3, f"p95 {p95 * 1000:.0f} ms; median {statistics.median(took) * 1000:.0f} ms"
