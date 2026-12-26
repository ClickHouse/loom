"""`knowledge.search` through a namespace's document vector index, on a real ClickHouse
and through the server: on a built index a search and the same search by brute force
return the same rows, a retired, a deleted and a moved-out document never appear, a
restored one appears in the next search, a filter that keeps most rows is read through
the index and one that keeps few is not, label removals that hide most rows from a reader
send that reader to the scan, a graph a replica has not loaded since its start is not
read, and a search the index cannot answer says why it was ranked by its scan.

A defect these fail on: a search that does not read a ready index, one whose rows
differ from the scan's, a retired version, a deleted or a moved-out document served
from its index row, a restored document the index read leaves out, a fallback where a
spare key should have answered, a filtered read through the index that returns other
rows than the exact scan under the same filter or that ClickHouse refuses, a narrow
filter, a source prefix or a past record time read through the index, a reader whose
label removals hide most rows read through the index or served a hidden row, one who
holds the removed namespace kept off the index, a graph read before every replica has
loaded it since its start, and an answer that names no method or no reason.

The method row is written through the state module, to the store that holds the state,
before the first write, so the server's writes carry their index rows; the build's
turns run in the test's process. A server process keeps an org's state for one cache
period, and the one that took the write read it before any build row, so each test
searches once that period has passed since its write: every process then reads the
build as ready. The removal entry is seeded to the store, as the label lapse tests
seed one: no op writes it.
"""

from __future__ import annotations

import asyncio
import os
import time
import uuid
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from server.core.vectors.index import domain as vi
from tests.integration import _in_process, _vector_index
from tests.integration._eventually import eventually
from tests.integration._resources import past_rate_limit, unique_org

# Every case waits out one cache period of the org's state (`_Namespace.indexed`).
pytestmark = [pytest.mark.oldest_clickhouse, pytest.mark.slow]

NS = "docs"
ANIMALS = (
    "otters",
    "herons",
    "badgers",
    "lynxes",
    "marmots",
    "ibises",
    "tapirs",
    "gannets",
    "wolverines",
    "pangolins",
    "axolotls",
    "kestrels",
)
PLACES = ("north ridge", "salt marsh", "birch grove", "tidal flat", "chalk quarry")
# Tags: every document but those of the last place (48 of 60, over the share a filtered
# read through the index must keep), and the herons' five (under it).
WIDE, HERONS = "wide", "heron"
# One grant cache TTL (`grant_cache_ttl_seconds`) and a read: a server process adopts a
# removal entry seeded to the store within it.
_ADOPTED_S = float(os.environ.get("LOOM_GRANT_CACHE_TTL_SECONDS", "10")) + 5.0


def _text(animal: str, place: str) -> str:
    """A document's text: its animal's five documents are the nearest to it by far, so
    a page of five is the same rows however the rest of the namespace ties."""
    return f"{animal} {animal} {animal} {animal} at the {place}"


def _documents() -> list[dict[str, Any]]:
    return [
        {
            "source_uri": f"doc://{animal}/{place.replace(' ', '-')}",
            "content": _text(animal, place),
            "tags": [
                *([WIDE] if place != PLACES[-1] else []),
                *([HERONS] if animal == "herons" else []),
            ],
        }
        for animal in ANIMALS
        for place in PLACES
    ]


class _Namespace:
    def __init__(self, http: httpx.AsyncClient, label: str) -> None:
        self.http, self.org = http, unique_org(label)

    async def op(self, name: str, *, token: str = "", **body: Any) -> dict[str, Any]:
        """`name` sent for the namespace, as `token`'s caller when one is given."""
        sent = {"org": self.org, "namespace": NS, **body}
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        r = await past_rate_limit(lambda: self.http.post(f"/v1/{name}", json=sent, headers=headers))
        assert r.status_code == 200, f"{name}: {r.status_code} {r.text[:300]}"
        return r.json()

    async def search(self, query: str, **over: Any) -> dict[str, Any]:
        asked = {"search_mode": "semantic", "collapse_sections": False, "top_k": 5, **over}
        return await self.op("knowledge.search", query=query, namespace_scope="this", **asked)

    async def indexed(self) -> None:
        """Sixty documents under an index that is ready and that every server process
        reads as ready. The process that took the write read the org's state before any
        build row and keeps it for `vi.STATE_CACHE_SECONDS`: until it reads the state
        again it ranks the namespace by its scan and names it `building`."""
        async with _in_process.stores():
            await _vector_index.set_method(self.org, NS)
        added = await self.op("knowledge.bulk_add", entries=_documents())
        written = time.monotonic()
        assert len(added["written"]) == len(ANIMALS) * len(PLACES), added
        model = added["embedding_model"]
        async with _in_process.stores():
            state = await _vector_index.build_until_ready(self.org, NS, model=model)
        assert state.detail["rows"] == len(ANIMALS) * len(PLACES), state.detail
        # A read from before the build is kept by a process that began it before the
        # write was answered, so none is kept past this wait. A poll would show the
        # state of the one process that answers it, and the server runs several.
        await asyncio.sleep(max(0.0, written + vi.STATE_CACHE_SECONDS - time.monotonic()))


def _rows(answer: dict[str, Any]) -> list[tuple[str, int]]:
    return [(hit["source_uri"], hit["chunk_idx"]) for hit in answer["results"]]


def _scores(answer: dict[str, Any]) -> dict[tuple[str, int], float]:
    return {(hit["source_uri"], hit["chunk_idx"]): hit["similarity"] for hit in answer["results"]}


def _vector(answer: dict[str, Any]) -> list[dict[str, Any]]:
    """`coverage.legs[].vector`: the path that ranked each namespace."""
    return [v for leg in answer["coverage"]["legs"] for v in leg.get("vector") or []]


async def test_a_search_through_the_index_returns_the_rows_brute_force_ranks(
    control_plane_url: str,
) -> None:
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60.0) as http:
        ns = _Namespace(http, "idx-read")
        await ns.indexed()

        for query in (_text("herons", "salt marsh"), _text("kestrels", "chalk quarry")):
            through = await ns.search(query)
            exact = await ns.search(query, brute_force=True)

            assert through["vector_methods"] == ["hnsw"], through.get("degraded")
            assert through["vector_index_skipped"] == [] and "degraded" not in through
            assert exact["vector_methods"] == ["brute_force"]
            assert exact["vector_index_skipped"] == [{"namespace": NS, "reason": "requested"}]
            assert "degraded" not in exact
            assert len(_rows(exact)) == 5 and set(_rows(through)) == set(_rows(exact))
            for row, similarity in _scores(exact).items():
                assert abs(_scores(through)[row] - similarity) < 1e-5, row
        assert _rows(through)[0] == ("doc://kestrels/chalk-quarry", 0)

        # The default search fuses the same vector leg with the lexical and key legs.
        fused = await ns.search(_text("herons", "salt marsh"), search_mode="hybrid")
        assert fused["vector_methods"] == ["hnsw"] and fused["vector_index_skipped"] == []
        assert _rows(fused)[0] == ("doc://herons/salt-marsh", 0)
        # A lexical search runs no vector leg.
        lexical = await ns.search("herons", search_mode="lexical")
        assert lexical["vector_methods"] == [] and lexical["vector_index_skipped"] == []
        # A filter is applied by the scan, which ranks after it.
        tagged = await ns.search("herons", tags=["none-has-this"])
        assert tagged["results"] == [] and tagged["vector_methods"] == ["brute_force"]
        assert tagged["vector_index_skipped"] == [{"namespace": NS, "reason": "filtered"}]
        assert "degraded" not in tagged


async def test_a_retired_a_deleted_and_a_moved_document_never_appear_and_a_restored_one_does(
    control_plane_url: str,
) -> None:
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60.0) as http:
        ns = _Namespace(http, "idx-gone")
        await ns.indexed()
        retired, deleted, moved = (
            "doc://otters/north-ridge",
            "doc://badgers/birch-grove",
            "doc://lynxes/tidal-flat",
        )
        old = _text("otters", "north ridge")
        new = "Quarterly ledger of the harbour office, reconciled against the tide tables."

        async def both(query: str) -> tuple[list[str], list[str]]:
            """The addresses a search returns through the index and by brute force,
            each nearest first."""
            answer = await ns.search(query)
            assert answer["vector_methods"] == ["hnsw"], answer
            assert answer["vector_index_skipped"] == [] and "degraded" not in answer
            exact = await ns.search(query, brute_force=True)
            assert exact["vector_methods"] == ["brute_force"], exact
            return (
                [hit["source_uri"] for hit in answer["results"]],
                [hit["source_uri"] for hit in exact["results"]],
            )

        async def nearest(query: str, uri: str) -> None:
            through, exact = await both(query)
            assert (through[0], exact[0]) == (uri, uri)

        async def absent(query: str, uri: str) -> None:
            through, exact = await both(query)
            assert len(through) == 5 and uri not in through and uri not in exact

        # Each is the nearest hit of its own text while it is live.
        await nearest(old, retired)
        await nearest(_text("badgers", "birch grove"), deleted)
        await nearest(_text("lynxes", "tidal flat"), moved)

        await ns.op("knowledge.upsert", source_uri=retired, content=new)
        await ns.op("knowledge.delete", source_uri=deleted)
        out = await ns.op("knowledge.move", to_namespace="elsewhere", source_uris=[moved])
        assert [m["moved"] for m in out["results"]] == [True], out

        # The retired version's text is gone and its address serves the new text.
        hits = (await ns.search(old))["results"]
        assert len(hits) == 5 and all(hit["content"] != old for hit in hits)
        await nearest(new, retired)
        await absent(_text("badgers", "birch grove"), deleted)
        await absent(_text("lynxes", "tidal flat"), moved)

        restored = await ns.op("knowledge.restore", source_uri=deleted)
        assert restored["restored"] is True, restored
        await nearest(_text("badgers", "birch grove"), deleted)


async def test_a_filtered_search_reads_the_index_only_where_its_filter_keeps_enough_rows(
    control_plane_url: str,
) -> None:
    """A tag 48 of the 60 documents carry keeps more than the share: the index serves the
    search, post-filtered, with the rows the exact scan returns under the same tag. A tag
    five carry and a source prefix keep fewer, and a past record time is held by no
    index: the scan serves each, named, with the exact scan's rows."""
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60.0) as http:
        ns = _Namespace(http, "idx-filtered")
        await ns.indexed()
        query = _text("herons", "salt marsh")
        herons = {(f"doc://herons/{p.replace(' ', '-')}", 0) for p in PLACES}

        wide = await ns.search(query, tags=[WIDE], top_k=4, coverage="full")
        exact = await ns.search(query, tags=[WIDE], top_k=4, brute_force=True)
        assert wide["vector_methods"] == ["hnsw"], wide.get("degraded")
        assert wide["vector_index_skipped"] == [] and "degraded" not in wide
        assert _vector(wide) == [{"namespace": NS, "method": "hnsw"}]
        assert set(_rows(wide)) == set(_rows(exact)) == herons - {("doc://herons/chalk-quarry", 0)}
        assert exact["vector_index_skipped"] == [{"namespace": NS, "reason": "requested"}]

        for narrowed in ({"tags": [HERONS]}, {"uri_prefix": ["doc://herons/"]}):
            scanned = await ns.search(query, top_k=5, coverage="full", **narrowed)
            assert scanned["vector_methods"] == ["brute_force"], narrowed
            assert scanned["vector_index_skipped"] == [{"namespace": NS, "reason": "filtered"}]
            assert "degraded" not in scanned
            (leg,) = _vector(scanned)
            assert leg["skipped"] == "filtered" and leg["method"] in ("exact", "codes_first")
            exact = await ns.search(query, top_k=5, brute_force=True, **narrowed)
            assert set(_rows(scanned)) == set(_rows(exact)) == herons, narrowed

        then = await ns.search(query, known_as_of=datetime.now(UTC).isoformat())
        assert then["vector_methods"] == ["brute_force"], then
        assert then["vector_index_skipped"] == [{"namespace": NS, "reason": "version_resolved"}]
        assert set(_rows(then)) == herons


async def test_label_removals_that_hide_most_rows_send_their_reader_to_the_scan(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    """A lapsed removal entry on the chunks of 48 of the 60 documents leaves a reader who
    does not hold it a fifth of the graph's rows: that reader's search ranks the namespace
    by its scan, names it `permission` and serves none of the hidden rows. A reader who
    holds the removed namespace reads the graph."""
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60.0) as http:
        health = await http.get("/v1/health")
        if health.json()["storage_authority"] == "postgres":
            pytest.skip("the seed writes the label columns to ClickHouse alone")
        ns = _Namespace(http, "idx-removals")
        await ns.indexed()
        removed = f"r-{uuid.uuid4().hex[:6]}"
        kept = "/" + PLACES[-1].replace(" ", "-")
        ch_client.command(
            "ALTER TABLE loom.chunks UPDATE reach_removed = [{entry:String}]"
            " WHERE org = {org:String} AND namespace = {ns:String}"
            " AND NOT endsWith(source_uri, {kept:String}) SETTINGS mutations_sync = 2",
            parameters={
                "org": ns.org,
                "ns": NS,
                "entry": f"{removed}#0:default_label",
                "kept": kept,
            },
        )
        # `docs` has no default label, so the entry lapsed.
        ch_client.insert(
            "loom.label_removals",
            [[ns.org, NS, removed, 0, "default_label", 48]],
            column_names=[
                "org",
                "namespace",
                "removed_namespace",
                "incarnation",
                "rule",
                "est_rows",
            ],
        )
        lacking = mint_test_token(org=ns.org, namespaces=[NS], roles=["viewer"])
        holding = mint_test_token(org=ns.org, namespaces=[NS, removed], roles=["viewer"])
        query = _text("herons", "salt marsh")

        async def scanned() -> dict[str, Any] | None:
            answer = await ns.search(query, coverage="full", token=lacking)
            return answer if answer["vector_index_skipped"] else None

        answer = await eventually(
            scanned, max_wait=_ADOPTED_S, interval=1.0, description="the removal adopted"
        )
        assert answer["vector_index_skipped"] == [{"namespace": NS, "reason": "permission"}]
        assert answer["vector_methods"] == ["brute_force"] and "degraded" not in answer
        (leg,) = _vector(answer)
        assert leg["skipped"] == "permission" and leg["method"] in ("exact", "codes_first")
        uris = [hit["source_uri"] for hit in answer["results"]]
        assert len(uris) == 5 and all(uri.endswith(kept) for uri in uris), uris

        held = await ns.search(query, coverage="full", token=holding)
        assert held["vector_methods"] == ["hnsw"], held.get("degraded")
        assert held["vector_index_skipped"] == [] and "degraded" not in held
        assert _vector(held) == [{"namespace": NS, "method": "hnsw"}]
        herons = {(f"doc://herons/{p.replace(' ', '-')}", 0) for p in PLACES}
        assert set(_rows(held)) == herons


async def test_a_graph_the_replicas_have_not_loaded_since_their_start_is_scanned_as_cold(
    control_plane_url: str,
) -> None:
    """A ready index whose every warm-up is older than its replica's start, as after a
    restart: the search reads the scan's rows, names the namespace `cold` in
    `vector_index_skipped` and in its documents leg's tier, with no `degraded` note, and
    the documents whole-namespace scope of the status is `warming` with no replica warm."""
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60.0) as http:
        ns = _Namespace(http, "idx-cold")
        await ns.indexed()
        # Before the org's first search, so the server's state cache holds this row.
        async with _in_process.stores():
            await _vector_index.restarted(ns.org, NS)
        query = _text("herons", "salt marsh")

        cold = await ns.search(query, coverage="full")
        exact = await ns.search(query, brute_force=True)

        assert cold["vector_methods"] == ["brute_force"], cold.get("degraded")
        assert cold["vector_index_skipped"] == [{"namespace": NS, "reason": "cold"}]
        assert "degraded" not in cold
        (leg,) = [leg for leg in cold["coverage"]["legs"] if leg.get("vector")]
        assert leg["tier"] == "cold" and [v["skipped"] for v in leg["vector"]] == ["cold"]
        assert len(_rows(cold)) == 5 and set(_rows(cold)) == set(_rows(exact))

        status = await ns.op("knowledge.vector_search_status")
        (documents,) = [c for c in status["classes"] if c["vector_class"] == "documents"]
        (scope,) = [s for s in documents["scopes"] if s["scope"] == ""]
        assert scope["serving"] != "hnsw", scope
        assert (scope["phase"], scope["reason"]) == ("warming", "warming"), scope
        assert scope["replicas"] and not any(r["warm"] for r in scope["replicas"])
