"""The `lead` block of code.symbol and code.grep (`server.code.app.lead`): per definition,
callers through overrides, test coverage and the PRs that changed it, compacted from
code.callers, code.coverage_claim and code.symbol_history. Every leg runs at once under
the op's `lead` budget; a leg that did not answer says why and notes a degradation."""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import patch

import pytest

from server.code.api.models_grep import CodeGrepInput, CodeGrepOutput
from server.code.api.models_history import CodeSymbolHistoryOutput
from server.code.api.models_symbol import (
    CodeCallersOutput,
    CodeEdgeWire,
    CodeSymbolOutput,
)
from server.code.api.models_testing import CodeCoverageClaimOutput
from server.code.app import lead
from server.observability import degradations
from server.settings import settings

pytestmark = pytest.mark.code_lead


def _edge(caller: str, path: str, line: int, **kw: Any) -> CodeEdgeWire:
    return CodeEdgeWire(
        edge_kind="calls",
        from_symbol=caller,
        to_symbol="DB::IStorage::read",
        from_symbol_id=caller,
        to_symbol_id="t",
        path=path,
        line=line,
        tier="scip",
        confidence=1.0,
        **kw,
    )


# ------------------------------------------------------------------ definitions


def test_the_block_covers_the_first_three_distinct_reachable_definitions():
    rows = [
        {"qualified_name": "A::f", "path": "src/a.cpp", "start_line": 3, "kind": "function"},
        {"qualified_name": "A::f", "path": "src/a.h", "start_line": 1, "kind": "function"},
        {"qualified_name": "A::k", "path": "src/a.h", "start_line": 9, "kind": "variable"},
        {"qualified_name": "test_f", "path": "tests/test_a.py", "start_line": 1},
        {"qualified_name": "Intro", "path": "docs/a.md", "start_line": 1, "kind": "class"},
        {"qualified_name": "A::B", "path": "src/b.cpp", "start_line": 5, "kind": "class"},
        {"qualified_name": "g", "path": "src/g.py", "start_line": 7},
        {"qualified_name": "h", "path": "src/h.py", "start_line": 2, "kind": "method"},
    ]
    assert lead.lead_definitions(rows) == [
        {"symbol": "A::f", "path": "src/a.cpp", "line": 3},
        {"symbol": "A::B", "path": "src/b.cpp", "line": 5},
        {"symbol": "g", "path": "src/g.py", "line": 7},
    ]


# ------------------------------------------------------------------ compaction


def test_callers_lead_with_dispatch_and_put_registrations_last():
    out = CodeCallersOutput(
        edges=[
            _edge("DB::registerStorages", "src/register.cpp", 4, via="registration"),
            _edge("DB::select", "src/select.cpp", 10),
            _edge("DB::merge", "src/merge.cpp", 20, via_override="DB::MergeTree::read"),
            _edge("DB::select2", "src/select.cpp", 30),
        ],
        seed_symbols=["DB::IStorage::read"],
        dispatch_seeds=[{"symbol": "DB::MergeTree::read", "relation": "override"}],
        truncated=True,
    )
    entry = lead.callers_entry(out)
    assert entry["count"] == 4 and entry["files"] == 3
    assert entry["through_overrides"] == 1
    assert entry["dispatch"] == ["DB::MergeTree::read"]
    assert entry["top"] == [
        {
            "path": "src/merge.cpp",
            "line": 20,
            "caller": "DB::merge",
            "via_override": "DB::MergeTree::read",
        },
        {"path": "src/select.cpp", "line": 10, "caller": "DB::select"},
        {"path": "src/select.cpp", "line": 30, "caller": "DB::select2"},
    ]
    assert entry["truncated"] is True
    assert entry["epistemic"] == out.epistemic
    refused = CodeCallersOutput(edges=[], seed_symbols=[], ambiguous=True)
    assert lead.callers_entry(refused) == {"unread": "ambiguous"}


@pytest.mark.parametrize(
    ("measured", "state"),
    [
        ({"measured": True, "executed": True, "freshness": "verified"}, "executed"),
        (
            {"measured": True, "executed": False, "run_current": True, "freshness": "verified"},
            "unexecuted",
        ),
        # a run behind the index head, or one whose file changed, proves nothing unexecuted
        ({"measured": True, "executed": False, "run_current": False, "freshness": "verified"}, ""),
        ({"measured": True, "executed": False, "run_current": True, "freshness": "stale"}, ""),
        ({}, ""),
    ],
)
def test_coverage_says_what_a_verified_run_measured(measured, state):
    out = CodeCoverageClaimOutput(
        verdict="covered_by",
        strongest_tier="names_symbol",
        tests_total=5,
        tests=[
            {"test_path": "tests/a.py", "tier": "names_symbol", "evidence": "x"},
            {"test_path": "tests/b.py", "tier": "imports_file"},
        ],
        measured=measured,
    )
    entry = lead.tested_entry(out)
    assert entry["verdict"] == "covered_by" and entry["tests"] == 5
    assert entry["strongest_tier"] == "names_symbol"
    assert entry.get("measured", "") == state
    assert entry["top"] == [
        {"test_path": "tests/a.py", "tier": "names_symbol"},
        {"test_path": "tests/b.py", "tier": "imports_file"},
    ]


def test_history_drops_prs_whose_diff_does_not_name_the_definition():
    prs = [
        {
            "pr_number": 9,
            "title": "Refactor",
            "merged_at": "2026-11-02T10:00:00",
            "touches_symbol": "unknown",
        },
        {
            "pr_number": 8,
            "title": "Unrelated",
            "merged_at": "2026-11-01",
            "touches_symbol": "false",
        },
        {
            "pr_number": 7,
            "title": "Fix read " + "x" * 100,
            "merged_at": "2026-10-01",
            "touches_symbol": "true",
            "is_fix": True,
        },
    ]
    out = CodeSymbolHistoryOutput(
        prs=prs,
        summary={"prs_total": 3, "fix_prs": 1, "reverts": 0},
        tracker_namespace="tracker",
    )
    entry = lead.changed_entry(out)
    assert entry["prs"] == 3 and entry["level"] == "function" and entry["fixes"] == 1
    assert "reverts" not in entry
    assert [p["pr_number"] for p in entry["top"]] == [7, 9]
    assert entry["top"][0]["touches_symbol"] == "true" and entry["top"][0]["is_fix"] is True
    assert len(entry["top"][0]["title"]) == 80
    assert entry["top"][1] == {"pr_number": 9, "title": "Refactor", "merged_at": "2026-11-02"}
    # without a readable tracker the PRs are the file's
    file_level = CodeSymbolHistoryOutput(prs=prs, tracker_namespace="t", tracker_unavailable=True)
    assert lead.changed_entry(file_level)["level"] == "file"
    assert lead.changed_entry(CodeSymbolHistoryOutput(ambiguous=True)) == {"unread": "ambiguous"}
    unresolved = CodeSymbolHistoryOutput(causes=["symbol_unresolved"])
    assert lead.changed_entry(unresolved) == {"unread": "unresolved"}


# ------------------------------------------------------------------ the wall


class _Identity:
    agent = "a"
    user_id = "-"


_ROWS = [
    {"qualified_name": "A::f", "path": "src/a.cpp", "start_line": 3, "kind": "function"},
    {"qualified_name": "A::g", "path": "src/a.cpp", "start_line": 9, "kind": "function"},
]


def _legs(calls: list[tuple[str, str, str]]) -> dict[str, lead.Leg]:
    async def callers(base, d):
        calls.append(("callers", d["symbol"], base["consumer"]))
        return {"count": 1}

    async def tested(base, d):
        calls.append(("tested", d["symbol"], base["consumer"]))
        raise RuntimeError("coverage table unavailable")

    async def changed_by(base, d):
        calls.append(("changed_by", d["symbol"], base["consumer"]))
        await asyncio.sleep(30)
        return {"prs": 1}

    return {"callers": callers, "tested": tested, "changed_by": changed_by}


def test_a_leg_past_the_wall_or_failed_says_so_and_notes_a_degradation(monkeypatch):
    calls: list[tuple[str, str, str]] = []
    monkeypatch.setattr(lead, "LEGS", _legs(calls))
    monkeypatch.setattr(lead, "wall_s", lambda op, started: 0.2)

    async def go() -> tuple[list[dict[str, Any]], list[str]]:
        degradations.begin()
        out = await lead.definition_leads("code.symbol", "o", "n", _Identity(), _ROWS, started=0)
        return out, degradations.current()

    out, notes = asyncio.run(go())
    assert len(calls) == 6, "every leg of every definition starts at once"
    assert {c[2] for c in calls} == {"symbol_lead"}
    assert [e["symbol"] for e in out] == ["A::f", "A::g"]
    for entry in out:
        assert list(entry) == ["symbol", "path", "line", "callers", "tested", "changed_by"]
        assert entry["callers"] == {"count": 1}
        assert entry["tested"] == {"unread": "failed"}
        assert entry["changed_by"] == {"unread": "deadline"}
    assert notes == [
        "code.symbol: lead_tested_unread (RuntimeError)",
        "code.symbol: lead_changed_by_unread (deadline)",
    ]


def test_no_time_left_starts_no_leg(monkeypatch):
    calls: list[tuple[str, str, str]] = []
    monkeypatch.setattr(lead, "LEGS", _legs(calls))
    monkeypatch.setattr(lead, "wall_s", lambda op, started: 0.0)

    out = asyncio.run(
        lead.definition_leads("code.grep", "o", "n", _Identity(), _ROWS[:1], started=0)
    )
    assert calls == []
    assert out[0]["callers"] == out[0]["tested"] == out[0]["changed_by"] == {"unread": "deadline"}


def test_a_caller_deadline_caps_the_wall(monkeypatch):
    calls: list[tuple[str, str, str]] = []
    monkeypatch.setattr(lead, "LEGS", _legs(calls))
    monkeypatch.setattr(lead, "wall_s", lambda op, started: 60.0)

    out = asyncio.run(
        lead.definition_leads("code.grep", "o", "n", _Identity(), _ROWS[:1], started=0, cap_s=0.1)
    )
    assert {c[2] for c in calls} == {"grep_lead"}
    assert out[0]["changed_by"] == {"unread": "deadline"}


def test_the_wall_is_the_lead_budget_less_the_time_spent(monkeypatch):
    monkeypatch.setattr(lead.time, "monotonic", lambda: 100.5)
    monkeypatch.setattr(lead.request_work, "age_s", lambda: 0.0)
    monkeypatch.setattr(lead, "effective_budget_ms", lambda op, declared: declared)
    assert lead.wall_s("code.symbol", 100.0) == pytest.approx(1.5 - 0.5 - 0.1)
    assert lead.wall_s("code.grep", 100.0) == pytest.approx(1.8 - 0.5 - 0.1)
    assert lead.wall_s("code.symbol", 98.0) == 0.0


# ------------------------------------------------------------------ the wire


def test_the_block_is_first_on_the_wire_and_off_it_when_empty():
    block = [{"symbol": "A::f", "path": "src/a.cpp", "line": 3}]
    assert list(CodeSymbolOutput(definitions=[], lead=block).model_dump())[0] == "lead"
    assert "lead" not in CodeSymbolOutput(definitions=[]).model_dump()
    grep = CodeGrepOutput(matches=[], chunks_matched=0, lead=block)
    assert list(grep.model_dump())[0] == "lead"
    assert "lead" not in CodeGrepOutput(matches=[], chunks_matched=0).model_dump()


# ------------------------------------------------------------------ the handlers


_DEF = {
    "symbol_id": "f1",
    "qualified_name": "DB::Foo::bar",
    "name": "bar",
    "signature": "void bar(int)",
    "path": "src/Foo.cpp",
    "start_line": 10,
    "end_line": 20,
    "tier": "treesitter",
    "kind": "method",
}


class _Repo:
    async def symbols_by_name(self, org, ns, name, limit=10):
        return [dict(_DEF)]

    async def symbols_by_ids(self, org, ns, ids):
        return [dict(_DEF)] if "f1" in ids else []

    async def symbols_fuzzy(self, org, ns, needle, *, limit=25):
        return []

    async def functions_for_paths(self, org, ns, paths, *, limit=400, **_kw):
        return [dict(_DEF)] if "src/Foo.cpp" in paths else []

    async def grep_chunks(self, org, ns, pattern, **kw):
        return []

    async def all_state(self, org, ns):
        return {}

    async def chunk_hashes_for_symbols(self, org, ns, ids, **_kw):
        return {}

    async def symbol_stats(self, org, ns, ids, **_kw):
        return {}

    async def edges_for_symbols(self, org, ns, ids, **_kw):
        return []

    async def test_map_for(self, org, ns, paths, **_kw):
        return []


@pytest.fixture
def _intel_on(monkeypatch):
    monkeypatch.setattr(settings, "code_intel_enabled", True)
    monkeypatch.setattr(settings, "code_org", "o")
    monkeypatch.setattr(settings, "code_namespace", "n")


def _symbol(monkeypatch, *, edit: bool = False, **fields: Any) -> tuple[Any, list[Any], str]:
    from server.code.api.models_symbol import CodeEditContextInput, CodeSymbolInput
    from server.code.app.symbol import outline
    from server.code.app.symbol import symbol as h
    from server.observability.budget_shape import current_budget_shape

    seen: list[Any] = []

    async def leads(op_name, org, ns, identity, rows, *, started, cap_s=0):
        seen.append((op_name, [r["qualified_name"] for r in rows]))
        return [{"symbol": rows[0]["qualified_name"], "callers": {"count": 2}}]

    async def body(r, org, ns, sym):
        return f"<body {sym['symbol_id']}>"

    monkeypatch.setattr(lead, "definition_leads", leads)

    async def go() -> tuple[Any, str]:
        with (
            patch.object(h, "CodeRepo", return_value=_Repo()),
            patch.object(h, "symbol_body", new=body),
            patch.object(outline, "symbol_body", new=body),
            patch.object(h, "schedule_code_trace", new=lambda **k: None),
        ):
            if edit:
                out = await h.handle_code_edit_context(
                    CodeEditContextInput(include_lessons=False, **fields)
                )
            else:
                out = await h.handle_code_symbol(
                    CodeSymbolInput(
                        include_history=False,
                        include_examples=False,
                        include_lessons=False,
                        **fields,
                    )
                )
            return out, current_budget_shape()

    out, shape = asyncio.run(go())
    return out, seen, shape


@pytest.mark.usefixtures("_intel_on")
def test_code_symbol_leads_by_default_and_prices_the_lead_shape(monkeypatch):
    out, seen, shape = _symbol(monkeypatch, name="DB::Foo::bar")
    assert seen == [("code.symbol", ["DB::Foo::bar"])]
    dump = out.model_dump()
    assert list(dump)[0] == "lead"
    assert dump["lead"] == [{"symbol": "DB::Foo::bar", "callers": {"count": 2}}]
    assert shape == lead.LEAD_SHAPE


@pytest.mark.usefixtures("_intel_on")
def test_lead_false_and_the_edit_read_run_no_leg(monkeypatch):
    out, seen, shape = _symbol(monkeypatch, name="DB::Foo::bar", lead=False)
    assert seen == [] and "lead" not in out.model_dump() and shape == ""
    out, seen, _ = _symbol(monkeypatch, edit=True, name="DB::Foo::bar")
    assert seen == [] and "lead" not in out.model_dump()


def _grep_lead(
    monkeypatch, *, offset: int = 0, related: str = "", **fields: Any
) -> tuple[Any, list[Any]]:
    from server.code.app import grep

    seen: list[Any] = []

    async def leads(op_name, org, ns, identity, rows, *, started, cap_s=0):
        seen.append((op_name, [r["qualified_name"] for r in rows], cap_s))
        return [{"symbol": rows[0]["qualified_name"]}]

    monkeypatch.setattr(lead, "definition_leads", leads)
    bodies = {"definitions": [dict(_DEF)]}
    if fields.pop("no_bodies", False):
        bodies = {}
    out = asyncio.run(
        grep._grep_lead(
            "o",
            "n",
            CodeGrepInput(org="o", namespace="n", pattern="bar", **fields),
            bodies,
            0.0,
            None,
            offset,
            related,
        )
    )
    return out, seen


def test_code_grep_leads_a_first_page_with_its_definitions(monkeypatch):
    out, seen = _grep_lead(monkeypatch)
    assert out == [{"symbol": "DB::Foo::bar"}]
    assert seen == [("code.grep", ["DB::Foo::bar"], float("inf"))]
    for kw in ({"offset": 10}, {"related": "bar"}, {"lead": False}, {"no_bodies": True}):
        out, seen = _grep_lead(monkeypatch, **kw)
        assert out == [] and seen == [], kw
