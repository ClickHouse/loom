"""Derived links against a ClickHouse server, through the register, link writer and
`knowledge.get` calls in this process (`tests/integration/_in_process.py`): a rule over
two `references` steps links a ticket to the spec its change cites, with the change in
`via` and the spec's facet values; nothing a read derives is stored, so a re-derived
change that no longer cites the spec drops the link at the next read, and the link
tables and the registry hold as many rows after three reads as before; a retired step
relation answers no link and says so; a read without `links.derived` carries no
warnings; and a source profile cannot state links under a rule's name.

A defect these fail on: a statement ClickHouse refuses (the registry's `derived_json`,
a step's end read, the facet value read), a rule walked over a cached or stored answer,
a write a derived read makes, or a profile rule stored under a rule's name. The walk's
bounds and reach are the unit tests' (`test_links_derived.py`). Skips without
LOOM_CH_HOST."""

from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Awaitable, Callable, Iterator
from typing import Any

import pytest

from server.auth import machines
from server.auth.context import current_auth_var
from server.auth.jwt import AuthInfo
from server.core.datetimes import naive_utc_now_ms
from server.core.errors import ValidationError
from server.identity.api.models_namespace_catalog import NamespaceRegisterOntologyInput
from server.identity.app import namespace_ontology
from server.knowledge.api.models_knowledge import KnowledgeGetInput
from server.knowledge.api.models_links import LinksRequest
from server.knowledge.app import facet_reads, item_links_read, item_links_write, source_profile
from server.knowledge.app.document_effects import WriteContext
from server.knowledge.app.document_reads import handle_knowledge_get
from server.knowledge.domain.addresses import canonical
from server.knowledge.domain.facet_counts import DeclaredField
from server.knowledge.domain.source_profile import SourceProfile
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR
from server.knowledge.store import sources as sources_store
from server.knowledge.store.documents import DocumentRow
from server.operations.base import Role
from tests.integration._in_process import drain, stores
from tests.integration._mirrored_copy import document
from tests.integration._resources import unique_org
from tests.integration._sources import seed_source

pytestmark = pytest.mark.usefixtures("ch_target_required")

NS = "eng"
NAME = "tickets"
RULE = "cites_through"
TICKET = "https://tracker.example.com/acme/41"
CHANGE = "https://code.example.com/acme/app/changes/9"
SPEC = "https://docs.example.com/acme/spec"
TABLES = (
    "loom.item_links",
    "loom.item_link_ends",
    "loom.document_facet_items",
    "loom.namespace_ontology",
)


@pytest.fixture
def gate_open(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Every live replica runs the link writers, reads the link tables and stores derived
    rules; the namespace's sources declare the facet `component`."""

    async def opened(*_: Any) -> bool:
        return True

    async def declared(org: str, namespaces: Any) -> dict[str, DeclaredField]:
        return {"component": DeclaredField(frozenset({"keyword"}))}

    monkeypatch.setattr(item_links_write, "links_open", opened)
    monkeypatch.setattr(item_links_write, "may_hold_rows", opened)
    monkeypatch.setattr(item_links_read, "fleet_at_cached", opened)
    monkeypatch.setattr(machines, "fleet_at", opened)
    monkeypatch.setattr(facet_reads, "declared", declared)
    yield


def _caller(org: str, subject: str, role: Role) -> AuthInfo:
    return AuthInfo(
        subject=subject, org=org, namespaces=(NS,), roles=(role,), is_service_account=True
    )


async def _as[T](caller: AuthInfo, call: Callable[[], Awaitable[T]]) -> T:
    token = current_auth_var.set(caller)
    try:
        return await call()
    finally:
        current_auth_var.reset(token)


def _item(org: str, uri: str, content: str, *, revision: int = 1) -> WriteContext:
    """A stored item of the `tickets` source at `revision`, as its sync wrote it."""
    row = DocumentRow(
        org=org,
        namespace=NS,
        source_uri=uri,
        doc_id=f"id:{uri}",
        title="Item",
        content=content,
        tags=[f"source:{NAME}"],
        metadata=json.dumps({}),
        version=revision,
        ingested_at=naive_utc_now_ms(),
        actor=SYNC_WORKER_ACTOR,
        source_class="imported",
        revision=revision,
        content_sha256=hashlib.sha256(content.encode()).hexdigest(),
        agent="sync",
        user_id="ada@example.com",
        session_id="s1",
    )
    return WriteContext(org, NS, uri, "test", SYNC_WORKER_ACTOR, None, row)


async def _stored(org: str, uri: str, content: str) -> WriteContext:
    await document(
        org,
        NS,
        uri,
        content,
        title="Item",
        tags=(f"source:{NAME}",),
        actor=SYNC_WORKER_ACTOR,
        source_class="imported",
        user_id="ada@example.com",
    )
    return _item(org, uri, content)


def _facet(org: str, uri: str, value: str) -> dict[str, Any]:
    return {
        "org": org,
        "namespace": NS,
        "field": "component",
        "value": value,
        "source_uri": uri,
        "value_type": "keyword",
        "source_name": NAME,
        "rule_id": "component",
        "revision": 1,
        "user_id": "ada@example.com",
        "actor": SYNC_WORKER_ACTOR,
        "source_class": "imported",
        "version": time.time_ns(),
    }


async def _register(org: str, name: str, **fields: Any) -> Any:
    body = NamespaceRegisterOntologyInput(
        org=org, namespace=NS, kind="relation_verb", name=name, **fields
    )
    admin = _caller(org, "ops@example.com", Role.ADMIN)
    return await _as(admin, lambda: namespace_ontology.handle_namespace_register_ontology(body))


async def _get(org: str, *, derived: bool = True) -> Any:
    links = LinksRequest(authority="all", derived=derived)
    read = KnowledgeGetInput(org=org, namespace=NS, source_uri=TICKET, links=links)
    reader = _caller(org, "bo@example.com", Role.VIEWER)
    return await _as(reader, lambda: handle_knowledge_get(read))


def _derived(got: Any) -> list[tuple[str, str, list[str], dict[str, list[str]] | None]]:
    assert got.graph is not None
    return [(e.relation, e.to, e.via, e.projected) for e in got.graph.edges if e.derived]


def _counts(ch_client: Any, org: str) -> dict[str, int]:
    return {
        t: ch_client.query(
            f"SELECT count() FROM {t} WHERE org = {{org:String}}", parameters={"org": org}
        ).result_rows[0][0]
        for t in TABLES
    }


async def test_a_rule_links_through_its_path_and_stores_nothing(
    ch_client: Any, gate_open: None
) -> None:
    org = unique_org("derived-links")
    path = [{"relation": "references"}, {"relation": "references"}]
    async with stores():
        seed_source(ch_client, org, NS, NAME)
        await document(org, NS, SPEC, "The spec.", title="Spec")
        facets = [_facet(org, SPEC, v) for v in ("billing", "api")]
        ch_client.insert(
            "loom.document_facets", [list(f.values()) for f in facets], column_names=list(facets[0])
        )
        change = await _stored(org, CHANGE, f"Implements {SPEC}.")
        ticket = await _stored(org, TICKET, f"Fixed by {CHANGE}.")
        await item_links_write.on_wave([change, ticket])
        await _register(org, RULE, derived={"path": path, "project": "component"})
        await drain()  # the writes left to run after the link writer's
        before = _counts(ch_client, org)
        first = await _get(org)
        second = await _get(org)
        plain = await _get(org, derived=False)
        after = _counts(ch_client, org)
        # The change no longer cites the spec: the next read derives no link to it.
        await item_links_write.on_wave([_item(org, CHANGE, "Implements nothing yet.", revision=2)])
        gone = await _get(org)
    assert _derived(first) == [
        (RULE, canonical(SPEC), [canonical(CHANGE)], {"component": ["api", "billing"]})
    ]
    assert first.graph.derived_warnings == [] and _derived(second) == _derived(first)
    (edge,) = [e for e in first.graph.edges if e.derived]
    assert (edge.from_, edge.hop, edge.basis, edge.authority) == (TICKET, 2, "inferred", "lead")
    assert canonical(SPEC) in {n.address for n in first.graph.nodes}
    assert plain.graph.derived_warnings is None and _derived(plain) == []
    assert after == before
    assert _derived(gone) == [] and gone.graph.derived_warnings == []


async def test_a_retired_step_relation_answers_no_link_and_says_so(
    ch_client: Any, gate_open: None
) -> None:
    org = unique_org("derived-retired")
    async with stores():
        seed_source(ch_client, org, NS, NAME)
        await document(org, NS, SPEC, "The spec.", title="Spec")
        change = await _stored(org, CHANGE, f"Implements {SPEC}.")
        ticket = await _stored(org, TICKET, f"Fixed by {CHANGE}.")
        await item_links_write.on_wave([change, ticket])
        path = [{"relation": "references"}, {"relation": "references"}]
        await _register(org, RULE, derived={"path": path})
        await _register(org, "references", status="tombstoned")
        got = await _get(org)
    assert _derived(got) == []
    assert [w.model_dump() for w in got.graph.derived_warnings] == [
        {"rule": RULE, "reason": "relation_retired", "relation": "references"}
    ]


async def test_a_profile_cannot_state_links_under_a_rules_name(
    ch_client: Any, gate_open: None
) -> None:
    org = unique_org("derived-profile")
    rule = {
        "id": "spec",
        "field": "spec",
        "relation": RULE,
        "template": "https://docs.example.com/acme/{value}",
    }
    async with stores():
        seed_source(ch_client, org, NS, NAME)
        await _register(org, RULE, derived={"path": [{"relation": "references"}]})
        src = await sources_store.get_source(org, NS, NAME)
        assert src is not None
        admin = _caller(org, "ops@example.com", Role.ADMIN)
        with pytest.raises(ValidationError) as refused:
            await _as(
                admin,
                lambda: source_profile.apply(src, SourceProfile.model_validate({"links": [rule]})),
            )
    assert refused.value.extra["reason"] == "derived_relation"
