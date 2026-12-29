"""Derived links against a ClickHouse server, through the register, link writer, delete
and `knowledge.get` calls in this process (`tests/integration/_in_process.py`): a rule
over two `references` steps links a ticket to the spec its change cites, with the change
in `via` and the spec's facet values; nothing a read derives is stored, so a re-derived
change that no longer cites the spec drops the link at the next read, the link tables and
the registry hold as many rows after three reads as before, and no table but the registry
(and the audit log, where a register writes one) holds the rule's name; a retired step
relation answers no link and says so; a read without `links.derived` carries no
warnings; and a source profile cannot state links under a rule's name.

Over the linked corpus (`tests/fixtures/linked_corpus.py`) and its rule `fix_lines`: an
issue's fix and that fix's backport, each with its target branch, and none once the fix
is deleted; a path through `ops` answers nothing through it to a reader without `ops`,
and the path to a reader of `ops`; and against a running server, `loom_fetch` answers
the derived links HTTP `knowledge.get` does.

A defect these fail on: a statement ClickHouse refuses (the registry's `derived_json`,
a step's end read, the facet value read), a rule walked over a cached or stored answer,
a write a derived read makes, a path through an item the reader may not read, a profile
rule stored under a rule's name, or an MCP reply that drops what HTTP answers. The walk's
bounds are the unit tests' (`test_links_derived.py`). Skips without LOOM_CH_HOST, and the
MCP case without LOOM_BASE_URL."""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
import uuid
from collections.abc import Awaitable, Callable, Iterator
from typing import Any

import httpx
import pytest

from server.auth import machines
from server.auth.context import set_current_auth
from server.auth.jwt import AuthInfo
from server.core.datetimes import naive_utc_now_ms
from server.core.errors import ValidationError
from server.identity.api.models_namespace_catalog import NamespaceRegisterOntologyInput
from server.identity.api.models_ontology_inherited import NamespaceSetInheritedOntologyInput
from server.identity.app import namespace_ontology, ontology_inherited
from server.knowledge.api.models_knowledge import KnowledgeDeleteInput, KnowledgeGetInput
from server.knowledge.api.models_links import LinksRequest
from server.knowledge.app import facet_reads, item_links_read, item_links_write, source_profile
from server.knowledge.app.document_effects import WriteContext
from server.knowledge.app.document_reads import handle_knowledge_get
from server.knowledge.app.writes import handle_knowledge_delete
from server.knowledge.domain.addresses import canonical
from server.knowledge.domain.facet_counts import DeclaredField
from server.knowledge.domain.source_profile import SourceProfile
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR
from server.knowledge.store import sources as sources_store
from server.knowledge.store.documents import DocumentRow
from server.operations.base import Role
from tests.fixtures import linked_corpus as corpus
from tests.integration._consolidation import process_stores
from tests.integration._in_process import drain, stores
from tests.integration._mirrored_copy import document
from tests.integration._resources import past_rate_limit_sync, residue, unique_org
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
    """`call()` as `caller`, in a task of its own, so what one caller's request keeps for
    the rest of it (its fan-out, its labels) never serves another caller's."""

    async def bound() -> T:
        set_current_auth(caller)
        return await call()

    return await asyncio.create_task(bound())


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


async def _hide(org: str, name: str) -> Any:
    """Hide the seed relation `name` in the namespace: a register keeps a seed relation's
    status, so hiding it is how a namespace retires it."""
    body = NamespaceSetInheritedOntologyInput(
        org=org, namespace=NS, kind="relation_verb", name=name, action="hide"
    )
    admin = _caller(org, "ops@example.com", Role.ADMIN)
    return await _as(
        admin, lambda: ontology_inherited.handle_namespace_set_inherited_ontology(body)
    )


async def _get(org: str, *, derived: bool = True) -> Any:
    links = LinksRequest(authority="all", derived=derived)
    read = KnowledgeGetInput(org=org, namespace=NS, source_uri=TICKET, links=links)
    reader = _caller(org, "bo@example.com", Role.VIEWER)
    return await _as(reader, lambda: handle_knowledge_get(read))


def _derived(got: Any) -> list[tuple[str, str, list[str], dict[str, list[str]] | None]]:
    assert got.graph is not None
    return [(e.relation, e.to, e.via, e.projected) for e in got.graph.edges if e.derived]


def _naming(ch_client: Any, org: str, text: str) -> set[str]:
    """The tables with a row of `org` that holds `text` in any column."""
    return {
        table
        for table in residue(ch_client, "loom", frozenset({org}))
        if ch_client.query(
            f"SELECT count() FROM loom.`{table}` WHERE org = {{org:String}}"
            " AND position(formatRowNoNewline('JSONEachRow', *), {text:String}) > 0",
            parameters={"org": org, "text": text},
        ).result_rows[0][0]
    }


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
        named = _naming(ch_client, org, RULE)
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
    # Nothing a read derives is stored, in any table.
    assert named - {"audit_log"} == {"namespace_ontology"}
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
        await _hide(org, "references")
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


# --- the linked corpus ----------------------------------------------------------------


@pytest.fixture
def corpus_open(gate_open: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """`gate_open`, and the gates the corpus's entity record writer waits on."""
    corpus.open_writers(monkeypatch)


async def _corpus(org: str, ch_client: Any) -> None:
    """The linked corpus with `fix_lines`, inside `stores()`."""
    c = await corpus.seed(org, ch_client, version=time.time_ns())
    corpus.add_fix_lines(ch_client, c)


async def _fix_lines(caller: AuthInfo, item: str) -> Any:
    """`knowledge.get` of `item` with every link and the derived ones, as `caller`."""
    links = LinksRequest(authority="all", derived=True)
    read = KnowledgeGetInput(org=caller.org, namespace=corpus.ENG, source_uri=item, links=links)
    return await _as(caller, lambda: handle_knowledge_get(read))


def _ends(got: Any) -> dict[str, tuple[list[str], list[str]]]:
    """The linked item of each `fix_lines` edge -> (its `via`, its target branches)."""
    assert got.graph is not None and got.graph.derived_warnings == []
    return {
        e.to: (e.via, e.projected["target_branch"])
        for e in got.graph.edges
        if e.derived and e.relation == corpus.FIX_LINES
    }


def _stored_under(ch_client: Any, org: str, relation: str) -> int:
    """The link and end rows stored under `relation` in `org`."""
    return sum(
        ch_client.query(
            f"SELECT count() FROM {t} WHERE org = {{org:String}} AND relation = {{r:String}}",
            parameters={"org": org, "r": relation},
        ).result_rows[0][0]
        for t in ("loom.item_links", "loom.item_link_ends")
    )


async def test_fix_lines_answers_a_fix_and_its_backport_and_none_once_the_fix_is_deleted(
    ch_client: Any, corpus_open: None
) -> None:
    org = unique_org("derived-corpus")
    writer = AuthInfo(
        subject="ops@example.com",
        org=org,
        namespaces=(corpus.ENG,),
        roles=(Role.WRITER,),
        is_service_account=True,
    )
    fix, backport = corpus.CHANGES[:2]
    async with stores():
        await _corpus(org, ch_client)
        before = await _fix_lines(corpus.reader(org), corpus.ISSUES[0])
        gone = KnowledgeDeleteInput(org=org, namespace=corpus.ENG, source_uri=fix)
        await _as(writer, lambda: handle_knowledge_delete(gone))
        after = await _fix_lines(corpus.reader(org), corpus.ISSUES[0])
    assert _ends(before) == {fix: ([], ["main"]), backport: ([fix], ["release-1"])}
    # The backport is reached through the deleted fix alone.
    assert _ends(after) == {}
    assert _stored_under(ch_client, org, corpus.FIX_LINES) == 0


async def test_a_path_through_a_namespace_the_reader_cannot_read_derives_nothing_through_it(
    ch_client: Any, corpus_open: None
) -> None:
    org = unique_org("derived-reach")
    async with stores():
        await _corpus(org, ch_client)
        narrowed = await _fix_lines(corpus.reader(org), corpus.ISSUES[2])
        wide = await _fix_lines(corpus.ops_reader(org), corpus.ISSUES[2])
    fix, carried = corpus.CHANGES[2], corpus.CHANGES[0]
    assert _ends(narrowed) == {fix: ([], ["release-2"])}
    shown = narrowed.graph.model_dump_json()
    assert corpus.OPS_TARGET not in shown and f'"{corpus.OPS}"' not in shown
    assert _ends(wide) == {
        fix: ([], ["release-2"]),
        corpus.OPS_TARGET: ([], []),
        carried: ([corpus.OPS_TARGET], ["main"]),
    }


async def test_loom_fetch_answers_the_derived_links_knowledge_get_does(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`links.derived` is on `loom_fetch`'s hidden list and served when sent."""
    corpus.open_writers(monkeypatch)
    org = unique_org("derived-mcp")
    async with process_stores(control_plane_url):
        await _corpus(org, ch_client)
    token = mint_test_token(
        org=org, namespaces=[corpus.ENG, corpus.OPS], roles=["viewer"], subject="ops-reader"
    )
    at = {
        "namespace": corpus.ENG,
        "source_uri": corpus.ISSUES[2],
        "links": {"derived": True, "authority": "all"},
    }
    headers = {
        "Authorization": f"Bearer {token}",
        "Mcp-Session-Id": uuid.uuid4().hex,
        "Accept": "application/json, text/event-stream",
    }
    http = past_rate_limit_sync(
        lambda: httpx.post(
            f"{control_plane_url}/v1/knowledge.get",
            json={"org": org, **at},
            headers=headers,
            timeout=60,
        )
    )
    assert http.status_code == 200, http.text[:400]
    call = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "loom_fetch", "arguments": at},
    }
    mcp = past_rate_limit_sync(
        lambda: httpx.post(
            f"{control_plane_url}/mcp?toolset=all", json=call, headers=headers, timeout=60
        )
    )
    assert mcp.status_code == 200 and "error" not in mcp.json(), mcp.text[:400]
    result = mcp.json()["result"]
    assert result["isError"] is False, result

    # An MCP reply leaves out empty values.
    def projected(edge: dict[str, Any]) -> str:
        held = {k: v for k, v in (edge.get("projected") or {}).items() if v}
        return json.dumps(held, sort_keys=True)

    def derived(graph: dict[str, Any]) -> list[tuple[Any, ...]]:
        return sorted(
            (e["to"], e["relation"], e["hop"], e.get("via") or "", projected(e))
            for e in graph["edges"]
            if e.get("derived")
        )

    over_http = derived(http.json()["graph"])
    assert {edge[0] for edge in over_http} == {
        corpus.CHANGES[2],
        corpus.OPS_TARGET,
        corpus.CHANGES[0],
    }
    assert derived(result["structuredContent"]["graph"]) == over_http
