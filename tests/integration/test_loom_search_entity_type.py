"""`search.query` with `entity_type` against the real tables: the memory section alone
answers, with the rows naming an entity of the type; a type past the set bound is checked
on the ranked hits and says so; and the page the memory section's cut names holds typed
rows alone.

The rows are written in this process through `memory.bulk_set` with the types an
extraction would give, as `test_facts_entity_types.py` does, and the searches run here
against the ClickHouse the server under test uses. Skips without LOOM_BASE_URL and
LOOM_CH_HOST.
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import pytest

from tests.integration._resources import unique_org

AGENT = "search-entity-type-test"
SKIPPED = {"results": [], "skipped": "entity_type"}
QUERY = "acme quarterly review notes"


@pytest.fixture(autouse=True)
async def _ch_client_connected():
    from server.core.ch import get_client

    ch = get_client()
    await ch.connect()
    yield
    await ch.disconnect()


async def _namespace(prefix: str, rows: dict[str, tuple[str, str | None]]) -> tuple[str, str]:
    """A namespace with the accepted type `account` and `rows`, each key's text and the
    type its one entity, the second word of the text, is given (None for none)."""
    from server.identity.api.models_namespace_catalog import NamespaceRegisterOntologyInput
    from server.identity.app.namespace_ontology import handle_namespace_register_ontology
    from server.memory.api.models_bulk import MemoryBulkSetInput, _BulkSetEntry
    from server.memory.app import after_write
    from server.memory.app.bulk_set import handle_memory_bulk_set

    org, ns = unique_org(prefix), f"{prefix}-{uuid.uuid4().hex[:8]}"
    await handle_namespace_register_ontology(
        NamespaceRegisterOntologyInput(
            org=org, namespace=ns, kind="entity_type", name="account", status="accepted"
        )
    )
    entries = [
        _BulkSetEntry(
            memory_key=key,
            value=text,
            entities=[text.split()[1]],
            entity_types={text.split()[1]: t} if t else None,
        )
        for key, (text, t) in rows.items()
    ]
    await handle_memory_bulk_set(
        MemoryBulkSetInput(org=org, namespace=ns, agent=AGENT, entries=entries),
    )
    await after_write.drain()
    assert await _type_rows(org, ns) == sum(1 for _, t in rows.values() if t)
    return org, ns


async def _type_rows(org: str, ns: str) -> int:
    """The namespace's type rows once the asynchronous projection inserted them, or what
    is there after 5 s."""
    from server.core.ch import get_client

    got = 0
    for _ in range(25):
        row = await get_client().query_one(
            "SELECT count() AS n FROM loom.entity_type_rows "
            "WHERE org = {org:String} AND namespace = {ns:String}",
            params={"org": org, "ns": ns},
        )
        got = int(row["n"]) if row else 0
        if got:
            break
        await asyncio.sleep(0.2)
    return got


async def _search(org: str, namespace: str, **fields: Any) -> dict[str, Any]:
    """`search.query` over `namespace` alone, with `explain`, which keeps the hits a
    leading answer would hold back: these tests compare whole hit lists."""
    from server.memory.api.models_loom_search import SearchInput
    from server.memory.app.loom_search.handler import handle_search

    asked = {"query": QUERY, "namespace_scope": "this", "explain": True, **fields}
    out = await handle_search(SearchInput(org=org, namespace=namespace, agent=AGENT, **asked))
    return out.model_dump()


def _keys(section: dict[str, Any]) -> list[str]:
    return [h["memory_key"] for h in section.get("results") or []]


async def test_only_the_memory_section_answers_with_the_typed_rows() -> None:
    """Fails when a section other than memory runs under the field, or when the memory
    section serves a row naming no entity of the type."""
    org, ns = await _namespace(
        "query-type",
        {
            "acme-review": ("about acme quarterly review notes", "account"),
            "initech-review": ("about initech quarterly review notes", None),
        },
    )
    assert sorted(_keys((await _search(org, ns))["memory"])) == [
        "acme-review",
        "initech-review",
    ]
    out = await _search(org, ns, entity_type="account")
    assert _keys(out["memory"]) == ["acme-review"]
    assert out["memory"]["type_check"] == {"ranked_only": [], "skipped": [], "partial": False}
    for name in ("knowledge", "profile", "conversations"):
        assert out[name] == SKIPPED, name
    legs = {leg["leg"]: leg for leg in out["coverage"]["legs"]}
    assert all(
        (leg["state"], leg.get("reason")) == ("skipped", "filtered_out")
        for name, leg in legs.items()
        if name != "memory"
    ), legs


@pytest.mark.parametrize("has_account", [True, False])
async def test_an_exact_key_uses_the_entities_of_the_unpublished_version(has_account: bool) -> None:
    """The matching row can be outside the vector window. Only its new entities count,
    even when the published copy still names an account."""
    from types import SimpleNamespace

    from server.memory.api.models_search import MemorySearchInput
    from server.memory.app import type_filter
    from server.memory.app.retrieval import gap_leg
    from server.memory.app.search import type_check
    from server.memory.app.search.key_match import _run_key_match_pool
    from server.memory.store.rows import build_embedding_row

    key = "billing/review"
    published = {"directory": ("about vendor monthly payments", "account")}
    if not has_account:
        published[key] = ("about vendor old payment terms", "account")
    org, ns = await _namespace("gap-type", published)
    vector = [0.1] * 3072
    row = build_embedding_row(
        org=org,
        namespace=ns,
        agent=AGENT,
        user_id="-",
        session_id="-",
        memory_key=key,
        memory_type="semantic",
        content_excerpt="New payment terms",
        entities=["vendor"] if has_account else [],
        embedding_model="m",
        embedding_dim=len(vector),
        embedding=vector,
        version=12,
    )
    inp = MemorySearchInput(
        org=org,
        namespace=ns,
        agent=AGENT,
        query=key,
        entity_type="account",
        key_match_mode="always",
        search_mode="semantic",
        top_k=1,
    )
    resolved = await type_filter.resolve_each(inp.org, [ns], str(inp.entity_type))
    scope = await type_check.settle(inp, resolved)
    if not has_account:
        # A large type checks the rows after ranking, without narrowing the leg.
        scope.names[ns] = None
    ctx = SimpleNamespace(
        input=inp,
        namespaces=[ns],
        all_hits=[],
        actual_work={},
        query_vec=vector,
        embedder=SimpleNamespace(model_name="m"),
        endpoint=None,
        query_shape="",
        overlays={ns: gap_leg.overlay([row], {(AGENT, "-", "-", key): 12})},
        type_scope=scope,
    )
    await _run_key_match_pool(ctx)
    assert [(h.memory_key, h.version) for h in ctx.all_hits] == [(key, 12)]
    kept = await type_check.enforce_entity_type(ctx, ctx.all_hits)
    assert [h.memory_key for h in kept] == ([key] if has_account else [])


async def test_a_canonical_serves_its_own_entities_with_its_version() -> None:
    from server.identity.app.request_scope import request_scope
    from server.memory.api.models_crud import MemoryGetInput
    from server.memory.app.handlers import handle_memory_get
    from server.memory.store import canonical_rows_by_ids

    org, ns = await _namespace(
        "canonical-type", {"guide": ("For acme renewals, check the current invoice.", "account")}
    )
    current = await handle_memory_get(
        MemoryGetInput(org=org, namespace=ns, agent=AGENT, memory_key="guide")
    )
    assert current.found and current.memory_id
    [canonical] = await canonical_rows_by_ids(org, [ns], [current.memory_id], scope=request_scope())
    assert (canonical.memory_key, canonical.version, canonical.entities) == (
        "guide",
        current.version,
        ("acme",),
    )


async def test_a_name_cannot_promote_an_untyped_row_over_the_requested_accounts() -> None:
    """The same key can be a lookup and a reference in an account's notes."""
    key = "payments/invoices/retry"
    name = "accounts/billing/limit"
    org, ns = await _namespace(
        "named-type",
        {
            key: ("about gateway delayed retries after a payment", None),
            name: ("about harbour monthly credit checks and payment dates", "account"),
            "invoices": (f"about sunrise read {key} on failures", "account"),
            "timeouts": (f"about estuary consult {key} for timeouts", "account"),
            "renewal": (f"about riverside check {name} before a renewal", "account"),
        },
    )
    assert _keys((await _search(org, ns, query=key))["memory"])[0] == key
    asked = {"entity_type": "account", "top_k": 1}
    named = (await _search(org, ns, query=name, **asked))["memory"]
    assert _keys(named) == [name]
    first = (await _search(org, ns, query=key, **asked))["memory"]
    allowed = {name, "invoices", "renewal", "timeouts"}
    assert len(_keys(first)) == 1 and set(_keys(first)) <= allowed
    page = first["cut"]["next"]["arguments"]
    assert page["entity_type"] == "account"
    remaining = allowed - set(_keys(first))
    await _cut_typed_page(org, page, remaining)
    # The client can also omit the filter and let the handle restore it.
    await _cut_typed_page(org, {k: v for k, v in page.items() if k != "entity_type"}, remaining)


async def _cut_typed_page(org: str, page: dict[str, Any], allowed: set[str]) -> None:
    """A budget cut must retain the filter with or without it in the continuation."""
    from server.core.errors import ValidationError
    from server.memory.api.models_loom_search import SearchInput
    from server.memory.app.loom_search import parked
    from server.memory.app.loom_search.handler import handle_search

    page_in = SearchInput.model_validate({"org": org, "agent": AGENT, **page})
    for _ in range(25):
        second = await handle_search(page_in)
        if second.memory and second.memory.get("abstain_code") != "page_expired":
            break
        await asyncio.sleep(0.2)
    keys = [h.memory_key for h in second._memory_hits]
    assert keys and set(keys) <= allowed
    checked = {"ranked_only": [], "skipped": [], "partial": False}
    assert second.memory["type_check"] == checked
    cut = await parked.park(
        op="search.query", auth=None, input=page_in, result=second, kept=0, dropped=len(keys)
    )
    assert cut is not None
    args = {"org": org, **cut.arguments}
    for supplied in ({}, {"entity_type": "account"}):
        result = await handle_search(SearchInput.model_validate({**args, **supplied}))
        assert [h.memory_key for h in result._memory_hits] == keys
        assert result.memory["type_check"] == checked
    with pytest.raises(ValidationError, match="entity_type cannot change between pages"):
        await handle_search(SearchInput.model_validate({**args, "entity_type": "service"}))


async def test_a_type_past_the_set_bound_is_checked_on_the_ranked_hits_on_every_page() -> None:
    """The type covers more entities than a leg binds, so the legs read every row and the
    check decides. Fails when the answer does not say so, or when the first page or the
    page its cut names serves a row naming no entity of the type."""
    from server.core.ch import get_client
    from server.memory.app.type_filter import TYPE_SET_MAX
    from server.memory.store import entity_type_rows

    typed = [f"acme-{i}" for i in range(4)]
    org, ns = await _namespace(
        "query-type-pages",
        {
            **{
                key: (f"about acme quarterly review notes {i}", "account")
                for i, key in enumerate(typed)
            },
            **{
                f"initech-{i}": (f"about initech quarterly review notes {i}", None)
                for i in range(4)
            },
        },
    )
    # The type rows of more accounts than a leg binds, with no memory row behind them.
    await entity_type_rows.insert_rows(
        get_client(),
        [
            {
                "org": org,
                "namespace": ns,
                "entity": f"acct-{i}",
                "entity_type": "account",
                "memory_id": uuid.uuid4(),
                "user_id": "-",
                "content_sha256": "0" * 64,
                "agent": AGENT,
                "session_id": "-",
                "memory_key": f"acct-{i}",
            }
            for i in range(TYPE_SET_MAX + 1)
        ],
    )
    # The query ranks the untyped rows first: only the check keeps them out.
    asked = {"query": "initech quarterly review notes", "entity_type": "account", "top_k": 2}
    first = (await _search(org, ns, **asked))["memory"]
    assert first["type_check"]["ranked_only"] == [ns]
    assert (
        f"entity_type checked on ranked hits in {ns}: its legs read every type, so fewer hits "
        "may show" in first["score_explanation"]
    )
    served = _keys(first)
    assert len(served) == 2 and set(served) <= set(typed)
    page = first["cut"]["next"]["arguments"]
    # The page is parked by an insert the first call does not wait for.
    for _ in range(25):
        second = (await _search(org, **page))["memory"]
        if second.get("abstain_code") != "page_expired":
            break
        await asyncio.sleep(0.2)
    assert _keys(second) and set(_keys(second)) <= set(typed) - set(served)
    assert second["type_check"] == first["type_check"]
