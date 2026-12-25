"""knowledge.get of several documents (`items`): each answered in the order named with the
namespace it was read in; an item the caller cannot read answers byte for byte as a
missing one, with no read of it; each other namespace the caller reads leaves its audit
row and is judged by its history rules before any read; the count bound is a live setting
its refusal names; items past the reply budget are deferred and read by the answer's one
`cut.next`, and a deferred item keeps no publication proof of its read; the fields of a
read of one document are refused beside `items`, and a catalogue card's item beside the
fields a card refuses, before any read, while `links` is named in `ignored_args` and no
item's links are read; `fields` projects each item; the receipts name
only the items the answer served; and under an audience an item in a namespace it does
not read answers as a missing one, every continuation reads for the same audience and
the answer echoes it."""

from __future__ import annotations

import asyncio
import dataclasses
import json
from collections import Counter
from collections.abc import Iterator
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError as PydanticValidationError

from server.auth import audience_label, authz
from server.auth import reach as auth_reach
from server.auth.context import set_current_auth
from server.auth.fail_closed import answered_unverified
from server.auth.jwt import AuthInfo
from server.code.domain import units
from server.core import instances, request_tail, request_work
from server.core.diagnostics import private_work
from server.core.errors import (
    BackendUnavailableError,
    LimitExceededError,
    ReplyBudgetTooSmallError,
    ValidationError,
)
from server.core.read_envelope import PAGE_MARGIN_CHARS, LegCoverage, ReplyBudget, bind_budget
from server.identity.app import (
    history_policy,
    namespace_classification,
    policy_gate,
    restricted_access,
)
from server.identity.store import policy as policy_repo
from server.knowledge.api.models_knowledge import (
    FetchItemOut,
    KnowledgeGetInput,
    KnowledgeGetOutput,
)
from server.knowledge.app import (
    catalog,
    catalog_fetch,
    document_reads,
    document_rules,
    fetch_items,
    links_read,
    source_access,
    source_publication,
)
from server.knowledge.app.read_receipts import receipted_knowledge_get
from server.knowledge.domain.catalog_card import card_uri
from server.knowledge.store import documents
from server.memory.app import read_receipts as rr
from server.memory.domain import prompt_fence
from server.memory.domain.read_receipts import (
    CATALOG_CARD,
    DOCUMENT,
    SOURCE_COPY,
    Item,
    ReceiptedDocument,
)
from server.observability import audit, event_args
from server.observability.budget_shape import current_budget_shape, note_budget_shape
from server.operations.base import Role
from server.operations.read_projection import FETCH_ALWAYS
from server.operations.registry import OPERATIONS_BY_NAME
from server.settings import Settings, settings
from server.settings.catalog import OP_SHAPE_BUDGETS_P99_MS
from server.transport import gates

ORG = "acme"
NS = "team"
OTHER = "handbooks"
MIRROR = "acl-" + "0" * 24
# Short texts, and one that takes three of the budgets the paging cases set.
TEXTS = {f"docs/{n}.md": f"Note {n}: the north gate opens at {n} o'clock.\n" for n in range(60)}
LONG = "docs/long.md"
TEXTS[LONG] = "".join(f"Line {n}: the rota for shift {n} starts at the gate.\n" for n in range(400))
BUDGET = 6_000


def _row(namespace: str, uri: str) -> documents.DocumentRow:
    return documents.DocumentRow(
        org=ORG,
        namespace=namespace,
        source_uri=uri,
        doc_id="22222222-2222-4222-8222-222222222222",
        content=TEXTS[uri],
        title=uri,
        version=10,
        revision=3,
        content_sha256="a" * 64,
        ingested_at=datetime(2025, 1, 1, tzinfo=UTC),
    )


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, Any]]:
    """Every address of TEXTS stored in NS and OTHER; `denied` names the namespaces the
    caller cannot read and `unverified` those whose check fails, `reads` counts each row
    read by its (namespace, address) and `replacers` each namespace a replacer was looked
    up in."""
    state: dict[str, Any] = {
        "denied": set(),
        "unverified": set(),
        "reads": Counter(),
        "replacers": [],
    }

    async def get_one(org: str, namespace: str, uri: str, **_: Any) -> Any:
        state["reads"][namespace, uri] += 1
        return _row(namespace, uri) if namespace in (NS, OTHER) and uri in TEXTS else None

    reach = authz.row_reach

    async def row_reach(org: str, namespace: str, role: Any = authz.Role.VIEWER) -> bool | None:
        if namespace in state["unverified"]:
            return None
        if namespace in state["denied"] or role > authz.Role.VIEWER:  # a viewer's token
            return False
        return await reach(org, namespace, role)  # auth off: a mirror's name still refused

    replacers = links_read.replacers

    async def spied(org: str, keys: Any) -> Any:
        state["replacers"].extend(namespace for namespace, _ in keys)
        return await replacers(org, keys)

    monkeypatch.setattr(
        source_access, "prepare", AsyncMock(return_value=SimpleNamespace(marked=False))
    )
    monkeypatch.setattr(documents, "get_one", AsyncMock(side_effect=get_one))
    monkeypatch.setattr(authz, "row_reach", row_reach)
    monkeypatch.setattr(links_read, "replacers", spied)
    yield state


def _items(*addresses: str | tuple[str, str], **fields: Any) -> KnowledgeGetInput:
    named = [
        {"source_uri": a} if isinstance(a, str) else {"namespace": a[0], "source_uri": a[1]}
        for a in addresses
    ]
    return KnowledgeGetInput.model_validate({"org": ORG, "namespace": NS, "items": named, **fields})


async def _get(input: KnowledgeGetInput, budget: int | None = None) -> KnowledgeGetOutput:
    with bind_budget(ReplyBudget(budget, "call" if budget else None)):
        return await document_reads.handle_knowledge_get(input)


def _dumped(answer: Any) -> dict[str, Any]:
    return dict(json.loads(json.dumps(answer.model_dump(mode="json"), default=str)))


def _addresses(out: KnowledgeGetOutput) -> list[tuple[str | None, str]]:
    return [(item.namespace, item.source_uri) for item in out.items or []]


async def test_items_answer_in_order_with_their_namespace(world: dict[str, Any]) -> None:
    out = await _get(_items("docs/2.md", (OTHER, "docs/1.md"), (NS, "docs/3.md")))
    assert _addresses(out) == [(NS, "docs/2.md"), (OTHER, "docs/1.md"), (NS, "docs/3.md")]
    assert [item.content for item in out.items or []] == [
        TEXTS["docs/2.md"],
        TEXTS["docs/1.md"],
        TEXTS["docs/3.md"],
    ]
    assert all(item.found and not item.deferred for item in out.items or [])
    assert (out.found, out.source_uri, out.truncated, out.cut) == (True, "", False, None)


async def test_the_answer_of_several_serves_its_items_and_no_document_field(
    world: dict[str, Any],
) -> None:
    """Fails when a read of several documents serves a field of a read of one beside its
    items, or a read of one serves `items`."""
    out = _dumped(await _get(_items("docs/1.md", "docs/404.md")))
    assert list(out) == ["coverage", "truncated", "cut", "found", "source_uri", "items"]
    assert (out["found"], out["source_uri"]) == (True, "")
    # The coverage of the whole read: the one document found of the two named.
    assert [(leg["leg"], leg["hits"]) for leg in out["coverage"]["legs"]] == [("knowledge", 1)]
    assert [item["deferred"] for item in out["items"]] == [False, False]
    one = _dumped(await _get(KnowledgeGetInput(org=ORG, namespace=NS, source_uri="docs/1.md")))
    assert "items" not in one and "deferred" not in one and one["content"] == TEXTS["docs/1.md"]


async def test_an_unreadable_item_answers_as_a_missing_one(world: dict[str, Any]) -> None:
    """A namespace the token lacks, a mirror's name and the name of another org's
    namespace (read in the token's org) answer as a missing address in a readable one,
    and none of them is read or has its replacer looked up."""
    world["denied"] |= {"restricted", "partner"}
    out = await _get(
        _items(
            ("restricted", "docs/1.md"),
            (MIRROR, "docs/1.md"),
            ("partner", "docs/1.md"),
            (OTHER, "docs/404.md"),
        )
    )
    dumped = [_dumped(item) for item in out.items or []]
    for item in dumped:
        item.pop("namespace"), item.pop("source_uri")
    assert dumped[0] == dumped[1] == dumped[2] == dumped[3]
    assert dumped[3]["found"] is False
    assert set(world["reads"]) == {(OTHER, "docs/404.md")}
    assert world["replacers"] == [OTHER]
    # The answer's coverage is that of four addresses that hold nothing.
    missing = await _get(_items(*((OTHER, f"docs/40{i}.md") for i in range(4, 8))))
    assert out.coverage is not None and missing.coverage is not None
    assert out.coverage.model_dump() == missing.coverage.model_dump()


async def test_fresh_items_that_read_one_live_source_name_it_once(
    world: dict[str, Any],
) -> None:
    """Fails when the answer's coverage is complete while one of two fresh reads of the
    same live source failed, says the source was not searched while the other read served
    its rows, or counts the hits of one read alone."""
    legs = {
        "docs/1.md": LegCoverage(leg="live:team/issues", state="unavailable", reason="timeout"),
        "docs/2.md": LegCoverage(leg="live:team/issues", state="searched", hits=2),
    }

    async def read_one(inp: KnowledgeGetInput) -> KnowledgeGetOutput:
        out = KnowledgeGetOutput(found=True, source_uri=inp.source_uri, content="text")
        out._fresh_leg = legs[inp.source_uri]
        return out

    out = await fetch_items.handle_items(_items(*legs, fresh=True), read_one, None)
    assert out.coverage is not None and not out.coverage.complete
    assert [leg.model_dump(exclude_none=True) for leg in out.coverage.legs] == [
        {"leg": "knowledge", "state": "searched", "hits": 2},
        {"leg": "live:team/issues", "state": "partial", "reason": "timeout", "hits": 2},
    ]
    assert "Partly searched: live source team/issues (timed out)." in out.coverage.summary


async def test_an_unverifiable_item_check_fails_closed(world: dict[str, Any]) -> None:
    world["unverified"].add(OTHER)
    with request_work.bind(request_work.begin()):
        out = await _get(_items("docs/1.md", (OTHER, "docs/2.md")))
        marked = answered_unverified()
    assert [item.found for item in out.items or []] == [True, False]
    assert marked and (OTHER, "docs/2.md") not in world["reads"]


async def test_a_failed_item_check_answers_as_missing_and_reads_on(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A namespace check that raises is answered as one that could not be verified, as
    for any namespace a reference names: the item answers as a missing one, the request is
    marked unverified, and the other checks and items are read."""
    in_scope = authz.row_in_scope

    async def row_in_scope(org: str, namespace: str, role: Any) -> bool:
        if namespace == "vault":
            raise BackendUnavailableError("grants unread")
        return await in_scope(org, namespace, role)

    monkeypatch.setattr(authz, "row_in_scope", row_in_scope)
    with request_work.bind(request_work.begin()):
        out = await _get(_items(("vault", "docs/1.md"), (OTHER, "docs/2.md")))
        marked = answered_unverified()
    assert [item.found for item in out.items or []] == [False, True]
    assert marked and ("vault", "docs/1.md") not in world["reads"]


# A `forbid` rule on `knowledge.get` whose leaf always holds (a count is never below zero).
_DENY_EVERY_GET = {
    "policy_id": "no-reads-here",
    "effect": "forbid",
    "actions": ["knowledge.get"],
    "condition": json.dumps(
        {
            "op": "count_within",
            "within": "1h",
            "operation": ["memory.set"],
            "cmp": "gte",
            "value": 0,
        }
    ),
    "description": "",
    "enabled": True,
    "mode": "inherit",
}


@pytest.fixture
def enforced(monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, list[Any]]]:
    """The deployment enforces, OTHER holds `_DENY_EVERY_GET` and no other namespace holds
    a rule: `read` lists each (org, namespace) whose rules were read, `decisions` each
    decision row written."""
    state: dict[str, list[Any]] = {"read": [], "decisions": []}

    async def list_rules(org: str, namespace: str, **_: Any) -> list[dict[str, Any]]:
        state["read"].append((org, namespace))
        return [_DENY_EVERY_GET] if namespace == OTHER else []

    async def insert_decision(row: dict[str, Any], **_: Any) -> None:
        state["decisions"].append(row)

    class _Trace:
        async def query_all(self, _sql: str, _params: Any = None) -> list[dict[str, int]]:
            return [{"protected_history": 0, "n": 0}]

    async def flushed() -> None:
        return None

    monkeypatch.setattr(settings, "policy_mode", "enforce")
    monkeypatch.setattr(policy_repo, "list_rules", list_rules)
    monkeypatch.setattr(policy_repo, "insert_decision", insert_decision)
    monkeypatch.setattr("server.core.ch.get_client", _Trace)
    monkeypatch.setattr(
        "server.observability.events.get_emitter", lambda: SimpleNamespace(flush_now=flushed)
    )
    history_policy.invalidate()
    yield state
    history_policy.invalidate()


async def test_an_item_namespace_s_rules_refuse_the_call_before_any_read(
    world: dict[str, Any], enforced: dict[str, list[Any]]
) -> None:
    """A rule of a namespace an item is read in judges the call as it judges a call that
    names that namespace: its denial refuses the whole call, before any item is read, and
    its decision row is filed there under the call's labels. The call's own namespace,
    which the transport's gate asked, is not asked again, and the rules of a namespace
    the caller cannot read are never read."""
    world["denied"].add("vault")
    labels = {"agent": "bot", "user_id": "u1", "session_id": "-"}
    with request_work.bind(request_work.begin()):
        op = OPERATIONS_BY_NAME["knowledge.get"]
        policy_gate.keep_call(
            op, labels, {}, request_id="r", asked=(ORG, NS), exposed_as=("bot", "u1", "-")
        )
        with pytest.raises(policy_gate.PolicyForbiddenError) as raised:
            await _get(_items("docs/1.md", ("vault", "docs/2.md"), (OTHER, "docs/3.md")))
        await policy_gate.drain()
    assert raised.value.status_code == 403
    assert enforced["read"] == [(ORG, OTHER)] and not world["reads"]
    [row] = enforced["decisions"]
    assert (row["namespace"], row["agent"], row["user_id"], row["enforced"]) == (
        OTHER,
        "bot",
        "u1",
        True,
    )


async def test_an_item_namespace_is_judged_only_for_a_kept_call(
    world: dict[str, Any], enforced: dict[str, list[Any]]
) -> None:
    """With no call the transport's gate kept (a handler another op runs) no rule is read,
    as for a row's namespace."""
    out = await _get(_items("docs/1.md", (OTHER, "docs/3.md")))
    assert [item.found for item in out.items or []] == [True, True]
    assert enforced["read"] == []


async def test_an_item_in_a_restricted_namespace_leaves_one_audit_row(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """One `namespace.restricted_access` row for a restricted namespace items are read in,
    however many it holds, as a call that names it leaves. None here for the call's own
    namespace, whose row the transport's gate writes, nor for one the caller cannot
    read."""
    rows: list[tuple[str, str, str, str]] = []

    async def emit(event_type: str, *, namespace: str, subject: dict[str, Any], **_: Any) -> str:
        rows.append((event_type, namespace, subject["op"], subject["transport"]))
        return ""

    async def row_reach(org: str, namespace: str, role: Any = Role.VIEWER) -> bool:
        return namespace != "vault"

    monkeypatch.setattr(audit, "emit", emit)
    monkeypatch.setattr(namespace_classification, "is_restricted_cached", lambda _o, _n: True)
    monkeypatch.setattr(authz, "row_reach", row_reach)
    viewer = AuthInfo(
        subject="ana",
        org=ORG,
        namespaces=(NS, OTHER),
        roles=(Role.VIEWER,),
        is_service_account=False,
    )
    set_current_auth(viewer)
    # The scope the transport's gate admitted the call in, and wrote the row of.
    request_work.begin().admitted = (ORG, NS)
    out = await _get(
        _items("docs/1.md", (OTHER, "docs/2.md"), (OTHER, "docs/3.md"), ("vault", "docs/4.md"))
    )
    assert [item.found for item in out.items or []] == [True, True, True, False]
    assert rows == [("namespace.restricted_access", OTHER, "knowledge.get", "op")]


def _reach(sent: str) -> auth_reach.Reach:
    """The reach of a call that names the audience `sent` for a caller it narrows."""
    return auth_reach.Reach(org=ORG, audience=auth_reach.parse_audience(sent))


@pytest.fixture
def audience_reads(monkeypatch: pytest.MonkeyPatch) -> set[str]:
    """The namespaces every audience reads, NS alone unless a test adds one."""
    reads = {NS}

    async def namespaces(org: str, audience: auth_reach.Audience) -> frozenset[str]:
        return frozenset(reads)

    monkeypatch.setattr(auth_reach, "_namespaces", namespaces)
    return reads


@pytest.mark.parametrize("sent", ["group:g", "everyone", "public", "user:pat"])
async def test_an_item_the_audience_does_not_read_answers_as_a_missing_one(
    world: dict[str, Any], audience_reads: set[str], sent: str
) -> None:
    """Fails when an item in a namespace the caller reads and the call's audience does not
    is served: it answers byte for byte as a missing address, is neither read nor has its
    replacer looked up, and is noted as withheld, while the same item is served once the
    audience reads its namespace."""
    asked = _items("docs/1.md", (OTHER, "docs/2.md"), "docs/404.md")
    with auth_reach.bound(_reach(sent)):
        out = await _get(asked)
        withheld = auth_reach.withheld_namespaces()
    first, cut, missing = (_dumped(item) for item in out.items or [])
    assert first["found"] is True and first["content"] == TEXTS["docs/1.md"]
    assert (cut.pop("namespace"), missing.pop("namespace")) == (OTHER, NS)
    cut.pop("source_uri"), missing.pop("source_uri")
    assert cut == missing and cut["found"] is False
    assert (OTHER, "docs/2.md") not in world["reads"] and OTHER not in world["replacers"]
    assert withheld == {OTHER}
    # The answer's coverage is that of a call whose second address holds nothing.
    with auth_reach.bound(_reach(sent)):
        absent = await _get(_items("docs/1.md", "docs/405.md", "docs/404.md"))
    assert out.coverage is not None and absent.coverage is not None
    assert out.coverage.model_dump() == absent.coverage.model_dump()
    audience_reads.add(OTHER)
    with auth_reach.bound(_reach(sent)):
        out = await _get(asked)
        assert not auth_reach.withheld_namespaces()
    assert [item.found for item in out.items or []] == [True, True, False]
    assert (out.items or [])[1].content == TEXTS["docs/2.md"]


async def test_the_continuations_of_items_read_for_the_same_audience(
    world: dict[str, Any], audience_reads: set[str]
) -> None:
    """Fails when the call that reads the deferred items, or the page of a long first item,
    drops the audience the request named, here by its header or token claim rather than
    its argument: the next call would read for the caller alone. The answer still fits
    its budget with the audience in its `cut.next`."""
    names = [f"docs/{n}.md" for n in range(12)]
    with auth_reach.bound(_reach("group:g")):
        out = await _get(_items(*names, reply_chars=BUDGET), BUDGET)
        assert out.cut is not None and out.cut.next is not None
        arguments = out.cut.next.arguments
        assert arguments["audience"] == "group:g"
        assert units.reply_chars(out.model_dump(mode="json")) <= BUDGET
        rest = await _get(KnowledgeGetInput(org=ORG, **arguments), BUDGET)
        assert rest.cut is not None and rest.cut.next is not None
        assert rest.cut.next.arguments["audience"] == "group:g"
        paged = await _get(_items(LONG, "docs/1.md", reply_chars=BUDGET), BUDGET)
    first = (paged.items or [])[0]
    assert first.cut is not None and first.cut.next is not None
    assert first.cut.next.arguments["audience"] == "group:g"


@pytest.mark.parametrize("fields", [None, ["title"]])
async def test_an_answer_echoes_the_audience_it_was_served_for(
    world: dict[str, Any], audience_reads: set[str], fields: list[str] | None
) -> None:
    """Fails when the answer of a read of several, or a read projected by `fields`, drops
    the audience echo the transport sets: a client that named an audience reads an answer
    without it as one kept to no audience."""
    op = OPERATIONS_BY_NAME["knowledge.get"]
    with auth_reach.bound(_reach("group:g")):
        several = gates.echoed(op, await _get(_items("docs/1.md", "docs/2.md", fields=fields)))
        one = KnowledgeGetInput(org=ORG, namespace=NS, source_uri="docs/1.md", fields=fields)
        single = gates.echoed(op, await _get(one))
    sent = _dumped(several)
    assert sent["audience"] == "group:g"
    assert set(sent) == {"coverage", "found", "source_uri", "truncated", "cut", "items", "audience"}
    assert all("audience" not in item for item in sent["items"])
    assert _dumped(single)["audience"] == "group:g"


async def test_twenty_one_items_name_the_setting(world: dict[str, Any]) -> None:
    asked = _items(*(f"docs/{n}.md" for n in range(21)))
    with pytest.raises(LimitExceededError) as raised:
        await _get(asked)
    detail = raised.value.extra
    assert (detail["reason"], detail["setting"], detail["limit"], detail["sent"]) == (
        "limit_exceeded",
        "knowledge_fetch_max_items",
        20,
        21,
    )
    assert "items: 21 sent, at most 20 (setting knowledge_fetch_max_items)." in str(raised.value)
    assert not world["reads"]


async def test_an_admin_raises_the_limit_live(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "knowledge_fetch_max_items", 50)
    out = await _get(_items(*(f"docs/{n}.md" for n in range(50))))
    assert len(out.items or []) == 50 and all(item.found for item in out.items or [])


async def test_items_past_the_budget_defer_with_a_working_next(world: dict[str, Any]) -> None:
    """Fails when the answer outgrows its budget, a deferred item carries a field besides
    its address, the answer names a top-level `next`, `cut.next` names other items than
    the deferred ones, or an item past the first read's batch is read."""
    names = [f"docs/{n}.md" for n in range(12)]
    out = await _get(_items(*names, reply_chars=BUDGET), BUDGET)
    assert units.reply_chars(out.model_dump(mode="json")) <= BUDGET
    items = out.items or []
    kept = sum(not item.deferred for item in items)
    assert 1 < kept < len(names)
    assert all(item.found is None and item.deferred for item in items[kept:])
    assert _dumped(items[-1]) == {
        "found": None,
        "source_uri": names[-1],
        "namespace": NS,
        "deferred": True,
    }
    assert "next" not in _dumped(out) and out.truncated
    assert out.cut is not None and out.cut.next is not None
    assert out.cut.reason == "reply_budget" and out.cut.remaining == len(names) - kept
    arguments = out.cut.next.arguments
    assert arguments == {
        "namespace": NS,
        "items": [{"source_uri": uri} for uri in names[kept:]],
        "reply_chars": BUDGET,
    }
    # The reads of one batch run side by side; an item after it is read by `cut.next`.
    assert not world["reads"][NS, names[-1]]
    rest = await _get(KnowledgeGetInput(org=ORG, **arguments), BUDGET)
    served = [item.content for item in rest.items or [] if not item.deferred]
    assert served and served == [TEXTS[uri] for uri in names[kept : kept + len(served)]]


async def test_copied_items_are_measured_as_mcp_fences_them(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when items copied from outside Loom are measured unfenced: MCP sends their
    text fenced, with the line that says what the markers mean, so under a budget that
    holds three of them as HTTP sends them fewer are served, and the reply as MCP sends it
    stays within the budget."""
    plain = documents.get_one

    async def copied(*args: Any, **kw: Any) -> Any:
        row = await plain(*args, **kw)
        return None if row is None else row.model_copy(update={"source_class": "imported"})

    monkeypatch.setattr(documents, "get_one", copied)
    asked = _items(*(f"docs/{n}.md" for n in range(6)), reply_chars=BUDGET)
    sizes = [
        units.reply_chars(item.model_dump(mode="json")) for item in (await _get(asked)).items or []
    ]
    # What the rest take as deferred is measured at the widest `reply_chars`, whatever it is.
    budget = ReplyBudget(BUDGET, "call")
    held = fetch_items._held(
        asked, asked.items or [], budget, None, settings.knowledge_fetch_max_items
    )
    chars = held + sum(sizes[:3])
    asked = asked.model_copy(update={"reply_chars": chars})
    over_http = await _get(asked, chars)
    with bind_budget(ReplyBudget(chars, "call", fences_copied_text=True)):
        over_mcp = await document_reads.handle_knowledge_get(asked)

    def served(out: KnowledgeGetOutput) -> int:
        return sum(not item.deferred for item in out.items or [])

    assert served(over_http) == 3 and 0 < served(over_mcp) < 3
    sent, count = prompt_fence.fence_untrusted(
        over_mcp.model_dump(mode="json"), prompt_fence.new_nonce()
    )
    assert count and units.reply_chars(sent) + len(prompt_fence.UNTRUSTED_NOTE) + 1 <= chars


async def test_a_chain_of_cut_next_reads_every_item(world: dict[str, Any]) -> None:
    names = [f"docs/{n}.md" for n in range(15)]
    answers = [await _get(_items(*names, reply_chars=BUDGET), BUDGET)]
    while (cut := answers[-1].cut) is not None and cut.next is not None:
        assert len(answers) < 20
        answers.append(await _get(KnowledgeGetInput(org=ORG, **cut.next.arguments), BUDGET))
    served = [item for out in answers for item in out.items or [] if not item.deferred]
    assert [item.content for item in served] == [TEXTS[uri] for uri in names]


async def test_an_items_call_is_priced_as_its_own_shape(world: dict[str, Any]) -> None:
    """Noted in the request's own context, not in an item read's gathered task."""
    assert fetch_items.ITEMS_SHAPE in OP_SHAPE_BUDGETS_P99_MS["knowledge.get"]
    note_budget_shape("")
    await _get(_items("docs/1.md", (OTHER, "docs/2.md")))
    assert current_budget_shape() == fetch_items.ITEMS_SHAPE


async def test_an_answer_with_no_budget_is_not_measured(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    def measured(_: Any) -> int:
        raise AssertionError("measured with no reply budget")

    monkeypatch.setattr(fetch_items, "units", SimpleNamespace(reply_chars=measured))
    out = await _get(_items(*(f"docs/{n}.md" for n in range(10))))
    assert all(item.found for item in out.items or [])


async def test_the_namespace_checks_run_a_few_at_a_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    running, most = 0, 0

    async def row_in_scope(org: str, namespace: str, role: Any) -> bool:
        nonlocal running, most
        running += 1
        most = max(most, running)
        await asyncio.sleep(0)
        running -= 1
        return namespace != "ns-3"

    monkeypatch.setattr(authz, "row_in_scope", row_in_scope)
    names = [f"ns-{n}" for n in range(20)]
    readable = await fetch_items.authorize_items(ORG, names)
    assert readable == set(names) - {"ns-3"}
    assert most == restricted_access._CHECKS_AT_ONCE


async def test_the_first_item_is_paged_not_deferred(world: dict[str, Any]) -> None:
    """A first document longer than the budget is served a page of it, with its own
    `cut.next`, beside the rest deferred; the answer still fits."""
    out = await _get(_items(LONG, "docs/1.md", reply_chars=BUDGET), BUDGET)
    first, second = out.items or []
    assert first.found and not first.deferred and first.truncated
    assert first.cut is not None and first.cut.next is not None
    assert (
        first.cut.next.arguments["source_uri"] == LONG and "items" not in first.cut.next.arguments
    )
    assert (first.content or "") and TEXTS[LONG].startswith(first.content or "")
    assert second.deferred and units.reply_chars(out.model_dump(mode="json")) <= BUDGET


async def test_a_budget_that_serves_no_page_names_the_least_with_the_items(
    world: dict[str, Any],
) -> None:
    """The refusal offers to narrow by `items` and `fields`, never by the top level's
    `chars` or `lines`, which a call of several refuses."""
    with pytest.raises(ReplyBudgetTooSmallError) as raised:
        await _get(_items(LONG, "docs/1.md", "docs/2.md", reply_chars=600), 600)
    detail = raised.value.extra
    assert detail["narrow"] == ["items", "fields"]
    assert detail["next_step"].endswith(
        "narrow the call with items (fewer, or each with its own chars or lines) or fields."
    )
    least = detail["min_reply_chars"]
    out = await _get(_items(LONG, "docs/1.md", "docs/2.md", reply_chars=least), least)
    assert (out.items or [])[0].content and units.reply_chars(out.model_dump(mode="json")) <= least


@pytest.mark.parametrize("sent", [500, 1_000])
@pytest.mark.parametrize("first", ["docs/absent.md", "docs/1.md"])
async def test_a_first_item_with_no_page_to_cut_is_refused_when_it_does_not_fit(
    world: dict[str, Any], first: str, sent: int
) -> None:
    """A missing first item, and one whose `fields` leave `content` out, has no text a
    page could cut: under a budget that leaves it no room beside the rest held as deferred
    the call is refused, naming the least budget that serves it, never answered over the
    budget. The least serves it when sent back as `reply_chars` with more digits than the
    budget refused (500 against a least of four digits)."""
    fields = {} if first == "docs/absent.md" else {"fields": ["title"]}
    asked = _items(first, "docs/2.md", "docs/3.md", reply_chars=sent, **fields)
    with pytest.raises(ReplyBudgetTooSmallError) as raised:
        await _get(asked, sent)
    detail = raised.value.extra
    assert detail["narrow"] == ["items", "fields"] and detail["bound_by"] == "call"
    least = detail["min_reply_chars"]
    out = await _get(asked.model_copy(update={"reply_chars": least}), least)
    assert units.reply_chars(out.model_dump(mode="json")) <= least
    assert [item.deferred for item in out.items or []] == [False, True, True]
    assert out.cut is not None and out.cut.next is not None
    with pytest.raises(ReplyBudgetTooSmallError):
        await _get(asked.model_copy(update={"reply_chars": least - 1}), least - 1)


async def test_a_paged_first_item_fills_the_budget_beside_the_rest(
    world: dict[str, Any],
) -> None:
    """The margin for what the sent reply adds is held once, for the whole answer: the
    page of a long first item takes the budget but that margin and the rest held as
    deferred."""
    out = await _get(_items(LONG, "docs/1.md", reply_chars=BUDGET), BUDGET)
    size = units.reply_chars(out.model_dump(mode="json"))
    margin = PAGE_MARGIN_CHARS
    assert BUDGET - 2 * margin < size <= BUDGET - margin


@pytest.mark.parametrize("sent", ["form", "adds"])
async def test_each_item_is_measured_as_dumped_under_the_reply_s_own_measure(
    world: dict[str, Any], sent: str
) -> None:
    """Fails when an item's read measures through the transport's measure of the reply
    (`ReplyBudget.as_sent`): whether MCP leaves an answer's empty values out turns on every
    item it serves (`lean_results.answer_as_sent`), which no item's read knows, and what
    the reply adds beside the answer, and the clamp of its `reply_chars`, the room `_held`
    keeps holds once. Under a sent form that would leave every value out, or additions
    and a clamp that would take most of the budget, a long first item is served the page a
    budget that sends each item as dumped serves."""
    asked = _items(LONG, "docs/1.md", reply_chars=BUDGET)
    as_dumped = await _get(asked, BUDGET)
    if sent == "form":
        budget = ReplyBudget(BUDGET, "call", sent_form=lambda _answer: {})
    else:
        pad = "x" * (BUDGET // 2)
        budget = ReplyBudget(
            BUDGET, "connection", 2 * BUDGET, sent_adds=lambda answer: {**answer, "pad": pad}
        )
    with bind_budget(budget):
        out = await document_reads.handle_knowledge_get(asked)
    assert (out.items or [])[0].truncated and _dumped(out) == _dumped(as_dumped)


@dataclasses.dataclass(eq=False)
class _Proof:
    """The publication proof of a mirrored copy's read, as the read retains it."""

    uri: str
    mirrored: bool = True

    async def check(self) -> None:
        return None

    def fresh(self) -> bool:
        return True


async def test_a_deferred_item_keeps_no_publication_proof_of_its_read() -> None:
    """The items of a batch are read side by side, each retaining its copy's proof; the
    request keeps the proofs of the items it serves alone, so the check before the reply
    is sent reads again no copy the reply does not carry."""

    async def read_one(one: KnowledgeGetInput) -> KnowledgeGetOutput:
        source_publication.retain(_Proof(one.source_uri))
        return KnowledgeGetOutput(found=True, source_uri=one.source_uri, content="x" * 2_500)

    names = [f"docs/{n}.md" for n in range(6)]
    tail = request_tail._Tail()
    token = request_tail._tail.set(tail)
    try:
        with bind_budget(ReplyBudget(BUDGET, "call")):
            out = await fetch_items.handle_items(_items(*names), read_one, None)
    finally:
        request_tail._tail.reset(token)
    served = [item.source_uri for item in out.items or [] if not item.deferred]
    assert 0 < len(served) < len(names)
    assert sorted(p.owner.uri for p in tail.publications.values()) == served


@pytest.mark.parametrize(
    "field",
    [
        {"source_uri": "docs/1.md"},
        {"lines": {"start": 1, "end": 2}},
        {"chars": {"start": 0}},
        {"known_as_of": "2025-01-01T00:00:00Z"},
        {"revision": 2},
        {"include_turns": True},
        {"turns_cursor": "c"},
        {"draft": "mine"},
        {"draft_id": "11111111-1111-4111-8111-111111111111"},
        {"reply_offset": 0},
        # A continuation's other fields go with its `reply_offset`, as `cut.next` sends them.
        {"reply_offset": 0, "reply_set": "0" * 32},
        {"reply_offset": 0, "reply_unit": "chars"},
    ],
)
async def test_items_with_single_document_options_are_refused(
    world: dict[str, Any], field: dict[str, Any]
) -> None:
    with pytest.raises(ValidationError) as raised:
        await _get(_items("docs/1.md", **field))
    assert raised.value.extra["reason"] == "items_with_source_uri"
    assert raised.value.extra["fields"] == list(field)
    assert not world["reads"]


def _shown_cards(monkeypatch: pytest.MonkeyPatch, *names: str) -> None:
    """The reader is shown the source cards `names` in every namespace, and no other."""

    async def full_card(org: str, namespace: str, card: str, card_type: str = "source") -> Any:
        return SimpleNamespace(name=card) if card in names else None

    async def card_shown(org: str, namespace: str, card: str, card_type: str = "source") -> bool:
        return card in names

    monkeypatch.setattr(catalog, "full_card", full_card)
    monkeypatch.setattr(catalog, "card_shown", card_shown)


@pytest.mark.parametrize("field", ["include_superseded", "include_hidden"])
async def test_a_card_item_with_a_documents_past_or_hidden_text_is_refused_first(
    world: dict[str, Any], field: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a catalogue card's item is checked only once it is read: the call is
    refused before any read, even with the card past where the budget defers."""
    _shown_cards(monkeypatch, "handbook")
    monkeypatch.setattr(document_rules, "require_person", lambda act: None)  # a person asks
    card = card_uri(OTHER, "handbook")
    asked = _items(*(f"docs/{n}.md" for n in range(12)), (OTHER, card), **{field: True})
    with pytest.raises(ValidationError) as raised:
        await _get(asked.model_copy(update={"reply_chars": BUDGET}), BUDGET)
    assert raised.value.message == catalog_fetch.CARD_FIELDS_REFUSED
    assert not world["reads"]


async def test_a_card_address_that_names_no_card_shown_is_read_as_a_document(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """An item's `catalog://` address that names no card the reader is shown is a
    document's, as for a read of one, so it takes `include_superseded`."""
    _shown_cards(monkeypatch, "handbook")
    absent = card_uri(OTHER, "absent")
    out = await _get(_items("docs/1.md", (OTHER, absent), include_superseded=True))
    assert [item.found for item in out.items or []] == [True, False]
    assert world["reads"][OTHER, absent] == 1


async def test_the_refusal_names_the_sent_fields_in_plain_words(world: dict[str, Any]) -> None:
    asked = _items("docs/1.md", source_uri="docs/2.md", lines={"start": 1, "end": 2})
    with pytest.raises(ValidationError) as raised:
        await _get(asked)
    text = str(raised.value)
    assert "send source_uri, lines on a single-document call" in text
    assert "[" not in text and "'" not in text
    assert raised.value.extra["fields"] == ["source_uri", "lines"]


async def test_an_item_range_is_refused_before_any_read(world: dict[str, Any]) -> None:
    bad = KnowledgeGetInput.model_validate(
        {
            "org": ORG,
            "namespace": NS,
            "items": [
                {"source_uri": "docs/1.md"},
                {"source_uri": "docs/2.md", "chars": {"start": 0}, "lines": {"start": 1, "end": 1}},
            ],
        }
    )
    with pytest.raises(ValidationError) as raised:
        await _get(bad)
    assert raised.value.extra["reason"] == "chars_with_lines" and not world["reads"]


async def test_neither_address_is_refused(world: dict[str, Any]) -> None:
    with pytest.raises(ValidationError) as raised:
        await _get(KnowledgeGetInput(org=ORG, namespace=NS))
    assert raised.value.extra["reason"] == "source_uri_required"
    assert str(raised.value) == "source_uri or items is required"


def test_an_item_needs_an_address_and_names_no_unknown_key() -> None:
    with pytest.raises(PydanticValidationError):
        _items("")
    with pytest.raises(PydanticValidationError):
        KnowledgeGetInput.model_validate(
            {"org": ORG, "namespace": NS, "items": [{"source_uri": "a", "char": {"start": 0}}]}
        )
    with pytest.raises(PydanticValidationError):
        KnowledgeGetInput.model_validate({"org": ORG, "namespace": NS, "items": []})


async def test_fields_project_every_item_and_keep_the_address(world: dict[str, Any]) -> None:
    out = _dumped(await _get(_items("docs/1.md", (OTHER, "docs/404.md"), fields=["title"])))
    for item in out["items"]:
        assert {"found", "deferred", "source_uri", "namespace", "title"} <= set(item)
        assert set(item) <= FETCH_ALWAYS | {"title"}
    assert [item["title"] for item in out["items"]] == ["docs/1.md", None]
    # A field every item keeps may be named too, on a call of several or of one.
    kept = _dumped(await _get(_items("docs/1.md", fields=["deferred"])))
    assert set(kept["items"][0]) <= FETCH_ALWAYS and kept["items"][0]["deferred"] is False
    one = KnowledgeGetInput(org=ORG, namespace=NS, source_uri="docs/1.md", fields=["deferred"])
    assert set(_dumped(await _get(one))) <= FETCH_ALWAYS
    # `coverage` is a name the answer keeps, on a call of several or of one.
    covered = _dumped(await _get(_items("docs/1.md", fields=["coverage"])))
    assert covered["coverage"]["legs"][0]["hits"] == 1
    one = KnowledgeGetInput(
        org=ORG, namespace=NS, source_uri="docs/1.md", fields=["content", "coverage"]
    )
    single = _dumped(await _get(one))
    assert single["content"] == TEXTS["docs/1.md"]
    assert single["coverage"]["summary"] == "Searched documents."
    world["reads"].clear()
    with pytest.raises(ValidationError) as raised:
        await _get(_items("docs/1.md", fields=["titel"]))
    assert raised.value.extra["reason"] == "unknown_field" and not world["reads"]
    assert "coverage" in raised.value.extra["known_fields"]


async def test_each_found_item_carries_its_label_from_one_lookup(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an item of a read of several documents carries no label, when a missing
    one carries one, or when the items' namespaces cost a lookup each: one lookup of every
    item's namespace answers each item's read."""
    lookups: list[set[str]] = []

    async def lookup(org: str, namespaces: Any) -> Any:
        lookups.append(set(namespaces))
        return audience_label._Lookup(
            {ns: "public" if ns == OTHER else "internal" for ns in namespaces}
        )

    monkeypatch.setattr(audience_label, "_labels", lookup)
    with request_work.bind(request_work.begin()):
        out = _dumped(await _get(_items("docs/1.md", (OTHER, "docs/2.md"), "docs/404.md")))
    own, other, missing = out["items"]
    assert lookups == [{NS, OTHER}]
    assert (own["audience_label"], other["audience_label"]) == ("internal", "public")
    assert other["_meta"]["ifc"]["audience_label"] == "public"
    assert not {"audience_label", "machine_authored", "_meta"} & missing.keys()


def test_receipts_name_only_served_items() -> None:
    """A served document at its revision, a served copy where its mirror stores it and a
    served card by its key; a deferred item, read or not, and a missing one, none."""
    copy = ReceiptedDocument(MIRROR, "drive:plan#s", 4, "s")
    own = FetchItemOut(found=True, source_uri="docs/1.md", namespace=NS, revision=3)
    copied = FetchItemOut(found=True, source_uri="drive:plan", namespace=NS, revision=4)
    copied._source_copy = copy
    card = FetchItemOut(found=True, source_uri=f"catalog://{NS}/ledger", namespace=NS)
    card._card = rr.card_item(NS, "source", "ledger")
    deferred = FetchItemOut(source_uri="docs/2.md", namespace=NS, deferred=True)
    missing = FetchItemOut(found=False, source_uri="docs/404.md", namespace=NS)
    out = KnowledgeGetOutput(
        found=True, source_uri="", items=[own, copied, card, missing, deferred]
    )
    assert rr.knowledge_get_items(_items("docs/1.md"), out) == [
        Item(DOCUMENT, NS, "docs/1.md", 3),
        Item(SOURCE_COPY, MIRROR, "drive:plan#s", 4, source_id="s"),
        Item(CATALOG_CARD, NS, "source:ledger"),
    ]


async def test_a_deferred_item_read_and_noted_gets_no_receipt(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The batch read every item and noted each; the receipts follow the served ones."""
    noted: list[tuple[str, str]] = []
    note = rr.note_document

    def spy(namespace: str, source_uri: str, **kw: Any) -> None:
        noted.append((namespace, source_uri))
        note(namespace, source_uri, **kw)

    monkeypatch.setattr(document_reads, "note_document", spy)
    names = [f"docs/{n}.md" for n in range(6)]
    out = await _get(_items(*names, reply_chars=BUDGET), BUDGET)
    served = [item.source_uri for item in out.items or [] if not item.deferred]
    assert len(served) < len(names) and len(noted) == len(names)
    items = rr.knowledge_get_items(_items(*names), out) or []
    assert [item.key for item in items] == served


@pytest.fixture
def queued(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Receipts on and every live replica able to erase them: the rows each receipted
    answer queues, in either store."""
    rows: list[dict[str, Any]] = []
    for batch in (rr.RECEIPTS, rr.PRIVATE):
        monkeypatch.setattr(batch, "enqueue", rows.extend)
    monkeypatch.setattr(instances, "live_rows", lambda: [{"schema_version": rr.MIGRATION_V2}])
    monkeypatch.setattr(settings, "read_receipts_enabled", True)
    return rows


async def test_the_queued_receipts_hold_the_served_items_alone(
    queued: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The receipted op under a reply budget holds its receipts until the fitted reply is
    known, then queues one for each item served: the namespace's own document, the copy
    where its mirror stores it and the card; none for a missing item, nor for one the
    batch read and noted but deferred."""
    stored, card, deferred = "drive:plan#s", f"catalog://{NS}/ledger", "docs/long.md"
    # Room for the four labelled items before the long one, which never fits.
    budget = 2 * BUDGET

    async def read_one(one: KnowledgeGetInput) -> KnowledgeGetOutput:
        if one.source_uri == "docs/404.md":
            return KnowledgeGetOutput(found=False, source_uri=one.source_uri)
        out = KnowledgeGetOutput(found=True, source_uri=one.source_uri, revision=3)
        if one.source_uri == "drive:plan":
            with private_work():
                rr.note_document(MIRROR, stored, revision=4)
            out._source_copy = ReceiptedDocument(MIRROR, stored, 4, "s")
        elif one.source_uri == card:
            rr.note_card(one.namespace, "source", "ledger")
            out._card = rr.card_item(one.namespace, "source", "ledger")
        else:
            rr.note_document(one.namespace, one.source_uri, revision=3)
            out.content = "x" * (budget if one.source_uri == deferred else 10)
        return out

    # The read of one document, which the read of several calls for each item.
    monkeypatch.setattr(document_reads, "handle_knowledge_get", read_one)
    asked = _items("docs/1.md", "drive:plan", card, "docs/404.md", deferred, reply_chars=budget)
    with bind_budget(ReplyBudget(budget, "call")), rr.deferring():
        out = await receipted_knowledge_get(asked)
        assert queued == []  # held until the reply is fitted
        await rr.flush_deferred(_dumped(out))
    assert [item.deferred for item in out.items or []] == [False, False, False, False, True]
    assert sorted((row["kind"], row["namespace"], row["item_key"]) for row in queued) == sorted(
        [
            (DOCUMENT, NS, "docs/1.md"),
            (SOURCE_COPY, MIRROR, stored),
            (CATALOG_CARD, NS, "source:ledger"),
        ]
    )


def test_the_ledger_counts_the_items_and_the_deferred() -> None:
    assert event_args.project_args({"items": [{"source_uri": "a"}] * 3}, None)["items"] == "3"
    answer = {"items": [{"deferred": False}, {"deferred": True}, {"deferred": True}]}
    assert event_args.project_result(answer, op_name="knowledge.get")["out_deferred"] == "2"
    assert "out_deferred" not in event_args.project_result({"found": True}, op_name="knowledge.get")


def test_the_wire_bound_is_the_settings_maximum() -> None:
    """Fails when a list the setting's highest value admits is refused at the wire, or the
    wire admits more than any deployment serves."""
    field = Settings.model_fields["knowledge_fetch_max_items"]
    ceiling = next(m.le for m in field.metadata if hasattr(m, "le"))
    lengths = [
        m.max_length
        for m in KnowledgeGetInput.model_fields["items"].metadata
        if hasattr(m, "max_length")
    ]
    assert lengths == [ceiling] and field.default == 20
