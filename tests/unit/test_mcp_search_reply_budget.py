"""A `loom_search` reply fitted to its budget over MCP: both its text and its structured
block fit, the text names only the hits the reply carries (a cut drops the reader block,
which was rendered from every memory hit) and says what the cut left out, the reading rule
and a marked call's flag are counted in every measure, and the rule marks the session only
when the answer sent carries it."""

from __future__ import annotations

import copy
import json
import re
from collections.abc import Iterator
from typing import Any

import pytest

from server.code.domain.units import reply_chars
from server.core import request_work
from server.core.read_envelope import Coverage, LegCoverage, NextCall
from server.memory.app.ask.reader_render import reader_block
from server.memory.app.loom_search import handler as handler_mod
from server.transport import mcp_outcome, mcp_tools, reply_budget
from server.transport.mcp_runs import caller_session
from tests.unit.test_loom_search_mcp_render import _make_harness, _principal

_RULE = "Read each memory below and cite its key in brackets. " * 30
_HEAD = "How to read the memories below:"


def _answer(n: int, size: int) -> dict[str, Any]:
    """A search answer of `n` memory hits of about `size` characters each, read as a
    reader block with its rule."""
    hits = [
        {
            "memory_key": f"note-{i:02d}",
            "memory_type": "preference",
            "content_excerpt": f"entry {i}: " + "harbor lantern quartz " * (size // 22),
            "rank_score": round(0.9 - i / 100, 2),
            "source": "fact",
            "namespace": "alice",
            "valid_at": "2026-03-02T00:00:00",
        }
        for i in range(n)
    ]
    block = reader_block(copy.deepcopy(hits), "q")[0]
    return {
        "memory": {
            "results": hits,
            "abstain": False,
            "reader_block": block,
            "reader_instructions": _RULE,
        },
        "knowledge": {"results": []},
        "profile": {"results": []},
        "conversations": {"results": []},
    }


@pytest.fixture
def search(monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[Any, dict[str, Any], list[Any]]]:
    """`loom_search` over MCP answering `held["payload"]`, and the `instructions` flag of
    each render of its answer."""
    call, _ = _make_harness(monkeypatch)
    held: dict[str, Any] = {"payload": _answer(12, 900)}

    async def sections(plan: Any, deadline: Any) -> tuple[dict[str, Any], Coverage]:
        payload = copy.deepcopy(held["payload"])
        cov = Coverage(complete=True, summary="")
        for name in ("memory", "knowledge"):
            hits = len(payload[name]["results"])
            if name == "memory" or hits:
                cov.legs.append(LegCoverage(leg=name, state="searched", hits=hits))
        return payload, cov

    monkeypatch.setattr(handler_mod, "search_sections", sections)
    renders: list[Any] = []
    real = mcp_tools.search_answer

    def counted(*args: Any, **kwargs: Any) -> dict[str, Any]:
        renders.append(kwargs.get("instructions"))
        return real(*args, **kwargs)

    monkeypatch.setattr(mcp_tools, "search_answer", counted)
    yield call, held, renders
    mcp_tools._INSTRUCTED.clear()


def _due(session: str) -> bool:
    return mcp_tools.reading_rule_due(caller_session(_principal(), session))


def test_a_cut_serves_a_memory_hit_and_its_text_names_only_the_served_keys(
    search: tuple[Any, dict[str, Any], list[Any]],
) -> None:
    call, _, renders = search
    result = call("s1", {"query": "q", "top_k": 12, "reply_chars": 3_000}, "full")
    assert result["isError"] is False
    text, structured = result["content"][0]["text"], result["structuredContent"]
    assert len(text) <= 3_000 and reply_chars(structured) <= 3_000
    served = [hit["memory_key"] for hit in structured["memory"]["results"]]
    assert served == [f"note-{i:02d}" for i in range(len(served))] and served
    assert set(re.findall(r"note-\d\d", text)) == set(served)
    assert structured["cut"]["dropped"] == 12 - len(served)
    # The block and its rule left with the hits it was rendered from.
    assert _HEAD not in text and mcp_tools.READER_RULE_POINTER.strip() not in text
    assert _due("s1"), "a session marked as told a rule it was not sent"
    # The first render, the skeleton and the result, each with the rule decided once.
    assert len(renders) == 3 and set(renders) == {True}


def test_the_reading_rule_is_measured_and_marks_the_session_once_it_is_sent(
    search: tuple[Any, dict[str, Any], list[Any]],
) -> None:
    call, held, renders = search
    held["payload"] = _answer(3, 300)
    first = call("s2", {"query": "q"}, "full")["content"][0]["text"]
    assert _HEAD in first and not _due("s2")
    later = call("s2", {"query": "q"}, "full")["content"][0]["text"]
    assert _HEAD not in later and mcp_tools.READER_RULE_POINTER.strip() in later
    assert len(later) < len(first)

    # Within the budget with the pointer, past it with the rule: a session the rule is due
    # for is fitted with the rule counted, and is not marked by an answer without it.
    renders.clear()
    budget = len(first) - 10
    result = call("s3", {"query": "q", "reply_chars": budget}, "full")
    text = result["content"][0]["text"]
    assert len(text) <= budget and reply_chars(result["structuredContent"]) <= budget
    assert result["structuredContent"]["cut"]["dropped"] >= 1
    assert _HEAD not in text and _due("s3")
    assert set(renders) == {True}


def _documents(n: int, size: int) -> list[dict[str, Any]]:
    return [
        {
            "source_uri": f"doc://acme/guide-{i}",
            "chunk_idx": 0,
            "revision": 1,
            "namespace": "alice",
            "content": "harbor guide text " * (size // 18),
            "score": 0.5,
        }
        for i in range(n)
    ]


def test_a_cut_answers_text_names_the_cut_and_counts_what_it_left_out(
    search: tuple[Any, dict[str, Any], list[Any]],
) -> None:
    """A section the cut emptied or shortened is counted with the hits it lost, never as a
    true count, and a line names the cut and how to narrow the call."""
    call, held, _ = search
    held["payload"] = _answer(6, 900)
    held["payload"]["knowledge"] = {"results": _documents(4, 600)}
    result = call("s4", {"query": "q", "top_k": 6, "reply_chars": 4_000}, "full")
    text, structured = result["content"][0]["text"], result["structuredContent"]
    served = len(structured["memory"]["results"])
    assert 0 < served < 6 and not (structured.get("knowledge") or {}).get("results")
    assert f"{served} memory ({6 - served} more cut), 0 knowledge (4 more cut) hit" in text
    dropped = structured["cut"]["dropped"]
    assert dropped == 10 - served
    assert (
        f"Cut to fit its reply_chars: {dropped} hits left out. "
        "Narrow the call with top_k or sections or bodies or snippet_chars."
    ) in text
    assert "guide-" not in text, "a document hit the reply left out was named"


def test_a_refusal_offers_only_the_fields_that_fit_more_hits(
    search: tuple[Any, dict[str, Any], list[Any]],
) -> None:
    """Fails when a `loom_search` refusal offers `fields` to narrow by, which
    `search.query` offers over HTTP: the fit measures each hit whole, as the text summary
    prints it, so a projection fits no more hits, and a caller who follows the hint is
    refused again."""
    call, held, _ = search
    held["payload"]["knowledge"] = {"results": _documents(4, 600)}
    result = call("s5", {"query": "q", "reply_chars": 50, "fields": ["title"]}, "full")
    assert result["isError"] is True
    detail = result["structuredContent"]
    assert detail["reason"] == "reply_budget_too_small"
    assert detail["narrow"] == ["top_k", "sections", "bodies", "snippet_chars"]
    assert "fields" not in result["content"][0]["text"]


def test_snippet_chars_is_offered_only_beside_a_document_hit(
    search: tuple[Any, dict[str, Any], list[Any]],
) -> None:
    """Fails when the refusal or the cut line of an answer of memories alone offers
    `snippet_chars`, which cuts document hits only."""
    call, _, _ = search
    refused = call("s6", {"query": "q", "reply_chars": 50}, "full")
    assert refused["structuredContent"]["narrow"] == ["top_k", "sections", "bodies"]
    assert "snippet_chars" not in refused["content"][0]["text"]
    cut = call("s6", {"query": "q", "top_k": 12, "reply_chars": 3_000}, "full")
    assert "Narrow the call with top_k or sections or bodies." in cut["content"][0]["text"]


def test_a_cut_line_names_the_live_handle_read_beside_the_rest() -> None:
    """A cut that left out live hits names the call that pages their handle after the one
    that reads the rest, and either alone when the cut has only that one."""
    handle = {"handle": "lh_acme_" + "0" * 32, "offset": 0, "limit": 2}
    rest = {"tool": "loom_search", "arguments": {"page": "page/p@2"}}
    live = {"tool": "loom_query", "arguments": handle}
    both = {"reason": "reply_budget", "dropped": 3, "next": rest, "next_live": live}
    line = mcp_tools._cut_line(mcp_tools.SearchCut(both, {"knowledge": 1}, ("top_k",)))
    assert line == (
        "Cut to fit its reply_chars: 3 hits left out. Read the rest with loom_search "
        '{"page": "page/p@2"} and the live results left out with loom_query '
        f"{json.dumps(handle)}, or narrow the call with top_k."
    )
    alone = {"reason": "reply_budget", "dropped": 2, "next_live": live}
    line = mcp_tools._cut_line(mcp_tools.SearchCut(alone, {}, ()))
    assert line == (
        "Cut to fit its reply_chars: 2 hits left out. Read the live results left out with "
        f"loom_query {json.dumps(handle)}."
    )


def test_a_live_handle_left_unstored_is_named_in_both_blocks(
    search: tuple[Any, dict[str, Any], list[Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cut whose live handle is not stored names no `next_live`, and both blocks say so
    in their `degraded`, within the budget the placeholder was measured in."""
    call, held, _ = search
    held["payload"] = _answer(1, 200)
    held["payload"]["live"] = {
        "results": [
            {
                "id": f"doc-{i}",
                "title": f"Doc {i}",
                "url": f"https://docs.example.com/{i}",
                "provider": "notion",
                "content": "tide " * 39,
                "source": {"namespace": "alice", "name": "wiki"},
            }
            for i in range(4)
        ]
    }

    def unstored(result: Any, auth: Any, input: Any) -> Any:
        async def park(dropped: list[Any], kept: int) -> NextCall | None:
            return None

        return park

    monkeypatch.setitem(reply_budget.LIVE_PARKERS, "search.query", unstored)
    whole = call("l0", {"query": "q", "live": True}, "full")
    text = whole["content"][0]["text"]
    budget = len(text) - 400
    result = call("l1", {"query": "q", "live": True, "reply_chars": budget}, "full")
    text, structured = result["content"][0]["text"], result["structuredContent"]
    note = f"search.query: {reply_budget.LIVE_HANDLE_UNSTORED}"
    assert structured["cut"]["dropped"] > 0 and "next_live" not in structured["cut"]
    assert note in structured["degraded"] and f"Degraded: {note}." in text
    assert "the live results left out" not in text
    assert len(text) <= budget and reply_chars(structured) <= budget


def test_an_answer_that_is_not_cut_names_no_cut(
    search: tuple[Any, dict[str, Any], list[Any]],
) -> None:
    call, held, _ = search
    held["payload"] = _answer(2, 200)
    text = call("s5", {"query": "q"}, "full")["content"][0]["text"]
    assert "Cut to fit" not in text and "more cut" not in text


def test_a_marked_calls_flag_is_measured_with_its_answer(
    search: tuple[Any, dict[str, Any], list[Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A marked call's flag rides in the structured block and as a leading text block: an
    answer that lands exactly on the budget without it is cut to fit with it."""
    call, held, _ = search
    held["payload"] = _answer(4, 300)
    plain = call("m1", {"query": "q"}, "full")
    budget = max(len(plain["content"][0]["text"]), reply_chars(plain["structuredContent"]))
    assert "cut" not in plain["structuredContent"]
    monkeypatch.setattr(request_work, "mirror_marked", lambda: True)
    marked = call("m2", {"query": "q", "reply_chars": budget}, "full")
    flag, block = marked["content"]
    structured = marked["structuredContent"]
    assert flag["text"] == '{"mirrored": true}' and next(iter(structured)) == "mirrored"
    assert len(flag["text"]) + len(block["text"]) <= budget
    assert reply_chars(structured) <= budget
    assert structured["cut"]["dropped"] >= 1


def test_a_shaped_answer_is_parked_once_when_its_text_binds(
    search: tuple[Any, dict[str, Any], list[Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """`fields` and a table make the structured block smaller than the text summary, which
    prints each hit from the hit whole: fails when the fit counts each hit by its shaped
    form, so that, the text binding, it gives the hits back one at a time and parks the
    rest again for each."""
    call, held, _ = search
    held["payload"] = _answer(0, 0)
    held["payload"]["knowledge"] = {
        "results": [{**hit, "title": f"Guide {i}"} for i, hit in enumerate(_documents(12, 600))]
    }
    parks: list[int] = []

    def parker(result: Any, auth: Any, input: Any) -> Any:
        async def park(dropped: list[Any], kept: int) -> NextCall | None:
            parks.append(len(dropped))
            return NextCall(op="search.query", arguments={"page": "page/0"}) if dropped else None

        return park

    monkeypatch.setitem(reply_budget.PARKERS, "search.query", parker)
    asked = {"query": "q", "top_k": 12, "fields": ["title"], "format": "table"}
    whole = call("w0", asked, "full")
    text = whole["content"][0]["text"]
    assert reply_chars(whole["structuredContent"]) < len(text), "the text does not bind"
    for chars in range(len(text) // 2, len(text), 97):
        parks.clear()
        result = call("w1", {**asked, "reply_chars": chars}, "full")
        assert result["isError"] is False, chars
        structured = result["structuredContent"]
        assert len(result["content"][0]["text"]) <= chars and reply_chars(structured) <= chars
        assert parks == [structured["cut"]["dropped"]], (chars, parks)


def test_a_seeded_answer_is_shaped_only_when_it_is_measured_or_sent() -> None:
    """Fails when the answer the text was rendered from is shaped before the fit measures
    it: a fit that measures another payload, one a clamped budget named, leaves the seed's
    shaping unused. The seed is shaped once, and its text is not rendered again."""
    shaped: list[Any] = []

    def shape(payload: Any) -> Any:
        shaped.append(payload)
        return payload

    seed: dict[str, Any] = {"results": []}
    clamped: dict[str, Any] = {"results": [], "applied": []}
    sent = mcp_outcome._SentText(lambda p, _: f"text of {sorted(p)}", shape, seed=(seed, "seed"))
    assert shaped == []
    sent.measure(clamped)
    assert shaped == [clamped]
    sent = mcp_outcome._SentText(lambda p, _: f"text of {sorted(p)}", shape, seed=(seed, "seed"))
    sent.measure(seed)
    assert sent.blocks(seed) == ("seed", seed)
    assert shaped == [clamped, seed]


@pytest.mark.parametrize("fenced", [True, False], ids=["read by the model", "parsed"])
def test_a_floor_and_the_measure_after_it_shape_a_payload_once(fenced: bool) -> None:
    """A fit reads a reply's floor and then measures the reply. Fails when the payload is
    shaped or its text rendered more than once for the two and the blocks the reply
    sends, or when a payload measured after it is given the first one's floor."""
    shaped: list[Any] = []
    rendered: list[Any] = []

    def shape(payload: Any) -> Any:
        shaped.append(payload)
        return payload

    def render(payload: Any, _: Any) -> str:
        rendered.append(payload)
        return "text"

    first: dict[str, Any] = {"results": ["a"]}
    sent = mcp_outcome._SentText(render, shape, fenced=fenced)
    floor = sent.floor(first)
    assert floor == (reply_chars(first), True) and rendered == []
    assert sent.measure(first) >= floor.chars
    assert sent.floor(first) == floor and sent.blocks(first) == ("text", first)
    assert shaped == [first] and rendered == [first]
    longer: dict[str, Any] = {"results": ["a", "b"]}
    assert sent.floor(longer).chars == reply_chars(longer)
    assert shaped == [first, longer] and rendered == [first]
