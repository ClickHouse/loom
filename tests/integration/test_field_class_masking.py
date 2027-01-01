"""A facet rule's field class against a ClickHouse server, through the profile, sync write,
grant, fetch, list, search and query calls in this process: once a source's profile gives
a facet field a class, `knowledge.get` serves a namespace viewer the field's value masked
in its facets and its explanation and in the item's text, without the text's digest, and
so does a fetch of an earlier revision for the value that revision held; `knowledge.list`
masks it in the item's title; a search's facet counts, its hits' facets and a facets
dataset group the value under `masked`, and a facet filter on the field is refused; and
`insights.query` refuses the viewer an analysis of a document set. A viewer whose grant
lists the class, a person's or a bot's, and a namespace admin read them as stored. A fetch,
list or search whose declarations or grants cannot be read is refused, and a grant that
lists a class waits for every live replica to run the migration that adds the column.

A defect these fail on: a declaration the profile apply does not store or the read does
not find, a hidden field's value read from another item or revision or not at all, a text
served with its value or with the digest of the unmasked text, a count, a hit's facets or
a facets dataset that serve the value, a filter on it that keeps items, a grant's class
the read does not honour, a read served unmasked when what decides its masking is unread,
and a class written while an older replica beats. The masking of each answer shape is the
unit tests' (`test_field_masking.py`). Skips without LOOM_CH_HOST."""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable, Iterator
from datetime import UTC, datetime
from typing import Any

import pytest

from server.auth import field_access, reach
from server.auth.context import current_auth_var
from server.auth.jwt import AuthInfo
from server.core import grant_cache, instances, pg, pg_instances
from server.core.errors import AuthInsufficientError, OverloadedError
from server.core.field_classes import FIELD_CLASSES_MIGRATION, MASKED
from server.identity.api.models_grants import GrantsCreateInput, GrantsCreateOutput
from server.identity.app import grants
from server.insights.api.models_analysis import InsightsQueryInput
from server.insights.app import analysis
from server.knowledge.api.models_docset import DocSetSpec
from server.knowledge.api.models_knowledge import (
    KnowledgeGetInput,
    KnowledgeListInput,
    KnowledgeSearchInput,
)
from server.knowledge.api.models_query import KnowledgeQueryInput
from server.knowledge.app import (
    coverage_sources,
    document_reads,
    item_links_read,
    item_links_write,
    knowledge_search,
    links_expand,
    query,
    source_profile,
    source_sync,
)
from server.knowledge.app.field_masking import FieldClassesUnavailable
from server.knowledge.domain.source_profile import SourceProfile
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR, KnowledgeSource
from server.knowledge.store import field_classes as field_classes_store
from server.knowledge.store import sources as sources_store
from server.memory.domain.provenance import pipeline_actor
from server.operations.base import Role
from tests.integration._in_process import drain, stores
from tests.integration._resources import unique_org
from tests.integration._sources import seed_source

pytestmark = pytest.mark.usefixtures("ch_target_required")

NS = "support"
NAME = "tickets"
ADMIN = "owner@example.com"
JANE = "jane@example.com"
BOT = "sa:helper"
PROFILE = SourceProfile.model_validate(
    {
        "facets": [
            {
                "id": "customer",
                "field": "customer",
                "type": "keyword",
                "field_class": "customer_id",
                "rule": {
                    "kind": "label_map",
                    "entries": [
                        {"match": ["cust-acme"], "value": "ACME-7"},
                        {"match": ["cust-beta"], "value": "BETA-2"},
                    ],
                },
            },
            {
                "id": "component",
                "field": "component",
                "type": "keyword",
                "rule": {
                    "kind": "label_map",
                    "entries": [{"match": ["comp-a"], "value": "A"}],
                },
            },
        ]
    }
)
URI = "https://tracker.example.com/acme/51"
# The label each customer value is derived from.
LABELS = {"ACME-7": "cust-acme", "BETA-2": "cust-beta"}


@pytest.fixture
def gates_open(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Every live replica runs the link writers, reads the link tables and runs the
    migration that adds the grant column."""

    async def opened(*_: Any) -> bool:
        return True

    async def ready() -> None:
        return None

    monkeypatch.setattr(item_links_write, "links_open", opened)
    monkeypatch.setattr(item_links_write, "may_hold_rows", opened)
    monkeypatch.setattr(item_links_read, "fleet_at_cached", opened)
    monkeypatch.setattr(links_expand, "fleet_at_cached", opened)
    monkeypatch.setattr(field_access, "require_rollout", ready)
    coverage_sources.reset()
    yield
    coverage_sources.reset()


async def _as[T](org: str, subject: str, role: Role, call: Callable[[], Awaitable[T]]) -> T:
    """`call()` awaited as `subject` of `org` with `role` in NS, its reach bound from the
    token as the op endpoint binds it."""
    caller = AuthInfo(
        subject=subject,
        org=org,
        namespaces=(NS,),
        roles=(role,),
        is_service_account=subject.startswith("sa:"),
    )
    token = current_auth_var.set(caller)
    try:
        with reach.bound(reach.for_token(caller, org)):
            return await call()
    finally:
        current_auth_var.reset(token)


async def _classed_item(ch_client: Any, org: str) -> KnowledgeSource:
    """A source whose profile classes `customer`, and one item that holds a value of it."""
    seed_source(ch_client, org, NS, NAME)
    src = await sources_store.get_source(org, NS, NAME)
    assert src is not None
    await _as(org, ADMIN, Role.ADMIN, lambda: source_profile.apply(src, PROFILE))
    await _synced(src, "ACME-7")
    return src


async def _synced(src: KnowledgeSource, customer: str) -> None:
    """A revision of the item whose title, text and `customer` facet hold `customer`."""
    now = datetime.now(UTC).replace(microsecond=0).isoformat()
    item = {"id": "51", "name": f"Ticket for {customer}", "modifiedTime": now}
    with pipeline_actor(SYNC_WORKER_ACTOR):
        assert await source_sync.write_document(
            src,
            item,
            URI,
            f"Checkout fails for {customer} since the last deploy.\n",
            ingested_format="",
            extra_metadata={"labels": [LABELS[customer], "comp-a"]},
        )
    await drain()


async def _get(org: str, subject: str, role: Role, **kw: Any) -> dict[str, Any]:
    out = await _as(
        org,
        subject,
        role,
        lambda: document_reads.handle_knowledge_get(
            KnowledgeGetInput(org=org, namespace=NS, source_uri=URI, explain="facets", **kw)
        ),
    )
    return out.model_dump()


async def _list(org: str, subject: str, role: Role) -> dict[str, Any]:
    out = await _as(
        org,
        subject,
        role,
        lambda: document_reads.handle_knowledge_list(KnowledgeListInput(org=org, namespace=NS)),
    )
    return out.model_dump()


async def test_a_viewer_reads_a_classed_value_masked(ch_client: Any, gates_open: None) -> None:
    org = unique_org("field-classes-viewer")
    async with stores():
        await _classed_item(ch_client, org)
        got = await _get(org, JANE, Role.VIEWER)
    assert got["found"]
    assert got["facets"] == {"component": ["A"], "customer": [MASKED]}
    by_field = {e["field"]: e for e in got["facet_explain"]}
    assert by_field["customer"]["value"] == MASKED
    assert by_field["component"]["value"] == "A"
    assert "ACME-7" not in got["content"] and MASKED in got["content"]
    assert got["content"].startswith(f"Checkout fails for {MASKED} since")
    assert got["content_sha256"] is None


async def test_a_list_title_and_an_earlier_revisions_value_are_masked(
    ch_client: Any, gates_open: None
) -> None:
    """Fails when a viewer's list serves the value in the item's title, or a fetch of the
    revision before the value changed serves the value the item no longer holds."""
    org = unique_org("field-classes-revision")
    async with stores():
        src = await _classed_item(ch_client, org)
        await _synced(src, "BETA-2")
        listed = await _list(org, JANE, Role.VIEWER)
        earlier = await _get(org, JANE, Role.VIEWER, revision=1)
    assert [r["title"] for r in listed["rows"]] == [f"Ticket for {MASKED}"]
    assert earlier["revision"] == 1
    assert [p["content"] for p in earlier["passages"]] == [
        f"Checkout fails for {MASKED} since the last deploy.\n"
    ]
    for got in (listed, earlier):
        assert "ACME-7" not in str(got) and "BETA-2" not in str(got)


async def test_a_viewer_is_refused_an_analysis_of_a_document_set(
    ch_client: Any, gates_open: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a viewer whose grant leaves out the class reads a document set, whose
    rows serve its members' titles and tags unmasked."""
    monkeypatch.setattr(analysis.settings, "ch_analysis_enabled", True)
    org = unique_org("field-classes-analysis")
    query = InsightsQueryInput(
        org=org, namespace=NS, sql="SELECT title FROM docs_x", doc_sets={"x": DocSetSpec()}
    )
    async with stores():
        await _classed_item(ch_client, org)
        with pytest.raises(AuthInsufficientError) as refused:
            await _as(org, JANE, Role.VIEWER, lambda: analysis.handle_insights_query(query))
    assert refused.value.extra["reason"] == "field_class_not_granted"


async def _grant(org: str, subject: str, classes: list[str]) -> GrantsCreateOutput:
    """A viewer grant on NS to `subject` that lists `classes`."""
    return await _as(
        org,
        ADMIN,
        Role.ADMIN,
        lambda: grants.handle_grants_create(
            GrantsCreateInput(
                org=org, namespace=NS, subject=subject, role="viewer", field_classes=classes
            )
        ),
    )


async def test_a_grant_listing_the_class_and_an_admin_read_the_value(
    ch_client: Any, gates_open: None
) -> None:
    org = unique_org("field-classes-granted")
    async with stores():
        await _classed_item(ch_client, org)
        await _grant(org, JANE, ["customer_id"])
        await _grant(org, BOT, ["customer_id"])
        granted = await _get(org, JANE, Role.VIEWER)
        bot = await _get(org, BOT, Role.VIEWER)
        admin = await _get(org, ADMIN, Role.ADMIN)
    for got in (granted, bot, admin):
        assert got["facets"] == {"component": ["A"], "customer": ["ACME-7"]}
        assert "ACME-7" in got["content"]
        assert got["content_sha256"]


async def _search(org: str, subject: str, role: Role, **kw: Any) -> dict[str, Any]:
    out = await _as(
        org,
        subject,
        role,
        lambda: knowledge_search.handle_knowledge_search(
            KnowledgeSearchInput(
                org=org, namespace=NS, namespace_scope="this", query="checkout", **kw
            )
        ),
    )
    return out.model_dump()


async def _facets(org: str, subject: str, role: Role, **plan: Any) -> dict[str, Any]:
    """A facets dataset over `customer` and `component`, counted by `plan`'s groups."""
    body = {
        "org": org,
        "namespace": NS,
        "datasets": [{"kind": "facets", "fields": ["customer", "component"]}],
        "aggregates": [{"fn": "count", "name": "n"}],
        **plan,
    }
    out = await _as(
        org,
        subject,
        role,
        lambda: query.handle_knowledge_query(KnowledgeQueryInput.model_validate(body)),
    )
    return out.model_dump()


async def test_facet_aggregates_group_a_classed_value_under_masked_and_refuse_a_filter(
    ch_client: Any, gates_open: None
) -> None:
    """Fails when a viewer's facet counts, a hit's facets or a facets dataset serve the
    classed value, or a filter on the field keeps the items holding it; an admin reads
    the value and filters on it."""
    org = unique_org("field-classes-facets")
    customer = {"column": {"column": "customer"}}
    async with stores():
        await _classed_item(ch_client, org)
        viewer = await _search(
            org, JANE, Role.VIEWER, facet_counts=["customer", "component"], fields=["facets"]
        )
        grouped = await _facets(org, JANE, Role.VIEWER, group_by=[customer])
        with pytest.raises(AuthInsufficientError) as filtered:
            await _search(org, JANE, Role.VIEWER, facets={"customer": "ACME-7"})
        with pytest.raises(AuthInsufficientError) as where:
            await _facets(org, JANE, Role.VIEWER, where=[{**customer, "op": "eq", "value": "x"}])
        admin = await _search(
            org, ADMIN, Role.ADMIN, facets={"customer": "ACME-7"}, facet_counts=["customer"]
        )
        admin_grouped = await _facets(org, ADMIN, Role.ADMIN, group_by=[customer])
    assert viewer["facet_counts"]["customer"] == {
        "values": [{"value": MASKED, "count": 1}],
        "other_count": 0,
        "distinct_values": 1,
        "missing": 0,
    }
    assert viewer["facet_counts"]["component"]["values"] == [{"value": "A", "count": 1}]
    assert viewer["results"]
    for hit in viewer["results"]:
        assert hit["facets"] == {"component": ["A"], "customer": [MASKED]}
    assert grouped["columns"][0] == {"name": "customer", "type": "string"}
    assert grouped["rows"] == [[MASKED, 1]]
    for refused in (filtered, where):
        assert refused.value.extra == {"reason": "field_class_not_granted", "field": "customer"}
    assert {h["source_uri"] for h in admin["results"]} == {URI}
    assert admin["facet_counts"]["customer"]["values"] == [{"value": "ACME-7", "count": 1}]
    assert admin_grouped["rows"] == [["ACME-7", 1]]


class _Unread(Exception):
    """A read that failed."""


async def _unread(*_: Any, **__: Any) -> Any:
    raise _Unread


@pytest.mark.parametrize(
    "broken",
    [(field_classes_store, "declarations"), (field_access, "held")],
    ids=["declarations", "grants"],
)
async def test_a_read_whose_masking_cannot_be_read_serves_nothing(
    ch_client: Any, gates_open: None, monkeypatch: pytest.MonkeyPatch, broken: tuple[Any, str]
) -> None:
    """Fails when a viewer's fetch, list or search answers while the org's declarations or
    the classes the viewer's grants list cannot be read, so it could serve a classed value
    unmasked."""
    org = unique_org("field-classes-unread")
    refused = []
    async with stores():
        await _classed_item(ch_client, org)
        monkeypatch.setattr(*broken, _unread)
        for read in (_get, _list, _search):
            grant_cache.clear()
            with pytest.raises(FieldClassesUnavailable) as caught:
                await read(org, JANE, Role.VIEWER)
            refused.append(caught.value)
    for e in refused:
        assert (e.extra["reason"], e.extra["retry_after_s"]) == ("field_classes_unavailable", 5)
        assert isinstance(e.__cause__, _Unread)


async def _beat_as(ch: Any, instance_id: str, schema_version: int) -> None:
    """A live heartbeat of another replica, at `schema_version`, serving no traffic so it
    counts in no rate-limit share, in the store that holds the heartbeats."""
    row = instances.row() | {
        "instance_id": instance_id,
        "schema_version": schema_version,
        "serving": 0,
    }
    if pg.enabled():
        async with pg.transaction() as conn:
            await pg_instances.upsert(conn, row)
    else:
        await ch.insert(instances.TABLE, [row])


async def _drop_beat(ch: Any, instance_id: str) -> None:
    """Delete the heartbeat `_beat_as` wrote, by its instance id."""
    if pg.enabled():
        await pg.execute("DELETE FROM loom.instances WHERE instance_id = $1", instance_id)
    else:
        await ch.execute(
            "ALTER TABLE loom.instances DELETE WHERE instance_id = {id:String}",
            params={"id": instance_id},
        )


async def test_a_class_waits_for_every_live_replica_and_an_empty_list_does_not() -> None:
    """Fails when a grant lists a class while a live replica runs a build before the
    migration that adds the grant column, which serves the class's values in clear and
    drops the classes of the grants it writes; `[]` lists none, so it is written."""
    org = unique_org("field-classes-rollout")
    behind = f"it-field-classes-{uuid.uuid4().hex}"
    async with stores() as ch:
        await _beat_as(ch, behind, FIELD_CLASSES_MIGRATION - 1)
        try:
            with pytest.raises(OverloadedError) as refused:
                await _grant(org, JANE, ["customer_id"])
            cleared = await _grant(org, JANE, [])
        finally:
            await _drop_beat(ch, behind)
    assert refused.value.extra == {"retry_after_s": 30, "reason": "rollout_incomplete"}
    assert cleared.field_classes == []
