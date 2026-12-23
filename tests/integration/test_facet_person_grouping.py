"""A namespace that denies person grouping, against a ClickHouse server, through the
register, profile, sync write and search calls in this process: `namespace.register`
stores `deny` and `namespace.get` reads it back; a search that counts a person field is
then refused with `person_grouping_denied` and leaves an audit row naming the fields and
no person; a filter by one person, and the counts of another field, are still served;
and setting `allow` again serves the person counts.

A defect these fail on: a policy read ClickHouse refuses, a stored `deny` the read does
not see, a count over a person field served where it is denied, a refusal of a filter by
one person, and an audit row that names a person. The statement shapes and the refusal's
fields are the unit tests' (`test_facet_grouping.py`). Skips without LOOM_CH_HOST."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Iterator
from datetime import UTC, datetime
from typing import Any

import pytest

from server.auth import machines
from server.auth.context import current_auth_var
from server.auth.jwt import AuthInfo
from server.core.errors import ValidationError
from server.identity.api.models import NamespaceGetInput, NamespaceRegisterInput
from server.identity.app.namespace import handle_namespace_get, handle_namespace_register
from server.knowledge.api.models_knowledge import KnowledgeSearchInput
from server.knowledge.app import (
    coverage_sources,
    item_links_read,
    item_links_write,
    knowledge_search,
    links_expand,
    source_profile,
    source_sync,
)
from server.knowledge.domain.source_profile import SourceProfile
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR
from server.knowledge.store import sources as sources_store
from server.memory.domain.provenance import pipeline_actor
from server.operations.base import Role
from tests.integration._in_process import drain, stores
from tests.integration._resources import unique_org
from tests.integration._sources import seed_source

pytestmark = pytest.mark.usefixtures("ch_target_required")

NS = "crashes"
NAME = "tickets"
OWNER = "it@example.com"
PROFILE = SourceProfile.model_validate(
    {
        "facets": [
            {
                "id": "assignee",
                "field": "assignee",
                "type": "person",
                "rule": {"kind": "field", "path": "assignee"},
            },
            {
                "id": "component",
                "field": "component",
                "type": "keyword",
                "rule": {"kind": "field", "path": "component"},
            },
        ]
    }
)
BASE = "https://tracker.example.com/acme/"
# (item, its assignee, its component)
ITEMS = [("1", "u-ana", "A"), ("2", "u-bo", "A"), ("3", "u-ana", "B")]
_REFUSED = (
    "SELECT namespace, actor, subject FROM loom.audit_log WHERE org = {org:String} "
    "AND event_type = 'knowledge.person_grouping_refused'"
)


@pytest.fixture
def gates_open(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Every live replica runs the link writers, reads the link tables and runs the
    migration that adds person grouping."""

    async def opened(*_: Any) -> bool:
        return True

    monkeypatch.setattr(item_links_write, "links_open", opened)
    monkeypatch.setattr(item_links_write, "may_hold_rows", opened)
    monkeypatch.setattr(item_links_read, "fleet_at_cached", opened)
    monkeypatch.setattr(links_expand, "fleet_at_cached", opened)
    monkeypatch.setattr(machines, "fleet_at", opened)
    coverage_sources.reset()
    yield
    coverage_sources.reset()


async def _as[T](org: str, call: Callable[[], Awaitable[T]], role: Role = Role.VIEWER) -> T:
    """`call()` awaited as a person of `org` with `role` in NS."""
    caller = AuthInfo(
        subject=OWNER, org=org, namespaces=(NS,), roles=(role,), is_service_account=False
    )
    token = current_auth_var.set(caller)
    try:
        return await call()
    finally:
        current_auth_var.reset(token)


async def _grouping(org: str, policy: str) -> None:
    """namespace.register as the namespace's owner, setting its person grouping, and the
    value namespace.get reads back."""

    async def register() -> str | None:
        await handle_namespace_register(
            NamespaceRegisterInput(
                org=org, namespace=NS, owner_email=OWNER, facet_person_grouping=policy
            )
        )
        got = await handle_namespace_get(NamespaceGetInput(org=org, namespace=NS))
        return got.facet_person_grouping

    assert await _as(org, register, Role.ADMIN) == policy


async def _world(ch_client: Any, org: str) -> None:
    seed_source(ch_client, org, NS, NAME)
    src = await sources_store.get_source(org, NS, NAME)
    assert src is not None
    await _as(org, lambda: source_profile.apply(src, PROFILE), Role.ADMIN)
    for i, (item, assignee, component) in enumerate(ITEMS):
        with pipeline_actor(SYNC_WORKER_ACTOR):
            assert await source_sync.write_document(
                src,
                {"id": item, "name": f"Ticket {item}", "modifiedTime": _now(i)},
                BASE + item,
                f"Checkout crash {item}.",
                ingested_format="",
                extra_metadata={"assignee": assignee, "component": component},
            )
    await drain()


def _now(i: int) -> str:
    return datetime.now(UTC).replace(microsecond=0, second=i % 60).isoformat()


async def _search(org: str, **kw: Any) -> dict[str, Any]:
    out = await _as(
        org,
        lambda: knowledge_search.handle_knowledge_search(
            KnowledgeSearchInput(
                org=org, namespace=NS, namespace_scope="this", query="checkout", top_k=10, **kw
            )
        ),
    )
    return out.model_dump()


def _uris(found: dict[str, Any]) -> list[str]:
    return sorted({h["source_uri"].removeprefix(BASE) for h in found["results"]})


async def test_a_denying_namespace_refuses_person_counts_and_keeps_the_filter(
    ch_client: Any, gates_open: None
) -> None:
    org = unique_org("person-grouping")
    async with stores():
        await _grouping(org, "deny")
        await _world(ch_client, org)
        with pytest.raises(ValidationError) as refused:
            await _search(org, facet_counts=["assignee", "component"])
        one = await _search(org, facets={"assignee": "u-ana"}, facet_counts=["component"])
        await _grouping(org, "allow")
        counted = await _search(org, facet_counts=["assignee"])
    assert refused.value.extra == {
        "reason": "person_grouping_denied",
        "fields": ["assignee"],
        "denied_in": [NS],
    }
    assert _uris(one) == ["1", "3"]
    assert one["facet_counts"]["component"]["values"] == [
        {"value": "A", "count": 1},
        {"value": "B", "count": 1},
    ]
    assert [v["count"] for v in counted["facet_counts"]["assignee"]["values"]] == [2, 1]

    ch_client.command("SYSTEM FLUSH ASYNC INSERT QUEUE loom.audit_log")
    rows = ch_client.query(_REFUSED, parameters={"org": org}).result_rows
    assert [(ns, json.loads(subject)) for ns, _, subject in rows] == [
        (NS, {"op": "", "fields": ["assignee"], "home": NS})
    ]
    assert "u-ana" not in str(rows) and "u-bo" not in str(rows)
