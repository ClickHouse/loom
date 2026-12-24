"""Entity resolution and the suggestion pass on the real schema, in this process: a key and
a declared alias resolve strongly while a name-only mention gets at most its best
suggestions and no record; holders of one verified key from two origins join while
display-name twins stay apart with one suggestion; a tied alias resolves by the
mentioning item's facet; the blocking read of many names serves each name what a read
of it alone does, and the windows prune on `idx_version`; a mention's shut pairs are read
once each and its next best candidates open in their places; an aged-out suggestion
leaves no version behind under FINAL, merges stopped; and a user erasure leaves no pair
row in the user's census.

A defect these fail on: a statement the server refuses or answers differently from the
unit tests' fakes (`LIMIT BY`, the composite window position, the tuple key read, the
shut read's enum and nullable tests and its `DISTINCT`, the age-out's `transform`), a
name that resolves, a verified join that does not, a pool cut per batch, a full window
scan, and a pair row an erasure leaves.

Skips without LOOM_CH_HOST.
"""

from __future__ import annotations

import time
from collections.abc import Iterator
from typing import Any

import pytest

from server.auth import machines
from server.auth.context import current_auth_var
from server.auth.jwt import AuthInfo
from server.core import keyed_hash
from server.core.datetimes import naive_utc_now_ms
from server.erasure.store import census, steps_ledgers
from server.knowledge.app import item_links_write
from server.knowledge.domain.facets import FacetValue
from server.knowledge.domain.item_links import Authority, Basis, ItemRef, LinkAssertion, Writer
from server.knowledge.store import document_facets
from server.knowledge.store import item_links as link_store
from server.memory.app import entity_read, entity_records, entity_suggest_pass
from server.memory.domain.entity_kinds import (
    EntitySpec,
    MatchKeySpec,
    TieRule,
    pair_ends,
    record_input,
)
from server.memory.domain.entity_suggest import PairEvidence, PairRow, name_query_keys
from server.memory.domain.provenance import cli_actor
from server.memory.store import entity_pairs
from server.memory.store import entity_records as store
from server.operations.base import Role
from tests.integration import _in_process
from tests.integration._resources import unique_org
from tests.integration._versions_kept import versions_kept

pytestmark = pytest.mark.asyncio

SERVICE = EntitySpec(
    key_pattern="[a-z][a-z0-9-]{1,62}",
    names=["title"],
    match_keys=[MatchKeySpec(name="handle")],
    context=["partition"],
    tie_rule=TieRule(context="partition"),
)
CATALOG = "catalog:inventory/services"
WRITER = Writer(actor="process:extractor", source_class="derived")


@pytest.fixture
def writable(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """The fleet's and the link writers' gates open (their own tests check them), a test
    entity hash key, and no settle margin, so a pass reads the rows the case just wrote."""

    async def opened(*_: Any) -> bool:
        return True

    monkeypatch.setattr(machines, "fleet_at_cached", opened)
    monkeypatch.setattr(entity_read, "fleet_at_cached", opened)
    monkeypatch.setattr(item_links_write, "links_open", opened)
    monkeypatch.setattr(keyed_hash, "_label_keys", {})
    monkeypatch.setattr(entity_suggest_pass, "SETTLE_SECONDS", 0)
    keyed_hash.set_entity_key(b"k" * keyed_hash.ENTITY_KEY_BYTES)
    yield


def register_kind(ch_client: Any, org: str, ns: str) -> None:
    ch_client.insert(
        "loom.namespace_ontology",
        [[org, ns, "entity_type", "service", "accepted", SERVICE.model_dump_json()]],
        column_names=["org", "namespace", "kind", "name", "status", "entity_spec"],
    )


def service(org: str, key: str, **fields: Any) -> Any:
    return record_input(org, "service", SERVICE, key=key, **fields)


async def put(org: str, ns: str, *records: Any, origin: str = CATALOG) -> None:
    await entity_records.put_records(
        org,
        ns,
        "service",
        origin,
        list(records),
        actor=cli_actor("entity-import"),
        source_class="external",
    )


async def mention(org: str, ns: str, owner: str, *addresses: str) -> None:
    """`owner`'s `mentions` links to each of `addresses`, as an extractor writes them."""
    item, at = ItemRef(org, ns, owner, 1), naive_utc_now_ms()
    await link_store.insert_links(
        [
            link_store.link_row(
                item,
                LinkAssertion("mentions", owner, a, Basis.STATED, Authority.LEAD, "person:ada"),
                WRITER,
                asserted_at=at,
                version=time.time_ns(),
            )
            for a in addresses
        ]
    )


async def as_viewer(org: str, ns: str, read: Any) -> Any:
    held = current_auth_var.set(
        AuthInfo(
            subject="ana", org=org, namespaces=[ns], roles=[Role.VIEWER], is_service_account=False
        )
    )
    try:
        return await read
    finally:
        current_auth_var.reset(held)


def suggestions(ch_client: Any, org: str) -> list[dict[str, Any]]:
    return list(
        ch_client.query(
            "SELECT left_address, right_address, toString(pair_kind) AS pair_kind, "
            "toString(state) AS state, co_mentions, actor, source_class "
            "FROM loom.entity_pairs FINAL WHERE org = {org:String} AND decision_id = ''",
            parameters={"org": org},
        ).named_results()
    )


@pytest.mark.usefixtures("writable")
async def test_keys_and_aliases_resolve_strongly_and_a_name_gets_only_suggestions(
    ch_client: Any,
) -> None:
    org, ns = unique_org("entity-resolution"), "eng"
    register_kind(ch_client, org, ns)
    name = "entity:service/billing api"
    twins = [
        "Billing API",
        "billing-api",
        "billing_api",
        "BILLING API",
        "billing  api",
        "Billing-API",
    ]
    async with _in_process.stores() as ch:
        await put(
            org,
            ns,
            service(org, "billing", names=["Ledger"], aliases=["entity:service/payments"]),
            *(service(org, f"svc-{i}", names=[n]) for i, n in enumerate(twins)),
        )
        await mention(
            org, ns, "kb://docs/a.md", "entity:service/billing", "entity:service/payments", name
        )
        done = await entity_suggest_pass.namespace_pass(ch, org, ns)
        got = await as_viewer(
            org,
            ns,
            entity_read.resolve_links(
                org,
                [
                    entity_read.MentionRef(a, ns, "kb://docs/a.md")
                    for a in ("entity:service/billing", "entity:service/payments", name)
                ],
            ),
        )
    exact = entity_read.Resolution(("entity:service/billing",), "strong", "exact")
    assert got == [exact, exact, entity_read.SUGGESTED]
    assert done.mentions == 3 and done.records == len(twins) + 1
    rows = suggestions(ch_client, org)
    named = [r for r in rows if name in (r["left_address"], r["right_address"])]
    assert len(named) == 4 and {r["pair_kind"] for r in named} == {"mention_record"}
    assert {(r["actor"], r["source_class"]) for r in rows} == {
        ("process:entity-resolution", "derived")
    }
    async with _in_process.stores() as ch:
        again = await entity_suggest_pass.namespace_pass(ch, org, ns)
    assert (again.mentions, again.records, again.opened, again.refreshed) == (0, 0, 0, 0)


@pytest.mark.usefixtures("writable")
async def test_holders_from_two_origins_join_and_display_name_twins_get_one_suggestion(
    ch_client: Any,
) -> None:
    org, ns = unique_org("entity-resolution"), "eng"
    register_kind(ch_client, org, ns)
    chat = service(org, "ada-chat", names=["Ada"], match_values={"handle": ["ada-l"]})
    code = service(org, "ada-code", names=["Ada"], match_values={"handle": ["ada-l"]})
    [handle] = chat.lookup_aliases
    async with _in_process.stores() as ch:
        await put(org, ns, chat, origin="stream:chat")
        await put(org, ns, code, origin="stream:code")
        await put(
            org,
            ns,
            service(org, "ledger", names=["Ledger Service"]),
            service(org, "ledger-v2", names=["ledger-service"]),
        )
        await mention(
            org, ns, "kb://docs/b.md", "entity:service/ledger", "entity:service/ledger-v2"
        )
        await entity_suggest_pass.namespace_pass(ch, org, ns)
        [joined] = await as_viewer(
            org, ns, entity_read.resolve_links(org, [entity_read.MentionRef(handle)])
        )
    assert joined == entity_read.Resolution(
        ("entity:service/ada-chat", "entity:service/ada-code"), "strong", "verified"
    )
    assert [
        (r["left_address"], r["right_address"], r["pair_kind"], r["co_mentions"])
        for r in suggestions(ch_client, org)
    ] == [("entity:service/ledger", "entity:service/ledger-v2", "record_record", 1)]


@pytest.mark.usefixtures("writable")
async def test_a_tied_alias_resolves_by_the_mentioning_items_facet(ch_client: Any) -> None:
    org, ns = unique_org("entity-resolution"), "eng"
    register_kind(ch_client, org, ns)
    owners = {"eu": "kb://docs/eu.md", "us": "kb://docs/us.md"}
    async with _in_process.stores():
        await put(
            org,
            ns,
            *(
                service(
                    org,
                    f"billing-{part}",
                    aliases=["entity:service/billing"],
                    attributes={"partition": part},
                )
                for part in owners
            ),
        )
        await document_facets.insert_facets(
            [
                document_facets.facet_row(
                    ItemRef(org, ns, uri, 1),
                    WRITER,
                    FacetValue("partition", part, "keyword"),
                    version=time.time_ns(),
                )
                for part, uri in owners.items()
            ]
        )
        got = await as_viewer(
            org,
            ns,
            entity_read.resolve_links(
                org,
                [
                    entity_read.MentionRef("entity:service/billing", ns, uri)
                    for uri in (*owners.values(), "kb://docs/none.md")
                ],
            ),
        )
    assert got == [
        entity_read.Resolution(
            ("entity:service/billing-eu",), "strong", "exact", "context:partition"
        ),
        entity_read.Resolution(
            ("entity:service/billing-us",), "strong", "exact", "context:partition"
        ),
        entity_read.Resolution(
            ("entity:service/billing-eu", "entity:service/billing-us"), "lead", "tied"
        ),
    ]


@pytest.mark.usefixtures("writable")
async def test_a_batched_pool_read_serves_each_name_what_a_read_of_it_alone_does(
    ch_client: Any,
) -> None:
    org, ns = unique_org("entity-resolution"), "eng"
    register_kind(ch_client, org, ns)
    words = ["billing", "ledger", "search", "payments", "gateway", "api"]
    names = [f"{words[i % 6]} {words[i % 5]} {i}" for i in range(40)]
    async with _in_process.stores():
        await put(org, ns, *(service(org, f"svc-{i:02}", names=[n]) for i, n in enumerate(names)))
        await mention(org, ns, "kb://docs/c.md", "entity:service/billing")
        queries = [name_query_keys([w]) for w in (*words, "nothing")]
        together = await store.by_name_keys(org, ns, "service", queries, history_days=30, pool=3)
        alone = [
            (await store.by_name_keys(org, ns, "service", [q], history_days=30, pool=3))[0]
            for q in queries
        ]
    assert together == alone and all(together[:-1]) and together[-1] == []
    assert all(len(pool) == 3 for pool in together[:-1])

    def explain(sql: str, **params: Any) -> str:
        return "\n".join(
            str(r[0])
            for r in ch_client.query(f"EXPLAIN indexes = 1 {sql}", parameters=params).result_rows
        )

    window = {"org": org, "ns": ns, "v": 1, "upto": time.time_ns(), "limit": 10}
    plan = explain(store._CHANGED_SINCE, **window, kind="", key="")
    assert "idx_version" in plan, plan
    plan = explain(link_store.MENTION_FORMS_SINCE, **window, address="")
    assert "idx_version" in plan, plan


@pytest.mark.usefixtures("writable")
async def test_a_mentions_shut_pairs_are_read_once_each_and_the_next_best_open(
    ch_client: Any,
) -> None:
    """Of a mention's pairs, the shut read serves a dropped suggestion under a decision, a
    decided suggestion and a decision with no suggestion, each once, and leaves out an open
    suggestion and a revoked decision; a pass then opens the next best records in the
    places the shut pairs would have taken."""
    org, ns = unique_org("entity-resolution"), "eng"
    register_kind(ch_client, org, ns)
    name, now = "entity:service/billing api", naive_utc_now_ms()

    def ends(c: str) -> tuple[str, str]:
        return pair_ends(name, f"entity:service/billing-{c}")

    def row(c: str, state: str, decision: str = "", **fields: Any) -> dict[str, Any]:
        e = PairEvidence("service", *ends(c), "mention_record", 1.0)
        return entity_pairs.pair_row(
            org,
            ns,
            e,
            co_mentions=0,
            opened_at=now,
            version=time.time_ns(),
            actor="process:entity-resolution",
            source_class="derived",
            state=state,
        ) | {"decision_id": decision, **fields}

    async with _in_process.stores() as ch:
        await put(
            org, ns, *(service(org, f"billing-{c}", names=["Billing API"]) for c in "abcdefg")
        )
        await entity_pairs.insert(
            [
                row("a", "dropped", reason="outranked"),
                row("a", "different", "d1"),
                row("b", "decided"),
                row("c", "different", "d2"),
                row("d", "open"),
                row("e", "same", "d3", revoked_at=now, revoked_by="human:dana@example.com"),
            ]
        )
        served = await entity_pairs._by_ends(
            entity_pairs.SHUT_NAMING, org, ns, "service", [name], 50, ch
        )
        paged = await entity_pairs.shut_naming(org, ns, "service", [name], per_end=1, ch=ch)
        await mention(org, ns, "kb://docs/d.md", name)
        await entity_suggest_pass.namespace_pass(ch, org, ns)
    shut = [ends(c) for c in "abc"]
    assert sorted((str(r["left_address"]), str(r["right_address"])) for r in served) == shut
    assert paged == set(shut)
    assert {
        r["right_address"]: r["state"]
        for r in suggestions(ch_client, org)
        if r["pair_kind"] == "mention_record"
    } == {
        "entity:service/billing-a": "dropped",
        "entity:service/billing-b": "decided",
        **{f"entity:service/billing-{c}": "open" for c in "defg"},
    }


@pytest.mark.usefixtures("writable")
async def test_an_aged_out_suggestion_leaves_no_version_under_final(ch_client: Any) -> None:
    """An older `open` version in its own part, merges paused until the delete is
    pending, does not come back once the dropped version over it ages out: the delete
    reaches every version to its cut."""
    org, ns = unique_org("entity-resolution"), "eng"
    e = PairEvidence("service", "entity:service/a", "entity:service/b", "record_record", 0.9)
    old = time.time_ns() - 100 * 86_400 * 10**9

    def version(state: str, v: int) -> dict[str, Any]:
        return entity_pairs.pair_row(
            org,
            ns,
            e,
            co_mentions=0,
            opened_at=naive_utc_now_ms(),
            version=v,
            actor="process:entity-resolution",
            source_class="derived",
            state=state,
        )

    async with _in_process.stores() as ch, versions_kept(org, "loom.entity_pairs"):
        await entity_pairs.insert([version("open", old - 1)])
        await entity_pairs.insert([version("dropped", old)])
        cuts = await entity_pairs.expired_dropped(org, ns, keep_days=90, limit=10)
        await entity_pairs.delete_suggestions(org, ns, cuts)
        left = await entity_pairs.rows_of_pairs(org, ns, "service", [e.ends], ch=ch)
    assert [(c.left, c.right, c.version) for c in cuts] == [(e.left, e.right, old)]
    assert left == []


async def test_a_user_erasure_leaves_no_pair_row_in_the_users_census(ch_client: Any) -> None:
    org, ns = unique_org("entity-resolution"), "eng"
    e = PairEvidence("service", "entity:service/a", "entity:service/b", "record_record", 1.0)
    row = entity_pairs.pair_row(
        org,
        ns,
        e,
        co_mentions=0,
        opened_at=naive_utc_now_ms(),
        version=time.time_ns(),
        actor="human:dana@example.com",
        source_class="direct",
        state="same",
        reason="one service",
    ) | {"decision_id": "d1", "keep": e.left}
    spellings = ["dana@example.com"]
    async with _in_process.stores() as ch:
        await entity_pairs.insert([row])
        before = await census.table_residue(
            org, "user_id", spellings[0], ch=ch, contact_keys=[], spellings=spellings
        )
        assert await steps_ledgers.scrub_entity_pairs_by_user(org, spellings) == 1
        after = await census.table_residue(
            org, "user_id", spellings[0], ch=ch, contact_keys=[], spellings=spellings
        )
        [kept] = [
            r
            for r in await entity_pairs.decisions_among(org, "service", [(ns, list(e.ends))], ch=ch)
            if r.decision_id == "d1"
        ]
    assert (before["loom.entity_pairs"], after["loom.entity_pairs"]) == (1, 0)
    assert isinstance(kept, PairRow) and (kept.state, kept.reason) == ("same", "")
