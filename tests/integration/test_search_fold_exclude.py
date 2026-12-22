"""Copies, seen hits and one hit per document against a running server and its
ClickHouse: copies of one passage (the same text, the same link at its source, a
replaced document) fold into one hit that lists the others as `alternates`, `dedupe:
false` serves them all, `exclude` serves `top_k` hits none of which was seen,
`collapse_documents` serves one hit per document, each page stays full, and a copy the
caller cannot read, in another namespace or another org, is neither an alternate nor
counted.

Each test writes its documents fresh in its own org, so they sit in a part that still
has its text index."""

from __future__ import annotations

import uuid
from typing import Any

import httpx
import pytest

from tests.integration._document_search import (
    NS,
    post_op,
    search_docs,
    search_section,
    unique_word,
    uris,
    write_docs,
)
from tests.integration._resources import past_rate_limit, unique_org

pytestmark = pytest.mark.usefixtures("ch_target_required")

LINK = "https://wiki.example.com/handbook/deploys"


@pytest.mark.asyncio
async def test_copies_of_one_passage_fold_into_one_hit_naming_the_others(
    control_plane_url: str,
) -> None:
    """Fails when one text in two documents, or two documents linking one page at the
    same chunk, are served as two hits, when the hit kept does not list the other with
    why, when the folds are not counted, or when `dedupe: false` does not serve both."""
    org, word = unique_org("fold-copies"), unique_word()
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60) as c:
        await write_docs(
            c,
            org,
            {
                "wiki/rota.md": f"The {word} lamp is trimmed at dusk by the keeper.",
                "shared/rota.md": f"The {word} lamp is trimmed at dusk by the keeper.",
                "tides.md": f"The {word} sluice opens two hours before the tide.",
            },
        )
        folded = await search_docs(c, org, word, dedupe=True)
        assert len(folded["results"]) == 2, uris(folded)
        (kept,) = [h for h in folded["results"] if h["source_uri"] != "tides.md"]
        (alt,) = kept["alternates"]
        assert {kept["source_uri"], alt["source_uri"]} == {"wiki/rota.md", "shared/rota.md"}
        assert (alt["namespace"], alt["why"]) == (NS, "same_text")
        assert alt["ref"].startswith("doc:") and alt["ref"] != kept["ref"]
        assert folded["dedupe_collapsed"] == {"same_text": 1}
        plain = await search_docs(c, org, word, dedupe=False)
        assert sorted(uris(plain)) == ["shared/rota.md", "tides.md", "wiki/rota.md"]
        assert "dedupe_collapsed" not in plain
        assert all("alternates" not in h for h in plain["results"])
        # The unified search folds them unless asked not to.
        assert len((await search_section(c, org, word))["results"]) == 2
        assert len((await search_section(c, org, word, dedupe=False))["results"]) == 3

        linked = unique_word()
        entries = [
            {
                "source_uri": "a.md",
                "content": f"{linked} steps, first wording.",
                "source_link": LINK,
            },
            {
                "source_uri": "b.md",
                "content": f"{linked} steps, another wording.",
                "source_link": "https://WIKI.example.com/handbook/deploys/#steps",
            },
            {"source_uri": "c.md", "content": f"{linked} unrelated page."},
        ]
        await post_op(c, "knowledge.bulk_add", {"org": org, "namespace": NS, "entries": entries})
        by_link = await search_docs(c, org, linked, dedupe=True)
        assert len(by_link["results"]) == 2, uris(by_link)
        assert by_link["dedupe_collapsed"] == {"same_link": 1}


@pytest.mark.asyncio
async def test_a_replaced_document_folds_into_the_one_replacing_it(control_plane_url: str) -> None:
    """Fails when a replaced document is served beside the document that replaces it, or
    the replacement does not name it as replaced."""
    org, word = unique_org("fold-replaced"), unique_word()
    at = {"org": org, "namespace": NS}
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60) as c:
        old = {**at, "source_uri": "rota-old.md", "content": f"The {word} rota starts at six."}
        await post_op(c, "knowledge.upsert", old)
        new = {
            **at,
            "source_uri": "rota.md",
            "content": f"The {word} rota starts at seven since spring.",
            "replaces": ["rota-old.md"],
        }
        await post_op(c, "knowledge.upsert", new)
        folded = await search_docs(c, org, word, dedupe=True)
        assert uris(folded) == ["rota.md"]
        assert [(a["source_uri"], a["why"]) for a in folded["results"][0]["alternates"]] == [
            ("rota-old.md", "replaced")
        ]
        assert sorted(uris(await search_docs(c, org, word))) == ["rota-old.md", "rota.md"]


@pytest.mark.asyncio
async def test_the_page_stays_full_when_every_passage_has_three_copies(
    control_plane_url: str,
) -> None:
    """Fails when the copies folded leave the page short of `top_k` hits."""
    org, word = unique_org("fold-full"), unique_word()
    top_k = 3
    docs = {
        f"copy-{n}/passage-{p}.md": f"The {word} passage number {p} says one thing."
        for p in range(top_k)
        for n in range(3)
    }
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60) as c:
        await write_docs(c, org, docs)
        folded = await search_docs(c, org, word, dedupe=True, top_k=top_k)
        assert len(folded["results"]) == top_k, uris(folded)
        assert all(len(h["alternates"]) == 2 for h in folded["results"])
        assert folded["dedupe_collapsed"] == {"same_text": 2 * top_k}


@pytest.mark.asyncio
async def test_exclude_serves_top_k_hits_none_seen(control_plane_url: str) -> None:
    """Fails when a hit of the first page comes back on the second, or the second page
    holds fewer than `top_k` hits while the corpus holds them, on either search op."""
    org, word = unique_org("fold-exclude"), unique_word()
    top_k = 4
    docs = {
        f"note-{n:02d}.md": f"Note {n}: the {word} log entry {n}." for n in range(2 * top_k + 2)
    }
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60) as c:
        await write_docs(c, org, docs)
        first = await search_docs(c, org, word, top_k=top_k)
        seen = [h["ref"] for h in first["results"]]
        assert len(seen) == top_k
        second = await search_docs(c, org, word, top_k=top_k, exclude=seen)
        assert len(second["results"]) == top_k
        assert not {h["ref"] for h in second["results"]} & set(seen)
        assert not set(uris(second)) & set(uris(first))

        unified = await search_section(c, org, word, top_k=top_k)
        seen = [h["ref"] for h in unified["results"]]
        again = await search_section(c, org, word, top_k=top_k, exclude=[*seen, "prefs/editor"])
        assert len(again["results"]) == top_k
        assert not {h["ref"] for h in again["results"]} & set(seen)


@pytest.mark.asyncio
async def test_an_exclude_past_its_setting_is_refused_naming_it(control_plane_url: str) -> None:
    org = unique_org("fold-exclude-cap")
    body = {"org": org, "namespace": NS, "query": "q", "exclude": [f"k{n}" for n in range(201)]}
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60) as c:
        for op in ("knowledge.search", "search.query"):
            r = await past_rate_limit(lambda op=op: c.post(f"/v1/{op}", json=body))
            assert r.status_code == 422, (op, r.text[:300])
            assert "search_exclude_max" in r.text, op
            assert "limit_exceeded" in r.text, op


@pytest.mark.asyncio
async def test_collapse_documents_serves_one_hit_per_document(control_plane_url: str) -> None:
    """Fails when a document answers twice under `collapse_documents`, the hit kept does
    not count its other passages, or the page is not refilled to `top_k`."""
    org, word = unique_org("fold-documents"), unique_word()
    docs = {
        f"vessel-{n}.md": (
            f"# Arrival\n\nThe {word} pilot boards vessel {n} at the outer buoy.\n\n"
            f"# Berth\n\nThe {word} master assigns vessel {n} a berth on the north quay."
        )
        for n in range(4)
    }
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60) as c:
        await write_docs(c, org, docs)
        every = uris(await search_docs(c, org, word, top_k=6))
        assert len(set(every)) < len(every), every  # two sections of a document answer
        one_each = await search_docs(c, org, word, top_k=3, collapse_documents=True)
        served = uris(one_each)
        assert len(served) == 3 and len(set(served)) == 3, served
        assert any(h["siblings_folded"] >= 1 for h in one_each["results"])
        unified = uris(await search_section(c, org, word, top_k=3, collapse_documents=True))
        assert len(unified) == len(set(unified)) == 3, unified


@pytest.mark.asyncio
async def test_a_copy_the_caller_cannot_read_is_neither_an_alternate_nor_counted(
    control_plane_url: str, mint_test_token: Any
) -> None:
    """Fails when a copy in a namespace the caller does not read, or in another org, is
    listed among a hit's alternates or counted in `dedupe_collapsed`, or a caller who
    reads both copies is not shown the other as an alternate."""
    org, word = unique_org("fold-reach"), unique_word()
    ns_a, ns_b = f"fold-a-{uuid.uuid4().hex[:6]}", f"fold-b-{uuid.uuid4().hex[:6]}"
    text = f"The {word} vault code rotates every Monday."
    writer = mint_test_token(org=org, namespaces=[ns_a, ns_b], roles=["writer"])
    b_reader = mint_test_token(org=org, namespaces=[ns_b], roles=["viewer"], subject="bob")
    both = mint_test_token(org=org, namespaces=[ns_a, ns_b], roles=["viewer"], subject="ana")
    other = unique_org("fold-reach-other")
    body = {
        "org": org,
        "namespace": ns_b,
        "query": word,
        "search_mode": "lexical",
        "namespace_scope": "all_mine",
        "dedupe": True,
    }
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60) as c:
        await write_docs(c, org, {"a/vault.md": text}, namespace=ns_a, token=writer)
        await write_docs(c, org, {"b/vault.md": text}, namespace=ns_b, token=writer)
        await write_docs(c, other, {"b/vault-copy.md": text}, namespace=ns_b)
        unread = await post_op(c, "knowledge.search", body, b_reader)
        assert uris(unread) == ["b/vault.md"]
        assert "alternates" not in unread["results"][0]
        assert "dedupe_collapsed" not in unread
        assert ns_a not in str(unread) and "vault-copy" not in str(unread)
        read = await post_op(c, "knowledge.search", body, both)
        assert len(read["results"]) == 1
        (alt,) = read["results"][0]["alternates"]
        assert {alt["namespace"], read["results"][0]["namespace"]} == {ns_a, ns_b}
        assert read["dedupe_collapsed"] == {"same_text": 1}
        assert "vault-copy" not in str(read)
