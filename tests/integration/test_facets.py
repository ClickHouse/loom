"""A source profile's facet rules against a ClickHouse server, through the profile, sync
write, fetch, preview, backfill and removal calls in this process: the sync's write of an
item stores its facet values in both facet tables; `knowledge.get` returns them by field
and, with `explain: "facets"`, where each came from, a template value with the text at
its span; a mirrored copy's values reach only a caller its access list admits; a second
write of the unchanged item stores no facet row; a changed rule's backfill writes only
the values it changed; a dry run lists the values and writes nothing; and the source's
removal tombstones every value, once.

A defect these fail on: a facet insert ClickHouse refuses or its view does not copy, a
fetch that reads another item's values, serves a copy's values to a caller its list does
not admit or serves an excerpt that is not the text at its span, an unchanged value that
writes a new version, a preview that writes a facet or rule row, and a removal that
leaves a live value or writes again. The wire and parse cases are the unit tests'
(`test_facets.py`, `test_facet_reads.py`). Skips without LOOM_CH_HOST."""

from __future__ import annotations

import time
import uuid
from collections.abc import Awaitable, Callable, Iterator
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.auth.context import current_auth_var
from server.auth.jwt import AuthInfo
from server.core import request_work
from server.knowledge.api.models_knowledge import KnowledgeGetInput
from server.knowledge.app import (
    document_reads,
    item_derive,
    item_links_read,
    item_links_write,
    links_expand,
    source_profile,
    source_sync,
)
from server.knowledge.domain.access_list import AccessList
from server.knowledge.domain.facets import FacetValue
from server.knowledge.domain.item_links import ItemRef, Writer
from server.knowledge.domain.source_profile import SourceProfile
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR, KnowledgeSource
from server.knowledge.store import document_facets
from server.knowledge.store import sources as sources_store
from server.memory.domain.provenance import pipeline_actor
from server.operations.base import Role
from server.settings import settings
from tests.integration import _mirrored_copy
from tests.integration._in_process import drain, stores
from tests.integration._resources import unique_org
from tests.integration._sources import seed_source

pytestmark = pytest.mark.usefixtures("ch_target_required")

NS = "eng"
NAME = "tickets"
COMPONENT: dict[str, Any] = {
    "id": "component",
    "field": "component",
    "type": "keyword",
    "rule": {
        "kind": "label_map",
        "entries": [{"match": ["comp-a"], "prefix": True, "value": "A"}],
    },
}
VERSION: dict[str, Any] = {
    "id": "version",
    "field": "version",
    "type": "version",
    "rule": {
        "kind": "template",
        "generations": [{"id": "g1", "detect": ["Version", "Region"], "heading": "Version"}],
    },
}
PROFILE = SourceProfile.model_validate({"facets": [COMPONENT, VERSION]})
A = "https://tracker.example.com/acme/41"
B = "https://tracker.example.com/acme/42"
TEXT_A = "Checkout fails.\n\n## Version\n26.10\n\n## Region\neu\n"
TABLES = ("loom.document_facets", "loom.document_facet_items")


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


async def _as[T](org: str, role: Role, call: Callable[[], Awaitable[T]], *, person: str = "") -> T:
    """`call()` awaited as a service account of `org` with `role` in NS, or as `person`
    in a session of their own."""
    caller = AuthInfo(
        subject=person or "ops@example.com",
        org=org,
        namespaces=(NS,),
        roles=(role,),
        is_service_account=not person,
        session_id=str(uuid.uuid4()) if person else None,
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


async def _synced(src: KnowledgeSource, uri: str, content: str, labels: list[str]) -> None:
    """`uri` written as the source's sync writes an item, its facets derived."""
    item = {"id": uri.rsplit("/", 1)[-1], "name": "Ticket", "modifiedTime": _now()}
    with pipeline_actor(SYNC_WORKER_ACTOR):
        assert await source_sync.write_document(
            src, item, uri, content, ingested_format="", extra_metadata={"labels": labels}
        )
    await drain()


def _now() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat()


def _rows(ch_client: Any, org: str) -> dict[str, int]:
    """Every version of every facet key of `org`, by table."""
    return {
        t: int(
            ch_client.query(
                f"SELECT count() FROM {t} WHERE org = {{org:String}}", parameters={"org": org}
            ).result_rows[0][0]
        )
        for t in (*TABLES, "loom.knowledge_source_rules")
    }


def _live(ch_client: Any, org: str, table: str) -> list[tuple[str, str, str]]:
    """The live (item, field, value) keys of `org` in `table`, as FINAL reads them."""
    rows = ch_client.query(
        f"SELECT source_uri, field, value FROM {table} FINAL "
        "WHERE org = {org:String} AND removed = 0 ORDER BY source_uri, field, value",
        parameters={"org": org},
    ).result_rows
    return [tuple(r) for r in rows]


def _newest(ch_client: Any, org: str) -> dict[tuple[str, str, str], int]:
    """The newest version of each (item, field, value) of `org`, a tombstone's too: a
    merge may fold the older ones, never this one."""
    rows = ch_client.query(
        "SELECT source_uri, field, value, max(version) FROM loom.document_facets "
        "WHERE org = {org:String} GROUP BY ALL",
        parameters={"org": org},
    ).result_rows
    return {(u, f, v): int(n) for u, f, v, n in rows}


async def _get(org: str, uri: str, *, person: str = "", **kw: Any) -> dict[str, Any]:
    """`knowledge.get` of `uri`, in a request's work as the transport binds it."""

    async def get() -> Any:
        with request_work.bind(request_work.RequestWork()):
            inp = KnowledgeGetInput(org=org, namespace=NS, source_uri=uri, **kw)
            return await document_reads.handle_knowledge_get(inp)

    out = await _as(org, Role.VIEWER, get, person=person)
    return out.model_dump()


async def test_fetch_returns_and_explains_facets(ch_client: Any, gate_open: None) -> None:
    org = unique_org("facets-fetch")
    async with stores():
        src = await _source(ch_client, org)
        await _as(org, Role.ADMIN, lambda: source_profile.apply(src, PROFILE))
        await _synced(src, A, TEXT_A, ["comp-a", "comp-a-x", "other"])
        await _synced(src, B, "No template here.", ["other"])
        plain = await _get(org, A)
        explained = await _get(org, A, explain="facets")
        none = await _get(org, B)
    for table in TABLES:
        assert _live(ch_client, org, table) == [(A, "component", "A"), (A, "version", "26.10")]
    assert plain["facets"] == {"component": ["A"], "version": ["26.10"]}
    assert "facet_explain" not in plain
    by_field = {e["field"]: e for e in explained["facet_explain"]}
    assert by_field["component"] == {
        "field": "component",
        "value": "A",
        "type": "keyword",
        "rule_id": "component",
        "input": "metadata.labels",
        "entry": 0,
    }
    version = by_field["version"]
    start, end = version["span"]
    assert (version["generation"], version["excerpt"]) == ("g1", "26.10")
    assert TEXT_A[start:end] == "26.10"
    assert none["found"] and "facets" not in none


async def test_mirrored_item_facets_follow_its_access(
    ch_client: Any, gate_open: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A mirrored copy is served only on a server that requires auth, to a caller its
    access list admits: its facet values with it, and to anyone else neither."""
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    org = unique_org("facets-mirror")
    async with stores():
        copy = await _mirrored_copy.install(
            org, NS, TEXT_A, AccessList(owner="ada"), actor=SYNC_WORKER_ACTOR
        )
        item = ItemRef(org, copy.mirror, copy.uri, 0, copy.source)
        value = FacetValue("component", "A", "keyword", rule_id="component")
        writer = Writer(actor=SYNC_WORKER_ACTOR, source_class="derived")
        row = document_facets.facet_row(item, writer, value, version=time.time_ns())
        await document_facets.insert_facets([row])
        admitted = await _get(org, copy.public_uri, person="ada", explain="facets")
        refused = await _get(org, copy.public_uri, person="bo", explain="facets")
    assert admitted["found"] and admitted["facets"] == {"component": ["A"]}
    assert [e["value"] for e in admitted["facet_explain"]] == ["A"]
    assert not refused["found"]
    assert "facets" not in refused and "facet_explain" not in refused


async def test_rule_change_rederives_through_the_backfill(
    ch_client: Any, gate_open: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A changed label map's backfill writes the values it changed, and no row of a
    value that stayed: neither the other item's nor the template value beside it. The
    worker's pass runs here over this source alone."""
    org = unique_org("facets-backfill")
    entries = [{"match": ["comp-a"], "value": "A"}, {"match": ["comp-b"], "value": "B"}]
    first = {**COMPONENT, "rule": {"kind": "label_map", "entries": entries}}
    moved = [{**entries[0], "value": "Alpha"}, entries[1]]
    changed = {**COMPONENT, "rule": {"kind": "label_map", "entries": moved}}
    async with stores():
        src = await _source(ch_client, org)
        profile = SourceProfile.model_validate({"facets": [first, VERSION]})
        await _as(org, Role.ADMIN, lambda: source_profile.apply(src, profile))
        await _synced(src, A, TEXT_A, ["comp-a"])
        await _synced(src, B, "No template here.", ["comp-b"])
        before = _newest(ch_client, org)
        profile = SourceProfile.model_validate({"facets": [changed, VERSION]})
        await _as(org, Role.ADMIN, lambda: source_profile.apply(src, profile))
        monkeypatch.setattr(sources_store, "all_active_sources", AsyncMock(return_value=[src]))
        wanted = [(A, "component", "Alpha"), (A, "version", "26.10"), (B, "component", "B")]
        for _ in range(10):  # each pass derives a page of the source's lap
            await item_derive.run_pass(deadline_s=60)
            if _live(ch_client, org, "loom.document_facets") == wanted:
                break
        await drain()
    assert _live(ch_client, org, "loom.document_facet_items") == wanted
    after = _newest(ch_client, org)
    assert {k for k, v in after.items() if before.get(k) != v} == {
        (A, "component", "A"),  # its tombstone
        (A, "component", "Alpha"),
    }


async def test_an_unchanged_item_writes_no_facet_row(ch_client: Any, gate_open: None) -> None:
    org = unique_org("facets-resync")
    async with stores():
        src = await _source(ch_client, org)
        await _as(org, Role.ADMIN, lambda: source_profile.apply(src, PROFILE))
        await _synced(src, A, TEXT_A, ["comp-a"])
        before = _rows(ch_client, org)
        await _synced(src, A, TEXT_A, ["comp-a"])
    assert _rows(ch_client, org) == before


async def test_dry_run_lists_facets_and_writes_nothing(ch_client: Any, gate_open: None) -> None:
    org = unique_org("facets-preview")
    async with stores():
        src = await _source(ch_client, org)
        await _synced(src, A, TEXT_A, ["comp-a"])
        before = _rows(ch_client, org)
        got = await _as(org, Role.WRITER, lambda: source_profile.preview(src, PROFILE))
    (item,) = got.items
    assert sorted((f.field, f.value, f.change) for f in item.facets or ()) == [
        ("component", "A", "added"),
        ("version", "26.10", "added"),
    ]
    assert got.totals["facets_added"] == 2
    assert _rows(ch_client, org) == before


async def test_retract_source_tombstones_facets(ch_client: Any, gate_open: None) -> None:
    org = unique_org("facets-retract")
    async with stores():
        src = await _source(ch_client, org)
        await _as(org, Role.ADMIN, lambda: source_profile.apply(src, PROFILE))
        await _synced(src, A, TEXT_A, ["comp-a"])
        assert await item_links_write.retract_source(src) > 0
        after = _rows(ch_client, org)
        assert await item_links_write.retract_source(src) == 0
        fetched = await _get(org, A)
    for table in TABLES:
        assert _live(ch_client, org, table) == []
    assert _rows(ch_client, org) == after
    assert fetched["found"] and "facets" not in fetched
