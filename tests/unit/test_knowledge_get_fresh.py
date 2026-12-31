"""knowledge.get with `fresh`: each document served is read from its source now beside the
stored copy, which is served as stored; no live text is asked for, the source's title is
masked as a write masks a title and the answer stays within its reply room; a document no
reader binds and a catalogue card answer `no_binding` with the copy byte for byte; a
mirrored copy its reader can no longer open answers as a missing address, with no receipt
and no proof kept; the count bound is a live setting its refusal names; a past time and a
stale cursor are refused before any read; an item the read does not serve (unreadable,
missing or deferred) is never read from its source; the source reads of several
documents start at once, each within the room it held, and with no budget each document
is read once; each read stops within what is left of the request's budget; and the
ledger counts each outcome."""

from __future__ import annotations

import asyncio
import json
import time
from collections import Counter
from collections.abc import Iterator
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from server.auth import authz
from server.code.domain import units
from server.core import request_tail
from server.core.errors import LimitExceededError, PastTimeUnsupportedError
from server.core.fresh import Fresh, FreshUnavailable
from server.core.read_envelope import ReplyBudget, bind_budget
from server.knowledge.api.models_knowledge import KnowledgeGetInput, KnowledgeGetOutput
from server.knowledge.app import (
    document_reads,
    document_rules,
    fetch_items,
    fresh_reads,
    links_read,
    source_access,
    source_documents,
    source_publication,
)
from server.knowledge.app.source_access import Admitted
from server.knowledge.store import documents
from server.live.app import fresh
from server.memory.app import read_receipts as rr
from server.memory.domain.prompt_fence import fence_untrusted
from server.observability import event_args
from server.observability.budget_shape import current_budget_shape, note_budget_shape
from server.operations.applied_fields import APPLIED_FIELDS
from server.settings import settings

ORG = "acme"
NS = "team"
OTHER = "handbooks"
MIRROR = "acl-" + "1" * 24
SID = "11111111-1111-4111-8111-111111111111"
COPY = f"gdrive:plan#{SID}"
TEXTS = {f"docs/{n}.md": f"Note {n}: the north gate opens at {n} o'clock.\n" for n in range(60)}
LONG = "docs/long.md"
TEXTS[LONG] = "".join(f"Line {n}: the rota for shift {n} starts at the gate.\n" for n in range(400))
TEXTS[COPY] = "The plan: the east wing opens on Monday.\n"
UPLOAD = "docs/upload.md"  # a document a person wrote: no source reads it again
TEXTS[UPLOAD] = "An uploaded note about the gate.\n"
CLOUD = "AKIA" + "Q7" * 8  # a cloud key's shape, which the screen masks
TAG = chr(0xE0041)  # a tag character, which the screen removes
READ_AT = datetime(2026, 3, 1, 12, tzinfo=UTC)


def _row(namespace: str, uri: str, source_class: str = "") -> documents.DocumentRow:
    return documents.DocumentRow(
        org=ORG,
        namespace=namespace,
        source_uri=uri,
        source_class=source_class,
        doc_id="22222222-2222-4222-8222-222222222222",
        content=TEXTS[uri],
        title=uri,
        version=10,
        revision=3,
        content_sha256="a" * 64,
        ingested_at=datetime(2025, 1, 1, tzinfo=UTC),
    )


def _changed(**fields: Any) -> Fresh:
    return Fresh(read_at=READ_AT, changed=True, state="present", revision="r-2", **fields)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, Any]]:
    """Every address of TEXTS stored in NS and OTHER and bound to a source but UPLOAD;
    `answers` sets what a source answers for an address (else changed), `verified` lists
    each address read from its source and `deadlines` when each stops, `outcomes` each
    outcome counted, `denied` the namespaces the caller cannot read, `reads` each row read
    and `replacers` each namespace a replacer was looked up in; `source_class` the class
    every row is stored with."""
    state: dict[str, Any] = {
        "answers": {},
        "verified": [],
        "deadlines": [],
        "outcomes": [],
        "denied": set(),
        "reads": Counter(),
        "replacers": [],
        "plan": SimpleNamespace(marked=False),
        "copy": None,
        "source_class": "",
    }

    async def get_one(org: str, namespace: str, uri: str, **_: Any) -> Any:
        state["reads"][namespace, uri] += 1
        held = namespace in (NS, OTHER) and uri in TEXTS and uri != COPY
        return _row(namespace, uri, state["source_class"]) if held else None

    real_item_of = fresh.item_of

    def item_of(org: str, namespace: str, document: Any) -> Any:
        uri = document["source_uri"]
        if uri == UPLOAD:  # the real check: a row no source sync wrote binds no reader
            return real_item_of(org, namespace, document)
        return SimpleNamespace(source_uri=uri, mirrored=document["namespace"] != NS)

    async def verify(item: Any, reach: Any, *, deadline: float | None = None) -> Any:
        state["verified"].append(item.source_uri)
        state["deadlines"].append(deadline)
        await asyncio.sleep(0)
        return state["answers"].get(item.source_uri) or _changed()

    reach = authz.row_reach

    async def row_reach(org: str, namespace: str, role: Any = authz.Role.VIEWER) -> bool | None:
        if namespace in state["denied"] or role > authz.Role.VIEWER:
            return False
        return await reach(org, namespace, role)

    replacers = links_read.replacers

    async def spied(org: str, keys: Any) -> Any:
        state["replacers"].extend(namespace for namespace, _ in keys)
        return await replacers(org, keys)

    async def copy_of(plan: Any, namespace: str, source_uri: str, **_: Any) -> Any:
        if state["copy"] is None or source_uri != "gdrive:plan":
            return None
        return source_documents.CheckedDocument(Admitted(namespace, {}, {}), state["copy"])

    monkeypatch.setattr(source_access, "prepare", AsyncMock(side_effect=lambda *_: state["plan"]))
    monkeypatch.setattr(documents, "get_one", AsyncMock(side_effect=get_one))
    monkeypatch.setattr(source_documents, "get", AsyncMock(side_effect=copy_of))
    retain = source_publication.retain_document
    monkeypatch.setattr(source_publication, "retain_document", MagicMock(side_effect=retain))
    monkeypatch.setattr(fresh, "item_of", item_of)
    monkeypatch.setattr(fresh, "verify", verify)
    monkeypatch.setattr(
        fresh_reads.metrics,
        "record_fetch_fresh",
        lambda *, outcome: state["outcomes"].append(outcome),
    )
    monkeypatch.setattr(authz, "row_reach", row_reach)
    monkeypatch.setattr(links_read, "replacers", spied)
    yield state


def _one(uri: str, **fields: Any) -> KnowledgeGetInput:
    return KnowledgeGetInput(org=ORG, namespace=NS, source_uri=uri, **fields)


def _items(*addresses: str | tuple[str, str], **fields: Any) -> KnowledgeGetInput:
    named = [
        {"source_uri": a} if isinstance(a, str) else {"namespace": a[0], "source_uri": a[1]}
        for a in addresses
    ]
    return KnowledgeGetInput.model_validate({"org": ORG, "namespace": NS, "items": named, **fields})


async def _get(
    input: KnowledgeGetInput, budget: int | None = None, *, fenced: bool = False
) -> KnowledgeGetOutput:
    """`knowledge.get` under `budget`, measured as MCP fences copied text when `fenced`."""
    reply = ReplyBudget(budget, "call" if budget else None, fences_copied_text=fenced)
    with bind_budget(reply):
        return await document_reads.handle_knowledge_get(input)


def _dumped(answer: Any) -> dict[str, Any]:
    return dict(json.loads(json.dumps(answer.model_dump(mode="json"), default=str)))


def _retained() -> int:
    return source_publication.retain_document.call_count  # type: ignore[attr-defined]


async def test_a_bound_document_answers_its_source_now_beside_the_copy(
    world: dict[str, Any],
) -> None:
    out = await _get(_one("docs/1.md", fresh=True))
    assert out.content == TEXTS["docs/1.md"]
    assert out.fresh is not None and out.fresh_unavailable is None
    assert (out.fresh.state, out.fresh.changed, out.fresh.revision) == ("present", True, "r-2")
    assert world["verified"] == ["docs/1.md"] and world["outcomes"] == ["changed"]
    assert _dumped(out)["fresh"]["read_at"].startswith("2026-03-01T12:00:00")


@pytest.mark.parametrize("person", [False, True])
async def test_the_source_is_served_as_the_screen_serves_a_document(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch, person: bool
) -> None:
    """No live text is served, so a credential, a comment or a tag character the source
    holds now reaches no reader, a person reading hidden passages included; the title is
    masked as a write masks one, and a link a stored link could not be is left out."""
    if person:  # a person over HTTP, who may read the hidden passages of the copy
        monkeypatch.setattr(document_rules, "require_person", lambda act, **_: None)
    world["answers"]["docs/1.md"] = _changed(
        title=f"Plan {CLOUD} A{TAG}B", permalink="http://docs.example.com/plan"
    )
    out = await _get(_one("docs/1.md", fresh=True, include_hidden=person))
    assert out.fresh is not None and out.fresh.permalink is None
    assert out.fresh.title == "Plan [secret removed: cloud_key] AB"
    assert "text" not in _dumped(out)["fresh"]
    served = json.dumps(out.model_dump(mode="json"), ensure_ascii=False)
    assert CLOUD not in served and "hidden note" not in served and TAG not in served


async def test_a_title_the_sources_allow_patterns_match_is_kept(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.knowledge.app import screening
    from server.knowledge.domain.source_controls import Controls

    allowed = screening.policy_for(Controls("s-1", secret_allow_patterns=(CLOUD,)))
    asked: list[Any] = []

    async def owner_policy(org: str, namespace: str, tags: Any) -> Any:
        asked.append((org, namespace))
        return allowed

    monkeypatch.setattr(screening, "owner_policy", owner_policy)
    world["answers"]["docs/1.md"] = _changed(title=f"Plan {CLOUD}")
    out = await _get(_one("docs/1.md", fresh=True))
    assert out.fresh is not None and out.fresh.title == f"Plan {CLOUD}"
    assert asked == [(ORG, NS)]
    world["answers"]["docs/2.md"] = _changed(title="Plan")
    await _get(_one("docs/2.md", fresh=True))
    assert asked == [(ORG, NS)]  # a title that holds no value reads no pattern


async def test_a_long_title_is_cut_to_the_answers_room(world: dict[str, Any]) -> None:
    world["answers"]["docs/1.md"] = _changed(
        title="計画" * 512, permalink="https://docs.example.com/" + "p" * 4000, status="open"
    )
    out = await _get(_one("docs/1.md", fresh=True))
    assert out.fresh is not None and out.fresh.title and ("計画" * 512).startswith(out.fresh.title)
    assert out.fresh.permalink is None and out.fresh.status == "open"
    assert units.reply_chars({"fresh": out.fresh.model_dump(mode="json")}) <= (
        fresh_reads.FRESH_CHARS
    )


async def test_a_read_without_fresh_reads_no_source_and_names_no_fresh_field(
    world: dict[str, Any],
) -> None:
    out = _dumped(await _get(_one("docs/1.md")))
    assert "fresh" not in out and "fresh_unavailable" not in out
    assert not world["verified"] and not world["outcomes"]


async def test_a_document_no_source_wrote_answers_no_binding_and_the_copy_as_it_is(
    world: dict[str, Any],
) -> None:
    plain = _dumped(await _get(_one(UPLOAD)))
    out = _dumped(await _get(_one(UPLOAD, fresh=True)))
    assert out.pop("fresh_unavailable") == "no_binding"
    assert out == plain
    assert not world["verified"] and world["outcomes"] == ["no_binding"]


@pytest.mark.parametrize("reason", ["rate_limited", "deadline", "unavailable"])
async def test_a_source_that_cannot_be_read_serves_the_copy_and_says_why(
    world: dict[str, Any], reason: str
) -> None:
    world["answers"]["docs/1.md"] = FreshUnavailable(reason=reason)  # type: ignore[arg-type]
    out = await _get(_one("docs/1.md", fresh=True))
    assert (out.found, out.content, out.fresh, out.fresh_unavailable) == (
        True,
        TEXTS["docs/1.md"],
        None,
        reason,
    )
    assert world["outcomes"] == [reason]


async def test_a_copy_its_reader_can_no_longer_open_answers_as_a_missing_address(
    world: dict[str, Any],
) -> None:
    """Byte for byte the answer of an address that holds no document, with no receipt and
    the regular look-up of what replaced it."""
    world["plan"] = SimpleNamespace(marked=True)
    missing = _dumped(await _get(_one("gdrive:plan", fresh=True)))
    world["copy"] = _row(MIRROR, COPY)
    world["replacers"].clear()
    served = await _get(_one("gdrive:plan", fresh=True))
    assert served.found and served.content == TEXTS[COPY] and served.fresh is not None
    assert _retained() == 1
    world["replacers"].clear()
    world["answers"][COPY] = Fresh(read_at=READ_AT, changed=False, state="no_access")
    out = await _get(_one("gdrive:plan", fresh=True))
    assert _dumped(out) == missing and out.found is False
    assert out._source_copy is None
    assert _retained() == 1
    assert world["replacers"] == [NS]
    assert world["outcomes"] == ["changed"]


@pytest.mark.parametrize("budget", [None, 50_000])
async def test_items_keep_the_proof_of_the_read_they_serve_alone(
    world: dict[str, Any], budget: int | None
) -> None:
    """A mirrored copy read with `fresh` keeps the proof of that read alone, not of the read
    without it that chose it under a budget; one its reader can no longer open, or one its
    stored access list keeps from the reader, answers as missing with no proof kept, no
    receipt and, for the second, no read of its source."""
    choosing = 0 if budget is None else 1  # the reads that only choose the items served
    world["plan"] = SimpleNamespace(marked=True)
    world["copy"] = _row(MIRROR, COPY)
    asked = _items("gdrive:plan", "docs/1.md", fresh=True, reply_chars=budget)
    async with request_tail.streaming_scope():
        with request_tail.publication_group() as kept:
            out = await _get(asked, budget)
    assert [item.found for item in out.items or []] == [True, True]
    assert len(kept.entries) == 1 and _retained() == 1 + choosing
    world["answers"][COPY] = Fresh(read_at=READ_AT, changed=False, state="no_access")
    async with request_tail.streaming_scope():
        with request_tail.publication_group() as kept:
            out = await _get(asked, budget)
    copy, doc = out.items or []
    assert (copy.found, copy.fresh, copy._source_copy) == (False, None, None)
    assert doc.found and doc.fresh is not None
    assert kept.entries == {} and _retained() == 1 + 2 * choosing
    assert [item.key for item in rr.knowledge_get_items(asked, out) or []] == ["docs/1.md"]
    world["copy"], world["verified"] = None, []  # the stored access list keeps it from the reader
    out = await _get(asked, budget)
    assert [item.found for item in out.items or []] == [False, True]
    assert world["verified"] == ["docs/1.md"]


async def test_a_namespace_copy_that_reads_no_access_is_served_with_that_state(
    world: dict[str, Any],
) -> None:
    world["answers"]["docs/1.md"] = Fresh(read_at=READ_AT, changed=False, state="no_access")
    out = await _get(_one("docs/1.md", fresh=True))
    assert out.found and out.content == TEXTS["docs/1.md"]
    assert out.fresh is not None and out.fresh.state == "no_access"
    assert world["outcomes"] == ["no_access"]


async def test_eleven_documents_name_the_setting_before_any_read(world: dict[str, Any]) -> None:
    asked = _items(*(f"docs/{n}.md" for n in range(11)), fresh=True)
    with pytest.raises(LimitExceededError) as raised:
        await _get(asked)
    detail = raised.value.extra
    assert (detail["field"], detail["setting"], detail["limit"], detail["sent"]) == (
        "fresh",
        "knowledge_fetch_fresh_max_items",
        10,
        11,
    )
    assert not world["reads"] and not world["verified"]


async def test_entity_addresses_count_against_the_same_limit(world: dict[str, Any]) -> None:
    entities = [f"entity:instance/i-{n}" for n in range(6)]
    asked = _items(*entities, *(f"docs/{n}.md" for n in range(5)), fresh=True)
    with pytest.raises(LimitExceededError) as raised:
        await _get(asked)
    detail = raised.value.extra
    assert (detail["setting"], detail["limit"], detail["sent"]) == (
        "knowledge_fetch_fresh_max_items",
        10,
        11,
    )
    assert not world["reads"] and not world["verified"]


async def test_an_admin_raises_the_fresh_limit_live(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "knowledge_fetch_fresh_max_items", 50)
    out = await _get(_items(*(f"docs/{n}.md" for n in range(11)), fresh=True))
    assert [item.fresh is not None and item.fresh.changed for item in out.items or []] == [
        True
    ] * 11


@pytest.mark.parametrize(
    "past", [{"revision": 2}, {"known_as_of": datetime(2025, 1, 1, tzinfo=UTC)}]
)
async def test_fresh_at_a_past_time_is_refused_before_any_read(
    world: dict[str, Any], past: dict[str, Any]
) -> None:
    with pytest.raises(PastTimeUnsupportedError, match="reads the source now"):
        await _get(_one("docs/1.md", fresh=True, **past))
    assert not world["reads"] and not world["verified"]


@pytest.mark.parametrize("mirrored", [False, True])
async def test_a_stale_turns_cursor_is_refused_before_the_source_is_read(
    world: dict[str, Any], mirrored: bool
) -> None:
    uri = "docs/1.md"
    if mirrored:
        world["plan"], world["copy"], uri = (
            SimpleNamespace(marked=True),
            _row(MIRROR, COPY),
            "gdrive:plan",
        )
    with pytest.raises(Exception, match="cursor"):
        await _get(_one(uri, fresh=True, include_turns=True, turns_cursor="stale"))
    assert not world["verified"]


async def test_an_item_the_read_does_not_serve_is_not_read_from_its_source(
    world: dict[str, Any],
) -> None:
    world["denied"].add("restricted")
    out = await _get(
        _items(("restricted", "docs/1.md"), "docs/404.md", "docs/2.md", UPLOAD, fresh=True)
    )
    found = [item.found for item in out.items or []]
    assert found == [False, False, True, True]
    assert [(item.fresh_unavailable, item.fresh is None) for item in out.items or []] == [
        (None, True),
        (None, True),
        (None, False),
        ("no_binding", True),
    ]
    assert world["verified"] == ["docs/2.md"]


async def test_deferred_items_are_not_read_from_their_sources(world: dict[str, Any]) -> None:
    """Fails when an item past the budget is read from its source, a served item is cut
    to make room for its fresh answer, the answer outgrows its budget or `cut.next` drops
    `fresh`."""
    budget = 9_000
    names = [f"docs/{n}.md" for n in range(10)]
    out = await _get(_items(*names, fresh=True, reply_chars=budget), budget)
    assert units.reply_chars(out.model_dump(mode="json")) <= budget
    items = out.items or []
    served = [item for item in items if not item.deferred]
    assert 1 < len(served) < len(names)
    assert [(item.content, item.truncated, item.fresh is not None) for item in served] == [
        (TEXTS[uri], False, True) for uri in names[: len(served)]
    ]
    assert world["verified"] == names[: len(served)]
    assert out.cut is not None and out.cut.next is not None
    assert out.cut.next.arguments["fresh"] is True
    assert out.cut.next.arguments["items"] == [{"source_uri": uri} for uri in names[len(served) :]]


async def test_items_whose_sources_answer_long_titles_each_fit_the_room_they_held(
    world: dict[str, Any],
) -> None:
    """Fails when an item's fresh answer outgrows the room it held, so that a served item
    is cut or deferred after its source was read."""
    budget = 9_000
    names = [f"docs/{n}.md" for n in range(10)]
    for uri in names:
        world["answers"][uri] = _changed(title="計画の改訂" * 200)
    out = await _get(_items(*names, fresh=True, reply_chars=budget), budget)
    assert units.reply_chars(out.model_dump(mode="json")) <= budget
    served = [item for item in out.items or [] if not item.deferred]
    assert 1 < len(served) < len(names)
    assert all(item.fresh is not None and not item.truncated for item in served)
    assert world["verified"] == names[: len(served)]


async def test_copied_items_over_mcp_each_fit_the_room_they_held_with_their_fences(
    world: dict[str, Any],
) -> None:
    """Fails when a copied item's fresh answer, fenced as MCP sends it, outgrows the room
    it held, so that a served item is cut or deferred after its source was read."""
    budget = 9_000
    world["source_class"] = "imported"
    names = [f"docs/{n}.md" for n in range(10)]
    link = "https://wiki.example.com/" + "p" * 200
    for uri in names:
        world["answers"][uri] = _changed(title="計画の改訂" * 200, permalink=link)
    out = await _get(_items(*names, fresh=True, reply_chars=budget), budget, fenced=True)
    served = [item for item in out.items or [] if not item.deferred]
    assert 1 < len(served) < len(names)
    assert all(item.fresh is not None and not item.truncated for item in served)
    assert world["verified"] == names[: len(served)]
    for item in served:
        assert item.fresh is not None
        sent, _ = fence_untrusted(
            {"source_class": "imported", "fresh": item.fresh.model_dump(mode="json")}, "0" * 8
        )
        assert units.reply_chars({"fresh": sent["fresh"]}) <= fresh_reads.FRESH_CHARS


async def test_a_copied_document_s_fenced_fresh_answer_fills_its_room(
    world: dict[str, Any],
) -> None:
    """Fails when the title of a copied document's fresh answer, fenced as MCP sends it, is
    cut past `FRESH_CHARS` or short of the room it was given: a CJK character takes 6."""
    world["source_class"] = "imported"
    world["answers"][LONG] = _changed(title="計画の改訂" * 200)
    out = await _get(_one(LONG, fresh=True, reply_chars=50_000), 50_000, fenced=True)
    assert out.fresh is not None and out.fresh.title
    sent, _ = fence_untrusted(
        {"source_class": "imported", "fresh": out.fresh.model_dump(mode="json")}, "0" * 8
    )
    taken = units.reply_chars({"fresh": sent["fresh"]})
    assert fresh_reads.FRESH_CHARS - 6 < taken <= fresh_reads.FRESH_CHARS


@pytest.mark.parametrize("stored", ["", "mirrored"])
async def test_a_fenced_fresh_answer_of_a_document_that_names_no_class_fills_its_room(
    world: dict[str, Any], stored: str
) -> None:
    """Fails when the fresh answer of a document that stores no class, or one Loom does not
    know, is given the room of an unfenced one: MCP fences it as copied text, and the fences
    would take it past `FRESH_CHARS`."""
    world["source_class"] = stored
    world["answers"][LONG] = _changed(title="計画の改訂" * 200)
    out = await _get(_one(LONG, fresh=True, reply_chars=50_000), 50_000, fenced=True)
    assert out.source_class == "imported"
    assert out.fresh is not None and out.fresh.title
    sent, _ = fence_untrusted(
        {"source_class": out.source_class, "fresh": out.fresh.model_dump(mode="json")}, "0" * 8
    )
    taken = units.reply_chars({"fresh": sent["fresh"]})
    assert fresh_reads.FRESH_CHARS - 6 < taken <= fresh_reads.FRESH_CHARS


@pytest.mark.parametrize("budget", [None, 50_000])
async def test_the_source_reads_of_several_documents_start_at_once(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch, budget: int | None
) -> None:
    """Fails when a source read waits for the reads of other documents, which would leave
    it less of its time, or, with no budget, when a document is read twice."""
    monkeypatch.setattr(fetch_items, "_ITEM_READS_AT_ONCE", 3)
    names = [f"docs/{n}.md" for n in range(10)]
    started: list[str] = []
    every = asyncio.Event()

    async def verify(item: Any, reach: Any, *, deadline: float | None = None) -> Any:
        started.append(item.source_uri)
        if len(started) == len(names):
            every.set()
        await asyncio.wait_for(every.wait(), 5)
        return _changed()

    monkeypatch.setattr(fresh, "verify", verify)
    out = await _get(_items(*names, fresh=True, reply_chars=budget), budget)
    assert all(item.fresh is not None for item in out.items or [])
    assert sorted(started) == sorted(names)
    reads = 1 if budget is None else 2  # under a budget, a read without `fresh` chose each
    assert world["reads"] == Counter({(NS, uri): reads for uri in names})


async def test_a_long_documents_first_page_reads_its_source_and_the_next_does_not(
    world: dict[str, Any],
) -> None:
    """The page leaves room for the fresh answer alone, and its `cut.next` reads the rest
    of the stored copy without reading the source again."""
    budget = 6_000
    plain = (await _get(_one(LONG, reply_chars=budget), budget)).content or ""
    out = await _get(_one(LONG, fresh=True, reply_chars=budget), budget)
    assert units.reply_chars(out.model_dump(mode="json")) <= budget
    assert out.fresh is not None and out.content and plain.startswith(out.content)
    assert len(out.content) > len(plain) - fresh_reads.FRESH_CHARS
    assert out.cut is not None and out.cut.next is not None
    arguments = out.cut.next.arguments
    assert "fresh" not in arguments
    following = await _get(KnowledgeGetInput(org=ORG, **arguments), budget)
    assert following.range is not None and out.range is not None
    assert following.range.char_start == out.range.char_end and following.fresh is None
    assert world["verified"] == [LONG]


async def test_an_answer_with_no_text_keeps_its_fresh_answer(world: dict[str, Any]) -> None:
    out = _dumped(await _get(_one("docs/1.md", fresh=True, fields=["title"])))
    assert {"fresh", "title"} <= set(out) and "content" not in out
    assert world["verified"] == ["docs/1.md"]


async def test_a_fresh_read_stops_within_what_is_left_of_the_requests_budget(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    await _get(_one("docs/1.md", fresh=True))
    timeout = settings.knowledge_live_search_timeout_s
    assert 0 < world["deadlines"][-1] - time.monotonic() <= timeout
    asked: list[str] = []

    def time_left_s(op: str) -> float:
        asked.append(op)
        return 0.5

    monkeypatch.setattr(fresh_reads, "request_time_left_s", time_left_s)
    await _get(_one("docs/2.md", fresh=True))
    assert asked == ["knowledge.get"]
    assert world["deadlines"][-1] - time.monotonic() <= 0.5


async def test_a_call_of_several_documents_with_fresh_is_priced_as_a_read_with_fresh(
    world: dict[str, Any],
) -> None:
    """Fails when the shape of a call of several documents, noted in the request's own
    context, prices a call that waits on its sources as one that does not."""
    note_budget_shape("")
    await _get(_items("docs/1.md", "docs/2.md", fresh=True))
    assert current_budget_shape() == fresh_reads.FRESH_SHAPE
    await _get(_items("docs/1.md", "docs/2.md"))
    assert current_budget_shape() == fetch_items.ITEMS_SHAPE


async def test_a_catalogue_card_answers_no_binding_and_is_counted(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.knowledge.app import catalog_fetch

    card = KnowledgeGetOutput(found=True, source_uri="catalog://plan", content="A card.")
    monkeypatch.setattr(catalog_fetch, "card_of", lambda input: "plan")
    monkeypatch.setattr(catalog_fetch, "get", AsyncMock(return_value=card))
    out = await _get(_one("catalog://plan", fresh=True))
    assert (out.found, out.fresh, out.fresh_unavailable) == (True, None, "no_binding")
    assert world["outcomes"] == ["no_binding"] and not world["verified"]


def test_an_older_server_names_fresh_in_ignored_args() -> None:
    assert "fresh" in APPLIED_FIELDS["knowledge.get"]


def test_the_ledger_counts_each_outcome() -> None:
    answer = {
        "items": [
            {"found": True, "fresh": {"state": "present", "changed": True}},
            {"found": True, "fresh": {"state": "present", "changed": False}},
            {"found": True, "fresh": {"state": "present", "changed": True}},
            {"found": True, "fresh_unavailable": "no_binding"},
            {"found": True, "fresh": {"state": "gone", "changed": True}},
            {"source_uri": "docs/9.md", "deferred": True},
        ]
    }
    out = event_args.project_result(answer, op_name="knowledge.get")
    assert out["out_fresh"] == "changed=2,gone=1,no_binding=1,unchanged=1"
    one = event_args.project_result(
        {"found": True, "fresh_unavailable": "rate_limited"}, op_name="knowledge.get"
    )
    assert one["out_fresh"] == "rate_limited=1"
    assert "out_fresh" not in event_args.project_result({"found": True}, op_name="knowledge.get")
    assert event_args.project_args({"fresh": True}, KnowledgeGetInput)["fresh"] == "true"


def test_the_ledger_counts_an_entitys_outcome_apart() -> None:
    rows = {"state": "present", "changed": False, "rows": [{"id": "abc"}], "rows_cut": False}
    answer = {
        "items": [
            {"found": True, "source_uri": "entity:instance/abc", "fresh": rows},
            {"found": True, "source_uri": "Entity:instance/def", "fresh_unavailable": "no_binding"},
            {"found": True, "source_uri": "docs/1.md", "fresh_unavailable": "no_binding"},
        ]
    }
    out = event_args.project_result(answer, op_name="knowledge.get")
    assert out["out_fresh"] == "entity:no_binding=1,entity:ok=1,no_binding=1"
    # Counts and outcome words only: no value a row holds.
    assert "abc" not in out["out_fresh"]
