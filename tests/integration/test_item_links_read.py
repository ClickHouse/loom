"""`knowledge.get` with `links` against a running server, over link and alias rows
written into the tables through the store's builders, as the link writer stores them:
each item owns a lookup alias of its own address. A link is served only to a reader of
the item that asserts it and of both its ends; a link toward an item the reader cannot
read is absent and uncounted, the graph the same as with no such row, its cut and
remainder included; a link toward a mirrored copy is served only to a person its access
list admits and search and listing show the copy, the copy shown in the namespace its
source is registered in, at its bare address, and a read of the copy's own address
lists its links to every person the list admits; an item stored after its link, in a
namespace neither the link's asserter nor the seed is in, resolves on the next read;
each read prunes by its primary key on the server's tables; and a read of an item's
links at depth 1 stays within its latency budget.

A defect these fail on: an owner namespace the statement does not filter, an end
resolved in a namespace the reader does not read, a copy served without its access list
checked, a mirror's name or a copy's suffix in a node, a count taken before the ends are
checked, a read that stops pruning by its key, or one that adds round trips.

Skips without LOOM_BASE_URL and LOOM_CH_HOST; the mirrored cases also where sign-in is
not required, since no access list is checked there.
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

from server.knowledge.app.item_links_read import EVERY_EXTRACTOR, LinkScope, authority_terms
from server.knowledge.domain.access_list import AccessList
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
from server.knowledge.domain.sources import mirror_uri_suffix
from server.knowledge.store import item_links as store
from server.knowledge.store.item_links import alias_row, link_row
from tests.fixtures.links.index_analysis import assert_key_read, explain_sql, key_reads
from tests.integration import _mirrored_copy
from tests.integration._consolidation import process_stores
from tests.integration._resources import auth_on_sync, past_rate_limit_sync, unique_org
from tests.unit.ch_fake import RecordingCH

pytestmark = pytest.mark.usefixtures("ch_target_required")

_WRITER = Writer(actor="human:ana", source_class="derived", user_id="ana")
_OWNER_ALONE = AccessList(owner="source-owner")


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

    def _own_alias(self, ns: str, uri: str, address: str, revision: int) -> dict[str, Any]:
        """The lookup alias by which the item stored at `uri` in `ns`, at `revision`, is
        named `address`."""
        return alias_row(
            ItemRef(self.org, ns, uri, revision),
            _WRITER,
            alias_address=address,
            canonical_address=uri,
            reason=AliasReason.LOOKUP_FORM,
            asserted_at=_now(),
            version=self._next(),
        )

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
        self._insert("loom.address_aliases", [self._own_alias(ns, u, u, 1) for u in uris])
        return list(uris)

    async def mirrored_copy(
        self, uri: str, access: AccessList = _OWNER_ALONE
    ) -> _mirrored_copy.MirroredCopy:
        """A mirrored source of `pub` with one copy, named `uri` by its readers, under
        `access`, by default a list that names the person `source-owner` alone, written
        to the stores the server reads; and the lookup alias of its address the copy
        owns in its mirror."""
        async with process_stores(self.url):
            copy = await _mirrored_copy.install(
                self.org,
                self.pub,
                "Plan of the harbour works.",
                access,
                public_uri=uri,
            )
        self._insert("loom.address_aliases", [self._own_alias(copy.mirror, copy.uri, uri, 0)])
        return copy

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

    def person(self, subject: str) -> str:
        """A signed-in person who reads `pub`."""
        return self.mint(
            org=self.org,
            namespaces=[self.pub],
            roles=["viewer"],
            subject=subject,
            is_service_account=False,
            session_id=str(uuid.uuid4()),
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


async def test_a_mirrored_end_follows_its_access_list(
    control_plane_url: str, mint_test_token: Callable[..., str], ch_client: Any
) -> None:
    """D, in `pub`, links a mirrored copy of a `pub` source, whose access list names one
    person, and an ordinary document E. That person is shown the copy as a node in `pub`,
    the namespace its source is registered in, at the address readers name it by, never
    its mirror or the copy's suffix. Another signed-in person of `pub` is shown the graph
    without it: no edge or node names it, and the seed's `degree`, `cut`, `remaining` and
    `next` count E alone."""
    if not auth_on_sync(control_plane_url):
        pytest.skip("who reads a mirrored copy is checked only where sign-in is required")
    w = _World(control_plane_url, mint_test_token, ch_client, "linkmirror")
    copy = await w.mirrored_copy("kb://drive/plan.md")
    d, e = w.doc(w.pub, "kb://docs/d.md"), w.doc(w.pub, "kb://docs/e.md")
    w.links(w.pub, d, d, [copy.public_uri, e])
    internal = (copy.mirror, mirror_uri_suffix(copy.source))

    listed = w.person("source-owner")
    first = w.get(listed, w.pub, d, limit=1)
    seed = first["nodes"][0]
    assert (seed["degree"], seed["cut"]["remaining"]) == (2, 1)
    rest = w.call(listed, "knowledge.get", **seed["cut"]["next"]["arguments"])
    assert rest.status_code == 200, rest.text[:400]
    second = rest.json()["graph"]
    assert sorted(_edges(first) + _edges(second)) == sorted([(d, copy.public_uri), (d, e)])
    nodes = {n["address"]: n for graph in (first, second) for n in graph["nodes"][1:]}
    shown = nodes[copy.public_uri]
    assert (shown["namespace"], shown["title"], shown["state"]) == (w.pub, "Mirrored copy", "live")
    assert not [s for s in internal if s in json.dumps([first, second])]

    r = w.call(
        w.person("outsider"), "knowledge.get", namespace=w.pub, source_uri=d, links={"limit": 1}
    )
    assert r.status_code == 200, r.text[:400]
    graph = r.json()["graph"]
    assert _edges(graph) == [(d, e)] and graph["nodes"][0]["degree"] == 1
    assert "cut" not in graph["nodes"][0] and "cut" not in graph
    assert not [s for s in (*internal, copy.public_uri, "Mirrored copy") if s in r.text]


async def test_a_mirrored_end_shared_by_link_is_listed_where_search_and_listing_show_it(
    control_plane_url: str, mint_test_token: Callable[..., str], ch_client: Any
) -> None:
    """D, in `pub`, links a mirrored copy shared with anyone who holds its link, and an
    ordinary document E. The copy's owner, whom search and listing show the copy, is shown
    it as a node of D's graph. Another signed-in person of `pub`, whom the list admits and
    search and listing do not show the copy, is shown D's graph without it: no edge or
    node names it, and the seed's `degree` and `cut` count E alone. That person's read of
    the copy's own address, a read by address, lists the link D asserts to it."""
    if not auth_on_sync(control_plane_url):
        pytest.skip("who reads a mirrored copy is checked only where sign-in is required")
    w = _World(control_plane_url, mint_test_token, ch_client, "linkshared")
    shared = AccessList(owner="source-owner", anyone=True, discoverability="link")
    copy = await w.mirrored_copy("kb://drive/plan.md", shared)
    d, e = w.doc(w.pub, "kb://docs/d.md"), w.doc(w.pub, "kb://docs/e.md")
    w.links(w.pub, d, d, [copy.public_uri, e])
    internal = (copy.mirror, mirror_uri_suffix(copy.source))

    owned = w.get(w.person("source-owner"), w.pub, d)
    assert sorted(_edges(owned)) == sorted([(d, copy.public_uri), (d, e)])
    shown = {n["address"]: n for n in owned["nodes"][1:]}[copy.public_uri]
    assert (shown["namespace"], shown["title"], shown["state"]) == (w.pub, "Mirrored copy", "live")

    outsider = w.person("outsider")
    r = w.call(outsider, "knowledge.get", namespace=w.pub, source_uri=d, links={"limit": 1})
    assert r.status_code == 200, r.text[:400]
    graph = r.json()["graph"]
    assert _edges(graph) == [(d, e)] and graph["nodes"][0]["degree"] == 1
    assert "cut" not in graph["nodes"][0] and "cut" not in graph
    assert not [s for s in (*internal, copy.public_uri, "Mirrored copy") if s in r.text]

    named = w.get(outsider, w.pub, copy.public_uri)
    assert _edges(named) == [(d, copy.public_uri)]
    assert not [s for s in internal if s in json.dumps(named)]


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
    scope = LinkScope(w.org, (w.pub,), 0, None, (), None, EVERY_EXTRACTOR)  # type: ignore[arg-type]
    terms = authority_terms(scope, "strong")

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
    owned = analysed(
        lambda rec: store.owned_alias_addresses(w.org, {(w.pub, seed): [seed]}, ch=rec)
    )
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
