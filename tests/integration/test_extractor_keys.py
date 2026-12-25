"""A source extractor's key outputs against a ClickHouse server, through the profile,
sync write, search and preview calls in this process: an extractor with a `mention` and a
`key` output gives the sync's write of an item the key `error_code:62` on the chunk that
holds "error 62" and a `mentions` link to `entity:error_code/62`, and its record the
profile's `keys` digest; an item that holds 621 is keyed 621 and one that holds 62
otherwise is not keyed; a search for "62" under the key kind finds the first item alone,
through the exact-key leg, and never another org's; and a dry run lists the keys a write
would store and writes nothing.

A defect these fail on: a chunk insert that drops its keys, a key from a number no
extractor matched, a record that misses the `keys` digest, a key kind read as a source
kind or matched against another item's or org's keys, a digit-only term sent to the
exact-key leg with no key kind, and a preview that writes a chunk, link, record or rule
row. Skips without LOOM_CH_HOST."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterator
from datetime import UTC, datetime
from typing import Any

import pytest

from server.auth.context import current_auth_var
from server.auth.jwt import AuthInfo
from server.knowledge.api.models_knowledge import KnowledgeSearchInput
from server.knowledge.app import (
    item_links_read,
    item_links_write,
    links_expand,
    source_profile,
    source_sync,
)
from server.knowledge.app.knowledge_search import handle_knowledge_search
from server.knowledge.domain.source_profile import KEYS_CLASS, SourceProfile, class_digests
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR, KnowledgeSource
from server.knowledge.store import item_links as store
from server.knowledge.store import sources as sources_store
from server.memory.domain.provenance import pipeline_actor
from server.operations.base import Role
from tests.integration._in_process import drain, stores
from tests.integration._resources import unique_org
from tests.integration._sources import seed_source

pytestmark = pytest.mark.usefixtures("ch_target_required")

NS = "eng"
NAME = "tickets"
ERROR_CODES: dict[str, Any] = {
    "id": "error_codes",
    "pattern": r"\berror (?P<code>[0-9]{1,5})\b",
    "address": {"template": "error:{code}", "context": "none"},
    "output": [
        {"type": "mention", "entity_kind": "error_code", "capture": "code"},
        {"type": "key", "kind": "error_code", "capture": "code"},
    ],
}
PROFILE = SourceProfile.model_validate({"extractors": [ERROR_CODES]})
A = "https://tracker.example.com/acme/41"
B = "https://tracker.example.com/acme/42"
C = "https://tracker.example.com/acme/43"
TEXTS = {A: "The deploy failed with error 62.", B: "It stopped at error 621.", C: "62 apples."}
WRITTEN = ("loom.chunks", "loom.item_links", "loom.item_derivations")


@pytest.fixture
def gate_open(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Every live replica runs the link writers and reads the link tables."""

    async def opened(*_: Any) -> bool:
        return True

    monkeypatch.setattr(item_links_write, "links_open", opened)
    monkeypatch.setattr(item_links_write, "may_hold_rows", opened)
    monkeypatch.setattr(item_links_read, "fleet_at_cached", opened)
    monkeypatch.setattr(links_expand, "fleet_at_cached", opened)
    yield


async def _as[T](org: str, role: Role, call: Callable[[], Awaitable[T]]) -> T:
    """`call()` awaited as a service account of `org` with `role` in NS."""
    caller = AuthInfo(
        subject="ops@example.com", org=org, namespaces=(NS,), roles=(role,), is_service_account=True
    )
    token = current_auth_var.set(caller)
    try:
        return await call()
    finally:
        current_auth_var.reset(token)


async def _source(ch_client: Any, org: str) -> KnowledgeSource:
    seed_source(ch_client, org, NS, NAME)
    src = await sources_store.get_source(org, NS, NAME)
    assert src is not None
    return src


async def _synced(src: KnowledgeSource, uri: str, content: str) -> None:
    """`uri` written as the source's sync writes an item, its links derived."""
    item = {"id": uri.rsplit("/", 1)[-1], "name": "Ticket", "modifiedTime": _now()}
    with pipeline_actor(SYNC_WORKER_ACTOR):
        assert await source_sync.write_document(src, item, uri, content, ingested_format="")
    await drain()


def _now() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat()


async def _search(org: str, query: str, kinds: list[str]) -> dict[str, list[str]]:
    """Each hit of a `knowledge.search` of NS by a reader of `org`, by address: the keys
    it matched."""
    asked = KnowledgeSearchInput(
        org=org,
        namespace=NS,
        namespace_scope="this",
        query=query,
        kinds=kinds,
        top_k=10,
        collapse_sections=False,
    )
    out = await _as(org, Role.VIEWER, lambda: handle_knowledge_search(asked))
    return {h.source_uri: list(h.keys_matched) for h in out.results}


def _chunk_keys(ch_client: Any, org: str) -> dict[str, list[str]]:
    rows = ch_client.query(
        "SELECT source_uri, arraySort(groupUniqArrayArray(keys)) AS keys FROM loom.chunks "
        "WHERE org = {org:String} AND namespace = {ns:String} GROUP BY source_uri",
        parameters={"org": org, "ns": NS},
    ).named_results()
    return {r["source_uri"]: list(r["keys"]) for r in rows}


def _counts(ch_client: Any, org: str) -> dict[str, int]:
    tables = (*WRITTEN, "loom.knowledge_source_rules")
    return {
        t: int(
            ch_client.query(
                f"SELECT count() FROM {t} WHERE org = {{org:String}}", parameters={"org": org}
            ).result_rows[0][0]
        )
        for t in tables
    }


async def test_a_sync_write_keys_the_matching_chunk_and_mentions_the_entity(
    ch_client: Any, gate_open: None
) -> None:
    org = unique_org("keys-write")
    async with stores():
        src = await _source(ch_client, org)
        await _as(org, Role.ADMIN, lambda: source_profile.apply(src, PROFILE))
        for uri, text in TEXTS.items():
            await _synced(src, uri, text)
        owned = (await store.live_owned(org, NS, [A]))[A]
        record = (await store.derivation_records(org, NS, [A]))[A]
    assert _chunk_keys(ch_client, org) == {A: ["error_code:62"], B: ["error_code:621"], C: []}
    assert [(r.relation, r.to_address) for r in owned.values() if not r.removed] == [
        ("mentions", "entity:error_code/62")
    ]
    digest = class_digests(PROFILE, (KEYS_CLASS,))[KEYS_CLASS]
    assert record.state == "current" and f"{KEYS_CLASS}={digest}" in record.profile_digest.split(
        ";"
    )


async def test_a_key_kind_finds_the_item_through_the_key_leg_and_no_other(
    ch_client: Any, gate_open: None
) -> None:
    """ "62" under `error_code` answers the item that failed with error 62 alone, its hit
    matched on `error_code:62`, and never the item of error 621, the one of 62 apples or
    another org's item of the same text; with no key kind no hit matches a key."""
    org, other = unique_org("keys-search"), unique_org("keys-search-other")
    elsewhere = "https://tracker.example.com/acme/44"
    async with stores():
        src = await _source(ch_client, org)
        await _as(org, Role.ADMIN, lambda: source_profile.apply(src, PROFILE))
        for uri, text in TEXTS.items():
            await _synced(src, uri, text)
        theirs = await _source(ch_client, other)
        await _as(other, Role.ADMIN, lambda: source_profile.apply(theirs, PROFILE))
        await _synced(theirs, elsewhere, TEXTS[A])
        keyed = await _search(org, "62", ["error_code"])
        unkeyed = await _search(org, "62", [])
        their_keyed = await _search(other, "62", ["error_code"])
    assert keyed == {A: ["error_code:62"]}
    assert A in unkeyed and all(keys == [] for keys in unkeyed.values())
    assert their_keyed == {elsewhere: ["error_code:62"]}


async def test_dry_run_lists_keys_and_writes_nothing(ch_client: Any, gate_open: None) -> None:
    org = unique_org("keys-preview")
    async with stores():
        src = await _source(ch_client, org)
        await _synced(src, A, TEXTS[A])
        before = _counts(ch_client, org)
        keys_before = _chunk_keys(ch_client, org)
        got = await _as(org, Role.WRITER, lambda: source_profile.preview(src, PROFILE))
    (item,) = got.items
    start, end = TEXTS[A].index("error 62"), TEXTS[A].index("error 62") + len("error 62")
    assert [(k.kind, k.value, k.span) for k in item.keys or ()] == [
        ("error_code", "62", (start, end))
    ]
    assert ("mentions", "entity:error_code/62") in [(a.relation, a.to) for a in item.added]
    assert got.totals["keys"] == 1
    assert _counts(ch_client, org) == before and _chunk_keys(ch_client, org) == keys_before
    assert keys_before == {A: []}
