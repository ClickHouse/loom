"""Card example questions on the test's own ClickHouse, through the real HTTP transport in
this process on a server that requires a token: an example's expected call and property
run in the card probe as a plain reader, a failed one flags the card with its reason and
lists a `card_probe_failing` contract incident until it is fixed; an expected call whose
arguments its op refuses is refused with its field and stores nothing; the probe's Hit@1
is the share of examples whose catalogue search, run by a viewer, ranks the card first;
with the embedder down every example is `unknown`, with no place, and flags nothing; and
a viewer of another namespace sees neither the card nor its probe."""

from __future__ import annotations

import asyncio
import time
from typing import Any

import pytest

from tests.integration._resources import unique_org
from tests.integration.test_catalog import _chat_source, _token
from tests.integration.test_catalog import served as served  # the fixture

FOUND = "escalation thread"
REASONS = {"", "min_hits", "from_source", "contains"}


async def _call(client: Any, bearer: str, op: str, body: dict[str, Any]) -> Any:
    return await client.post(
        f"/v1/{op}", json=body, headers={"Authorization": f"Bearer {bearer}"}, timeout=60.0
    )


async def _update(client: Any, bearer: str, org: str, ns: str, examples: Any) -> Any:
    body = {"org": org, "namespace": ns, "name": "chat", "examples": examples}
    return await _call(client, bearer, "knowledge.source.update", body)


async def _card(client: Any, bearer: str, org: str, ns: str) -> dict[str, Any]:
    r = await _call(client, bearer, "knowledge.catalog", {"org": org, "namespace": ns})
    assert r.status_code == 200, r.text[:500]
    [card] = r.json()["sources"]
    return card


async def _probed(client: Any, bearer: str, org: str, ns: str, *, failing: bool) -> Any:
    """The card once its newest probe says `failing`, polled for up to 30 seconds."""
    deadline = time.monotonic() + 30
    while True:
        card = await _card(client, bearer, org, ns)
        if card["probe"] is not None and card["probe"]["failing"] is failing:
            return card
        assert time.monotonic() < deadline, f"no probe with failing={failing}: {card}"
        await asyncio.sleep(0.2)


async def _contract(org: str) -> list[tuple[str, str]]:
    from server.knowledge.app import catalog

    rows = await catalog.contract_incidents(org, scope="", scope_params={}, limit=10)
    return [(str(r["reason"]), str(r["detail"])) for r in rows]


def _search_call(top_k: int) -> dict[str, Any]:
    return {"op": "knowledge.search", "arguments": {"top_k": top_k}}


async def test_expected_calls_and_properties_run_in_the_probe_and_flag_until_fixed(
    served: Any, mint_test_token: Any
) -> None:
    org, ns = unique_org("card-questions"), "support"
    await _chat_source(org, ns)
    admin = _token(mint_test_token, org, ns, "admin")
    viewer = _token(mint_test_token, org, ns, "viewer")
    missing = {"op": "knowledge.get", "arguments": {"source_uri": "slack://T1/C1/0.000000"}}
    examples = [
        {
            "query": FOUND,
            "expected_call": _search_call(3),
            "expected_property": {"min_hits": 1, "contains": "ESCALATION"},
        },
        {"query": "the missing thread", "expected_call": missing},
        {"query": FOUND, "expected_property": {"contains": "zzqx"}},
    ]
    r = await _update(served, admin, org, ns, examples)
    assert r.status_code == 200, r.text[:500]

    card = await _probed(served, viewer, org, ns, failing=True)
    results = [(e["outcome"], e["reason"]) for e in card["probe"]["examples"]]
    assert results == [("ok", ""), ("no_hit", "min_hits"), ("no_hit", "contains")]
    assert card["examples"][1]["expected_call"] == missing
    assert ("card_probe_failing", "2 of 3 examples failed") in await _contract(org)

    examples[1]["expected_call"] = {
        "op": "knowledge.list",
        "arguments": {"uri_prefix": ["slack://T1/C1/"], "limit": 5},
    }
    examples[2]["expected_property"] = {"contains": "escalation"}
    r = await _update(served, admin, org, ns, examples)
    assert r.status_code == 200, r.text[:500]
    card = await _probed(served, viewer, org, ns, failing=False)
    assert [e["outcome"] for e in card["probe"]["examples"]] == ["ok"] * 3
    assert all(reason != "card_probe_failing" for reason, _ in await _contract(org))


async def test_arguments_an_op_refuses_store_nothing(served: Any, mint_test_token: Any) -> None:
    org, ns = unique_org("card-questions-refused"), "support"
    await _chat_source(org, ns)
    admin = _token(mint_test_token, org, ns, "admin")
    no_address = {"query": "q", "expected_call": {"op": "knowledge.get", "arguments": {}}}
    r = await _update(served, admin, org, ns, [no_address])
    assert r.status_code == 422, r.text[:500]
    detail = r.json()["detail"]
    assert (detail["code"], detail["reason"], detail["field"]) == (
        "BAD_CONFIG",
        "example_call_arguments",
        "examples[0].expected_call.arguments",
    )
    reserved = {
        "query": "q",
        "expected_call": {"op": "knowledge.search", "arguments": {"namespaces": ["x"]}},
    }
    r = await _update(served, admin, org, ns, [reserved])
    assert r.status_code == 422 and "namespaces" in r.text, r.text[:500]
    assert (await _card(served, admin, org, ns))["examples"] == []


async def test_hit_at_1_is_the_share_of_examples_whose_catalogue_search_ranks_the_card_first(
    served: Any, mint_test_token: Any
) -> None:
    from server.knowledge.app import catalog_section
    from server.knowledge.domain.catalog_card import card_uri

    org, ns = unique_org("card-questions-rank"), "support"
    await _chat_source(org, ns)
    assert await catalog_section.refresh_index(org, ns)
    admin = _token(mint_test_token, org, ns, "admin")
    viewer = _token(mint_test_token, org, ns, "viewer")
    queries = ["chat", FOUND, "zzqx qqzv vvkj"]
    r = await _update(served, admin, org, ns, [{"query": q} for q in queries])
    assert r.status_code == 200, r.text[:500]
    deadline = time.monotonic() + 30
    while (card := await _card(served, viewer, org, ns))["probe"] is None:
        assert time.monotonic() < deadline, card
        await asyncio.sleep(0.2)

    ranks: list[int] = []
    for query in queries:
        body = {
            "org": org,
            "namespace": ns,
            "query": query,
            "sections": ["catalog"],
            "top_k": 10,
            "namespace_scope": "this",
        }
        r = await _call(served, viewer, "search.query", body)
        assert r.status_code == 200, r.text[:500]
        legs = {leg["leg"]: leg["state"] for leg in r.json()["coverage"]["legs"]}
        assert legs["catalog"] == "searched", legs  # the embedder ranked every card
        # The card's first hit, its own or an item's: each is addressed at the card.
        hits = r.json()["catalog"]["results"]
        ours = [i for i, h in enumerate(hits, 1) if h["source_uri"] == card_uri(ns, "chat")]
        ranks.append(ours[0] if ours else 0)
    probe = card["probe"]
    assert [e["card_rank"] for e in probe["examples"]] == ranks
    assert ranks[0] == 1  # the question names the card
    assert probe["hit_at_1"] == round(ranks.count(1) / len(ranks), 3)


async def test_an_embedder_outage_leaves_every_example_unknown_and_unranked(
    served: Any, mint_test_token: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an example whose search could not embed its question flags the card, or
    when the catalogue search that served only the cards a question names records a place,
    which would put Hit@1 at 0 until the next probe."""
    from server.embedding import get_embedder
    from server.knowledge.app import catalog_section

    org, ns = unique_org("card-questions-down"), "support"
    await _chat_source(org, ns)
    assert await catalog_section.refresh_index(org, ns)
    admin = _token(mint_test_token, org, ns, "admin")

    async def down(*_: Any, **__: Any) -> Any:
        raise RuntimeError("embedder down")

    embedder = get_embedder()
    monkeypatch.setattr(embedder, "embed", down)
    monkeypatch.setattr(embedder, "embed_many", down)
    examples = [
        {"query": "an escalation thread while the embedder is down"},
        {"query": "a thread to search while it is down", "expected_call": _search_call(2)},
    ]
    r = await _update(served, admin, org, ns, examples)
    assert r.status_code == 200, r.text[:500]
    card = await _probed(served, admin, org, ns, failing=False)
    assert [e["outcome"] for e in card["probe"]["examples"]] == ["unknown"] * 2
    assert [e["card_rank"] for e in card["probe"]["examples"]] == [None, None]
    assert card["probe"]["hit_at_1"] is None
    assert all(reason != "card_probe_failing" for reason, _ in await _contract(org))


async def test_a_viewer_of_another_namespace_sees_no_card_or_probe(
    served: Any, mint_test_token: Any
) -> None:
    org, ns = unique_org("card-questions-scope"), "support"
    await _chat_source(org, ns)
    admin = _token(mint_test_token, org, ns, "admin")
    r = await _update(served, admin, org, ns, [{"query": FOUND, "expected_call": _search_call(2)}])
    assert r.status_code == 200, r.text[:500]
    await _probed(served, admin, org, ns, failing=False)
    other = _token(mint_test_token, org, "billing", "viewer")
    r = await _call(served, other, "knowledge.catalog", {"org": org, "namespace": "billing"})
    assert r.status_code == 200, r.text[:500]
    assert r.json()["sources"] == [] and "escalation" not in r.text
    r = await _call(served, other, "knowledge.catalog", {"org": org, "namespace": ns})
    assert r.status_code in (403, 404), r.text[:500]
    assert "escalation" not in r.text
    # The probe keeps outcomes, reasons and places alone.
    card = await _card(served, admin, org, ns)
    for result in card["probe"]["examples"]:
        assert set(result) == {"example", "outcome", "reason", "card_rank"}
        assert result["reason"] in REASONS or result["reason"].startswith("call_refused:")
