"""context.pack records as served only the stored rows its rendered answer still shows
(MCP and the plugins read `rendered` alone): a section cut to its budget, or the pack cut
to its own, drops the rows past the cut."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace as NS
from typing import Any

import pytest

from server.memory.api.models_context import ContextPackInput
from server.memory.app.context_pack import handle_context_pack
from server.memory.domain.context_layout import served_rows
from tests.unit.checked_pack_fakes import install_pack_stack, install_pack_target


def test_served_rows_keeps_the_rows_whose_lines_survive_each_cut() -> None:
    rendered = (
        "note\n\n<memory_stack>\n- [pinned/a] one\n  continued\n- [profile/x] two\n"
        "- [pinned/b] thr...[truncated]\n</memory_stack>\n\n<memories>\n- [memory:n/c] four"
    )
    rows = {
        "memory_stack": [("n", "a"), None, ("n", "b"), ("n", "cut")],
        "memories": [("n", "c"), ("n", "d")],
        "procedures": [("n", "p")],
    }
    # the stack's fourth line was trimmed with its section; memories' second, and all of
    # procedures, by the pack's own budget; a continuation line is no item
    shown = served_rows(rendered, ["memory_stack", "memories", "procedures"], rows)
    assert shown == [("n", "a"), ("n", "b"), ("n", "c")]


def _stub_all_but_the_stack(monkeypatch: pytest.MonkeyPatch, entries: list[Any]) -> None:
    async def _dead(*a: Any, **k: Any) -> Any:
        raise RuntimeError("not in this test")

    for target in (
        "server.memory.app.working_memory.handle_working_memory_render",
        "server.memory.app.profile.handle_profile_render",
        "server.memory.app.procedure.handle_procedure_match",
        "server.memory.app.search.handle_memory_search",
        "server.knowledge.app.knowledge_search.handle_knowledge_search",
        "server.knowledge.app.conversations.handle_conversation_search",
    ):
        install_pack_target(monkeypatch, target, _dead)

    async def _stack(*a: Any, **k: Any) -> Any:
        return NS(entries=entries, tokens_used=0, tokens_budget=0, truncated=False)

    install_pack_stack(monkeypatch, _stack)


def _entry(section: str, key: str, width: int, namespace: str = "") -> NS:
    return NS(
        section=section,
        memory_key=key,
        memory_type="fact",
        value="v" * width,
        actor="",
        namespace=namespace,
    )


def test_a_stack_section_cut_to_its_budget_records_the_rows_it_kept(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entries = [_entry("profile", "role", 20)] + [_entry("pinned", f"p{i}", 150) for i in range(6)]
    _stub_all_but_the_stack(monkeypatch, entries)
    out = asyncio.run(
        handle_context_pack(
            ContextPackInput(
                org="o",
                namespace="ns",
                agent="a",
                query="q",
                token_budget=4000,
                section_token_budgets={"memory_stack": 100},  # 400 chars
            )
        )
    )
    shown = out.sections["memory_stack"]
    assert out.section_meta["memory_stack"]["truncated"] is True
    kept = [k for _ns, k in out._served_rows]
    assert kept and kept == [f"p{i}" for i in range(len(kept))]
    assert len(kept) < 6
    # every recorded row's line is in what the agent got; the profile line is no row
    assert all(f"[pinned/{k} by=" in shown for k in kept)
    assert f"[pinned/p{len(kept)} by=" not in shown


def test_a_chunk_the_pack_serves_records_its_parent_fact(monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_all_but_the_stack(monkeypatch, [])

    async def _search(*a: Any, **k: Any) -> Any:
        hit = NS(
            namespace="ns",
            memory_key="chunk:s1:3",
            parent_memory_key="long_fact",
            content_excerpt="a part of a long value",
            source="chunk",
            source_resource_id="",
            rank_score=0.9,
            temporal_anchor="",
            valid_at="",
            memory_type="semantic",
        )
        return NS(
            results=[hit],
            abstain=False,
            abstain_reason="",
            retrieval_confidence=0.9,
            retrieval_risk="low",
            route_agreement=1.0,
        )

    monkeypatch.setattr("server.memory.app.search.handle_memory_search", _search)
    out = asyncio.run(
        handle_context_pack(
            ContextPackInput(org="o", namespace="ns", agent="a", query="q", token_budget=2000)
        )
    )
    assert "a part of a long value" in out.sections["memories"]
    assert out._served_rows == [("ns", "long_fact")]


def test_a_key_holding_a_hash_is_recorded_whole(monkeypatch: pytest.MonkeyPatch) -> None:
    """A memories citation carries `#<resource>`; the row is recorded by its key, never by
    the citation cut at a `#`."""
    _stub_all_but_the_stack(monkeypatch, [])

    async def _search(*a: Any, **k: Any) -> Any:
        hit = NS(
            namespace="ns",
            memory_key="code/app.py#main",
            parent_memory_key="",
            content_excerpt="the entry point",
            source="fact",
            source_resource_id="res-1",
            rank_score=0.9,
            temporal_anchor="",
            valid_at="",
            memory_type="semantic",
        )
        return NS(
            results=[hit],
            abstain=False,
            abstain_reason="",
            retrieval_confidence=0.9,
            retrieval_risk="low",
            route_agreement=1.0,
        )

    monkeypatch.setattr("server.memory.app.search.handle_memory_search", _search)
    out = asyncio.run(
        handle_context_pack(
            ContextPackInput(org="o", namespace="ns", agent="a", query="q", token_budget=2000)
        )
    )
    assert out._served_rows == [("ns", "code/app.py#main")]


def test_a_pack_cut_to_its_budget_records_nothing_past_the_cut(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The stack fills the pack's budget, so `rendered` ends inside it: the memories
    section the answer still carries in `sections` was never shown, and is not recorded."""
    entries = [_entry("pinned", f"p{i}", 150) for i in range(8)]
    _stub_all_but_the_stack(monkeypatch, entries)

    async def _search(*a: Any, **k: Any) -> Any:
        hit = NS(
            namespace="ns",
            memory_key="cut_off",
            parent_memory_key="",
            content_excerpt="never shown",
            source="fact",
            source_resource_id="",
            rank_score=0.9,
            temporal_anchor="",
            valid_at="",
            memory_type="semantic",
        )
        return NS(
            results=[hit],
            abstain=False,
            abstain_reason="",
            retrieval_confidence=0.9,
            retrieval_risk="low",
            route_agreement=1.0,
        )

    monkeypatch.setattr("server.memory.app.search.handle_memory_search", _search)
    out = asyncio.run(
        handle_context_pack(
            ContextPackInput(org="o", namespace="ns", agent="a", query="q", token_budget=300)
        )
    )
    assert "memories" in out.sections and "never shown" not in out.rendered
    kept = [k for _ns, k in out._served_rows]
    assert "cut_off" not in kept
    assert kept and all(f"[pinned/{k} by=" in out.rendered for k in kept)
    assert len(kept) < 8


def test_a_pack_whose_search_abstained_records_none_of_its_hits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The answer marks an abstaining memories section as no answer, and a client drops
    it (the prompt-recall hook does), so its rows, and the decisions among them, are not
    recorded; the stack beside it still is."""
    _stub_all_but_the_stack(monkeypatch, [_entry("pinned", "pin", 20)])

    async def _search(*a: Any, **k: Any) -> Any:
        def hit(key: str, kind: str) -> NS:
            return NS(
                namespace="ns",
                memory_key=key,
                parent_memory_key="",
                content_excerpt=f"weak match {key}",
                source="fact",
                source_resource_id="",
                rank_score=0.2,
                temporal_anchor="",
                valid_at="",
                memory_type=kind,
            )

        return NS(
            results=[hit("weak", "semantic"), hit("dec", "decision")],
            abstain=True,
            abstain_reason="low_confidence",
            retrieval_confidence=0.1,
            retrieval_risk="high",
            route_agreement=0.0,
        )

    monkeypatch.setattr("server.memory.app.search.handle_memory_search", _search)
    monkeypatch.setattr(
        "server.memory.app.context_pack._decision_records", _no_records, raising=False
    )
    out = asyncio.run(
        handle_context_pack(
            ContextPackInput(org="o", namespace="ns", agent="a", query="q", token_budget=4000)
        )
    )
    assert "weak match weak" in out.rendered
    assert out._served_rows == [("ns", "pin")]


async def _no_records(*a: Any, **k: Any) -> dict[str, Any]:
    return {}


def test_a_stack_procedure_from_another_namespace_records_there(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entries = [_entry("pinned", "pin", 20), _entry("procedure", "deploy", 20, namespace="proj-a")]
    _stub_all_but_the_stack(monkeypatch, entries)
    out = asyncio.run(
        handle_context_pack(
            ContextPackInput(org="o", namespace="ns", agent="a", query="q", token_budget=4000)
        )
    )
    assert out._served_rows == [("ns", "pin"), ("proj-a", "deploy")]


def _link(path: str, name: str, state: str) -> dict[str, Any]:
    return {"code_namespace": "code-a", "path": path, "qualified_name": name, "state": state}


def _pack_of_linked_hits(monkeypatch: pytest.MonkeyPatch, links: dict[str, Any]) -> Any:
    """The pack of a search whose hits are `links`' keys, each annotated with its links."""
    _stub_all_but_the_stack(monkeypatch, [])

    async def _search(*a: Any, **k: Any) -> Any:
        hits = [
            NS(
                namespace="ns",
                memory_key=key,
                parent_memory_key="",
                content_excerpt=f"about {key}",
                source="fact",
                source_resource_id="",
                rank_score=0.9,
                temporal_anchor="",
                valid_at="",
                memory_type="semantic",
                _code_links=of_key,
            )
            for key, of_key in links.items()
        ]
        return NS(
            results=hits,
            abstain=False,
            abstain_reason="",
            retrieval_confidence=0.9,
            retrieval_risk="low",
            route_agreement=1.0,
        )

    monkeypatch.setattr("server.memory.app.search.handle_memory_search", _search)
    return asyncio.run(
        handle_context_pack(
            ContextPackInput(org="o", namespace="ns", agent="a", query="q", token_budget=2000)
        )
    )


def test_code_places_lists_where_each_served_record_was_found_in_code(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """By citation, the path and name of each link whose code was found (fresh, moved or
    changed), once each: what a client that holds the checkout compares a prompt with. A
    link whose code was not found names no file a read could reach."""
    out = _pack_of_linked_hits(
        monkeypatch,
        {
            "fix": [
                _link("src/b.py", "pkg.b::save", "changed"),
                _link("src/a.py", "pkg.a::load", "fresh"),
                _link("src/a.py", "pkg.a::load", "fresh"),
                _link("src/moved.py", "pkg.moved::run", "moved"),
                _link("src/gone.py", "pkg.gone::old", "missing"),
                _link("src/guess.py", "pkg.guess::maybe", "unresolved"),
            ],
            "many": [_link(f"src/m{i}.py", "", "fresh") for i in range(8)],
            "gone": [_link("src/gone.py", "pkg.gone::old", "missing")],
            "plain": None,
        },
    )
    assert out.section_meta["memories"]["code_places"] == {
        "memory:ns/fix": [
            {"path": "src/a.py", "name": "pkg.a::load"},
            {"path": "src/b.py", "name": "pkg.b::save"},
            {"path": "src/moved.py", "name": "pkg.moved::run"},
        ],
        "memory:ns/many": [{"path": f"src/m{i}.py", "name": ""} for i in range(6)],
    }


def test_code_places_is_absent_when_no_served_record_was_found_in_code(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    out = _pack_of_linked_hits(
        monkeypatch,
        {"gone": [_link("src/gone.py", "pkg.gone::old", "missing")], "plain": None, "bare": []},
    )
    assert "about plain" in out.sections["memories"]
    assert "code_places" not in out.section_meta["memories"]
