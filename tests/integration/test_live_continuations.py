# ruff: noqa: F811 — the fixtures are imported and named in signatures
"""Live hits a search reply's budget left out, through the real routers, the real live
handle store and `live.query` in this process, on the test's own ClickHouse; only the
connected-source search is faked, since its hits come from an upstream provider.

A `search.query` or `knowledge.search` reply cut to its budget names, in `cut.next_live`,
the `live.query` call that returns exactly the live hits it left out, in their order. The
handle answers as an unknown one to another caller of the org and to a caller of another
org, and after the erasure of its source's namespace or of its caller. No parked list
holds a document's text, a mirrored copy's or anything of a live hit, and a handle the
org's byte bound refuses leaves the cut's counts with no `next_live`, which its
`degraded` names."""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

import pytest

from tests.integration._archived import post, served  # noqa: F401 — fixture reuse
from tests.integration._eventually import eventually
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

QUERY = "launch plan"
SOURCE = "team-drive"
# Words a mirrored copy holds besides the query, so it never ranks first.
FILLER = "harbour minutes of the board meeting " * 12
# Live hits each source answers: enough that a cut keeps some and leaves out several.
HITS = 6


@dataclass
class Upstream:
    """The connected source each live search reads: `HITS` hits of the source `SOURCE`
    registered in `namespace`, each excerpt holding `canary`."""

    namespace: str = ""
    canary: str = field(default_factory=lambda: f"cnry-{uuid.uuid4().hex}")

    def hits(self) -> list[Any]:
        from server.knowledge.app.live_provider_search import LiveProviderHit

        return [
            LiveProviderHit(
                f"file-{i}-{self.canary[-8:]}",
                f"Launch notes {i}",
                f"https://drive.example.com/d/file-{i}-{self.canary[-8:]}",
                "gdrive",
                f"{self.canary} notes {i} " + "x" * 100,
            )
            for i in range(HITS)
        ]


@pytest.fixture
def upstream(monkeypatch: pytest.MonkeyPatch) -> Upstream:
    """The live search answers `Upstream`'s hits for every request, under the names a
    request gave its source when it named one, and publishes them as found."""
    from server.knowledge.app import live_search

    up = Upstream()

    async def search(
        org: str, namespaces: list[str], query: str, *, selection: Any = None, **_: Any
    ) -> live_search.LiveResult:
        named = (up.namespace, SOURCE) if selection else None
        authority = SimpleNamespace(source=SimpleNamespace(namespace=up.namespace, name=SOURCE))
        part = live_search.Contribution(
            authority,  # type: ignore[arg-type]
            tuple(up.hits()),
            named,
            f"live:{up.namespace}/{SOURCE}",
            principal="upstream",
        )
        outcomes = (
            (live_search.Outcome(up.namespace, SOURCE, "searched", hits=HITS),)
            if selection
            else None
        )
        return live_search.LiveResult((part,), time.monotonic() + 30, outcomes=outcomes)

    async def publish(found: live_search.LiveResult) -> live_search.LiveResult:
        return found

    monkeypatch.setattr(live_search, "search", search)
    monkeypatch.setattr(live_search, "publish", publish)
    return up


def _size(body: dict[str, Any]) -> int:
    from server.transport.reply_budget import HTTP_MEASURE

    return HTTP_MEASURE.whole(body)


async def _ok(served: Any, bearer: str, op: str, body: dict[str, Any]) -> dict[str, Any]:
    r = await post(served, bearer, op, body)
    assert r.status_code == 200, r.text[:800]
    answer: dict[str, Any] = r.json()
    return answer


async def _cut(
    served: Any, bearer: str, op: str, body: dict[str, Any], dropped: int
) -> tuple[dict[str, Any], int]:
    """The reply to `body` cut to leave out about `dropped` of its last live hits, and the
    budget it was cut to: its uncut reply's size less theirs."""
    whole = await _ok(served, bearer, op, {**body, "reply_chars": 1_000_000})
    assert whole.get("cut") is None, whole["cut"]
    live = whole["live"]["results"]
    assert len(live) == HITS
    room = _size(whole) - sum(_size(hit) for hit in live[-dropped:])
    return await _ok(served, bearer, op, {**body, "reply_chars": room}), room


async def _page(served: Any, bearer: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """The one call of the `live.query` answer to `arguments`."""
    call: dict[str, Any]
    [call] = (await _ok(served, bearer, "live.query", arguments))["calls"]
    return call


async def _rows(served: Any, bearer: str, arguments: dict[str, Any] | None) -> list[Any]:
    """Every row the `live.query` call `arguments` returns, with the pages each page's
    `cut.next` names, each call made as it is given."""
    rows: list[Any] = []
    while arguments is not None:
        page = await _page(served, bearer, arguments)
        assert page["status"] == "ok", page
        rows += page["rows"]
        arguments = ((page.get("cut") or {}).get("next") or {}).get("arguments")
    return rows


def _left_out(reply: dict[str, Any], upstream: Upstream) -> list[Any]:
    """The live hits `reply` left out, after the ones it kept, as the source answered."""
    kept = reply["live"]["results"] if reply.get("live") else []
    return upstream.hits()[len(kept) :]


async def _documents(served: Any, writer: str, org: str, ns: str) -> str:
    """Two documents of `ns` the query finds, once a search returns both; the canary their
    text holds."""
    canary = f"cnry-{uuid.uuid4().hex}"
    for name in ("alpha", "beta"):
        body = {
            "org": org,
            "namespace": ns,
            "source_uri": f"plans/{name}.md",
            "content": f"The {QUERY} for {name}: ship in May. {canary}",
        }
        await _ok(served, writer, "knowledge.add", body)

    async def both() -> bool:
        body = {"org": org, "namespace": ns, "query": QUERY}
        found = await _ok(served, writer, "knowledge.search", body)
        return len(found["results"]) >= 2

    await eventually(both, description="both documents searched")
    return canary


async def test_a_search_cut_continues_its_live_hits_through_one_handle_of_its_caller(
    served: Any, mint_test_token: Any, upstream: Upstream
) -> None:
    org, ns = unique_org("live-cont"), f"lc-{uuid.uuid4().hex[:8]}"
    upstream.namespace = ns
    subject = "alice@example.com"
    # A person's token, which the mirrored copy's access list admits.
    writer = mint_test_token(
        org=org,
        namespaces=[ns],
        roles=["writer"],
        subject=subject,
        is_service_account=False,
        session_id=str(uuid.uuid4()),
    )
    doc_canary = await _documents(served, writer, org, ns)
    search = {"org": org, "namespace": ns, "query": QUERY, "live": True}

    # A cut in the live hits names their handle alone, which returns exactly the ones it
    # left out, in their order, each under its source.
    reply, room = await _cut(served, writer, "search.query", search, dropped=3)
    cut = reply["cut"]
    left_out = _left_out(reply, upstream)
    assert 1 <= len(left_out) < HITS and cut["dropped"] == len(left_out)
    assert "next" not in cut
    next_live = cut["next_live"]
    assert next_live["op"] == "live.query"
    arguments = next_live["arguments"]
    assert {k: v for k, v in arguments.items() if k != "handle"} == {
        "org": org,
        "offset": 0,
        "limit": len(left_out),
        "reply_chars": room,
    }
    kept = HITS - len(left_out)
    assert await _rows(served, writer, arguments) == [
        {
            "rank": kept + i,
            "id": hit.id,
            "title": hit.title,
            "url": hit.url,
            "provider": hit.provider,
            "content": hit.content,
            "source_class": "external",
            "source_namespace": ns,
            "source_name": SOURCE,
        }
        for i, hit in enumerate(left_out)
    ]

    # Another caller of the org with the same grant, and a caller of another org, read it
    # as an unknown handle.
    handle = arguments["handle"]
    unknown = handle[:-4] + ("0000" if not handle.endswith("0000") else "1111")
    bob = mint_test_token(org=org, namespaces=[ns], roles=["writer"], subject="bob@example.com")
    theirs = await _page(served, bob, {"org": org, "handle": handle})
    assert theirs == await _page(served, bob, {"org": org, "handle": unknown})
    assert (theirs["status"], theirs["reason"]) == ("not_found", "handle_not_found")
    other_org = unique_org("live-cont-other")
    carol = mint_test_token(org=other_org, namespaces=[ns], roles=["writer"], subject=subject)
    elsewhere = await _page(served, carol, {"org": other_org, "handle": handle})
    assert elsewhere == await _page(served, carol, {"org": other_org, "handle": unknown})
    assert elsewhere == theirs

    # A cut in the stored hits parks them and stores the live ones apart: no parked list
    # holds a document's text, a mirrored copy's or anything of a live hit.
    from server.knowledge.domain.access_list import AccessList
    from tests.integration import _mirrored_copy

    mirror_canary = f"cnry-{uuid.uuid4().hex}"
    copy = await _mirrored_copy.install(
        org, ns, f"The {QUERY} copy. {mirror_canary} {FILLER}", AccessList(owner=subject)
    )
    # Its words are mostly others: served under no similarity floor.
    unfloored = {**search, "min_similarity": 0}

    async def with_copy() -> dict[str, Any] | None:
        body = {**unfloored, "reply_chars": 1_000_000}
        found = await _ok(served, writer, "search.query", body)
        uris = [hit["source_uri"] for hit in found["knowledge"]["results"]]
        return found if copy.public_uri in uris else None

    whole = await eventually(with_copy, description="the mirrored copy searched")
    stored = [hit["source_uri"] for hit in whole["knowledge"]["results"]]
    assert len(stored) == 3 and copy.public_uri in stored[1:], stored
    # Without its live hits and its last hit the reply still holds its continuations, and
    # its second hit is left out with them: the cut keeps the first and parks the copy.
    narrow = _size(whole) - sum(_size(h) for h in whole["live"]["results"])
    narrow -= _size(whole["knowledge"]["results"][-1]) + 1
    narrowed = await _ok(served, writer, "search.query", {**unfloored, "reply_chars": narrow})
    assert narrowed["cut"]["next"] and narrowed["cut"]["next_live"], narrowed["cut"]
    assert narrowed["live"]["results"] == []
    assert [hit["source_uri"] for hit in narrowed["knowledge"]["results"]] == stored[:1]
    from server.core.ch import get_client, own_write_reads

    parked_key = narrowed["cut"]["next"]["arguments"]["page"].rpartition("@")[0]

    async def page_blobs() -> list[dict[str, Any]]:
        # A parked list's insert does not wait for its row (`search_pages.store_page`).
        with own_write_reads():
            rows = await get_client().query_all(
                "SELECT blob_key, content FROM loom.context_blobs FINAL "
                "WHERE org = {org:String} AND startsWith(blob_key, 'page/')",
                params={"org": org},
            )
        return rows if any(row["blob_key"] == parked_key for row in rows) else []

    blobs = await eventually(page_blobs, description="the parked list landed")
    held = " ".join(str(row["content"]) for row in blobs)
    assert doc_canary not in held and mirror_canary not in held and upstream.canary not in held
    for hit in upstream.hits():
        assert hit.id not in held and hit.url not in held

    # The erasure of the source's namespace deletes the handle's rows.
    admin = mint_test_token(org=org, namespaces=["*"], roles=["admin"], subject="olga")
    asked = {
        "org": org,
        "scope_type": "namespace",
        "scope_value": ns,
        "requester": "ops@example.com",
    }
    erased = await _ok(served, admin, "erasure.request", asked)
    assert erased["status"] == "completed", erased
    from server.erasure.store import census

    residue = await census.residue_census(org, "namespace", ns, ch=get_client())
    assert residue["loom.live_handles"] == 0
    after = await _page(served, writer, {"org": org, "handle": handle})
    assert (after["status"], after["reason"]) == ("not_found", "handle_not_found")


async def test_a_user_erasure_deletes_the_handles_of_their_search_cuts(
    served: Any, mint_test_token: Any, upstream: Upstream
) -> None:
    """A `search.query` handle's rows carry no user id, since the search names none: the
    erasure of the caller reaches them by the token that stored them, and leaves another
    caller's handle of the same namespace."""
    org, ns = unique_org("live-cont-u"), f"lu-{uuid.uuid4().hex[:8]}"
    upstream.namespace = ns
    search = {"org": org, "namespace": ns, "query": QUERY, "live": True}
    tokens = {
        subject: mint_test_token(org=org, namespaces=[ns], roles=["viewer"], subject=subject)
        for subject in ("frank@example.com", "grace@example.com")
    }
    pages: dict[str, dict[str, Any]] = {}
    for subject, bearer in tokens.items():
        reply, _ = await _cut(served, bearer, "search.query", search, dropped=3)
        pages[subject] = reply["cut"]["next_live"]["arguments"]
    # A user erasure spans namespaces: the org-wide view of an org admin.
    admin = mint_test_token(org=org, namespaces=["*"], roles=["org_admin", "admin"], subject="olga")
    asked = {
        "org": org,
        "scope_type": "user_id",
        "scope_value": "frank@example.com",
        "requester": "ops@example.com",
    }
    erased = await _ok(served, admin, "erasure.request", asked)
    assert erased["status"] == "completed", erased
    from server.core.ch import get_client
    from server.erasure.store import census

    residue = await census.residue_census(
        org,
        "user_id",
        "frank@example.com",
        ch=get_client(),
        contact_keys=[],
        spellings=["frank@example.com"],
    )
    assert residue["loom.live_handles"] == 0
    frank = tokens["frank@example.com"]
    gone = await _page(served, frank, {"org": org, "handle": pages["frank@example.com"]["handle"]})
    assert (gone["status"], gone["reason"]) == ("not_found", "handle_not_found")
    grace = pages["grace@example.com"]
    assert len(await _rows(served, tokens["grace@example.com"], grace)) == grace["limit"]


async def test_a_knowledge_search_cut_continues_its_named_sources_hits(
    served: Any, mint_test_token: Any, upstream: Upstream
) -> None:
    org, ns = unique_org("live-cont-k"), f"lk-{uuid.uuid4().hex[:8]}"
    upstream.namespace = ns
    writer = mint_test_token(org=org, namespaces=[ns], roles=["writer"], subject="dana")
    await _documents(served, writer, org, ns)
    reader = mint_test_token(org=org, namespaces=[ns], roles=["viewer"], subject="dana")
    search = {
        "org": org,
        "namespace": ns,
        "query": QUERY,
        "live_sources": [{"namespace": ns, "name": SOURCE}],
    }
    reply, _ = await _cut(served, reader, "knowledge.search", search, dropped=3)
    left_out = _left_out(reply, upstream)
    assert 1 <= len(left_out) < HITS and reply["cut"]["dropped"] == len(left_out)
    assert "next" not in reply["cut"]
    rows = await _rows(served, reader, reply["cut"]["next_live"]["arguments"])
    assert [(r["rank"], r["id"], r["source_namespace"]) for r in rows] == [
        (HITS - len(left_out) + i, hit.id, ns) for i, hit in enumerate(left_out)
    ]


async def test_a_handle_past_the_orgs_bound_leaves_the_counts(
    served: Any, mint_test_token: Any, upstream: Upstream, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.settings import settings

    org, ns = unique_org("live-cont-cap"), f"lp-{uuid.uuid4().hex[:8]}"
    upstream.namespace = ns
    monkeypatch.setattr(settings, "live_handle_max_bytes_per_org", 1)
    reader = mint_test_token(org=org, namespaces=[ns], roles=["viewer"], subject="erin")
    search = {"org": org, "namespace": ns, "query": QUERY, "live": True}
    reply, _ = await _cut(served, reader, "search.query", search, dropped=3)
    left_out = _left_out(reply, upstream)
    assert reply["cut"]["dropped"] == len(left_out) > 0
    assert "next_live" not in reply["cut"] and "next" not in reply["cut"]
    assert "search.query: live_handle_unstored" in reply["degraded"]
