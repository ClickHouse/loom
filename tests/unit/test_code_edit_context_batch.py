"""code.edit_context(names=[...]): a bare name several files define returns the one
definition the batch's other names place, and lists the rest as candidates. A batch that
places nothing, and a single name, return every definition."""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import patch

import pytest

from server.settings import settings


def _row(symbol_id: str, qualified_name: str, path: str, tier: str = "treesitter") -> dict:
    return {
        "symbol_id": symbol_id,
        "qualified_name": qualified_name,
        "name": qualified_name.rsplit("::", 1)[-1],
        "signature": f"def {qualified_name.rsplit('::', 1)[-1]}(self)",
        "path": path,
        "start_line": 10,
        "end_line": 20,
        "tier": tier,
        "kind": "method",
    }


GET_IN_X = _row("get-x", "pkg.a.x::Reader::get", "pkg/a/x.py")
GET_IN_LIB = _row("get-lib", "lib.b::Cache::get", "lib/b.py")
GET_IN_TEST = _row("get-test", "tests.test_c::Stub::get", "tests/test_c.py")
GETS = [GET_IN_X, GET_IN_LIB, GET_IN_TEST]
OTHERS = [
    {"path": "lib/b.py", "qualified_name": "lib.b::Cache::get", "start_line": 10},
    {"path": "tests/test_c.py", "qualified_name": "tests.test_c::Stub::get", "start_line": 10},
]


class _Repo:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.lookups: list[str] = []
        self.bodies: list[str] = []

    async def symbols_by_name(self, org, ns, name, *, limit=50, path=""):
        self.lookups.append(name)
        bare = name.replace(".", "::").rsplit("::", 1)[-1]
        return [r for r in self.rows if r["name"] == bare and path in ("", r["path"])]

    async def symbols_fuzzy(self, org, ns, needle, **_kw):
        return []

    async def grep_chunks(self, org, ns, pattern, **_kw):
        return []

    async def test_map_for(self, org, ns, paths, **_kw):
        return []

    async def all_state(self, org, ns):
        return {}


@pytest.fixture(autouse=True)
def _intel_on(monkeypatch):
    monkeypatch.setattr(settings, "code_intel_enabled", True)
    monkeypatch.setattr(settings, "code_org", "o")
    monkeypatch.setattr(settings, "code_namespace", "n")


def _edit(repo: _Repo, **fields: Any) -> Any:
    from server.code.api.models_symbol import CodeEditContextInput
    from server.code.app.symbol import outline
    from server.code.app.symbol import symbol as h

    async def body(r, org, ns, sym):
        repo.bodies.append(sym["symbol_id"])
        return f"<body {sym['symbol_id']}>"

    async def go():
        with (
            patch.object(h, "CodeRepo", return_value=repo),
            patch.object(h, "symbol_body", new=body),
            patch.object(outline, "symbol_body", new=body),
            patch.object(h, "schedule_code_trace", new=lambda **k: None),
        ):
            return await h.handle_code_edit_context(
                CodeEditContextInput(include_lessons=False, include_related_source=False, **fields)
            )

    return asyncio.run(go())


def _target(out: Any, name: str) -> Any:
    return next(target for target in out.edit_targets if target.name == name)


@pytest.mark.parametrize(
    ("unique_path", "picked_by"),
    [("pkg/a/x.py", "same_file"), ("pkg/a/y.py", "same_dir")],
)
def test_the_batch_places_a_bare_name_and_lists_the_other_definitions(unique_path, picked_by):
    unique = _row("open", "pkg.a::open_reader", unique_path)
    repo = _Repo([*GETS, unique])
    out = _edit(repo, names=["get", "open_reader"])
    assert [d.unit_id for d in out.definitions] == ["get-x", "open"]
    get = _target(out, "get")
    assert (get.status, get.definition_indices, get.picked_by) == ("resolved", [0], picked_by)
    assert get.candidates == OTHERS
    assert sorted(repo.bodies) == ["get-x", "open"], "no body is read for a candidate"
    assert repo.lookups == ["get", "open_reader"], "each name resolves once"
    placing = _target(out, "open_reader")
    assert not placing.candidates and "picked_by" not in placing.model_dump()


def test_a_spelled_path_places_a_bare_name():
    repo = _Repo([*GETS, _row("close", "pkg.a.x::close_reader", "pkg/a/x.py")])
    out = _edit(repo, names=["pkg/a/x.py:close_reader", "get"])
    assert [d.unit_id for d in out.definitions] == ["close", "get-x"]
    assert _target(out, "get").picked_by == "same_file"


def test_both_tiers_of_the_placed_definition_stay_and_the_mcp_reply_keeps_the_candidates():
    from server.transport.lean_results import mcp_op_result

    header = {**_row("get-x-scip", "pkg.a.x::Reader::get", "pkg/a/x.pyi", "scip"), "end_line": 10}
    repo = _Repo([GET_IN_X, GET_IN_LIB, header, _row("open", "pkg.a::open_reader", "pkg/a/x.py")])
    out = _edit(repo, names=["get", "open_reader"])
    get = _target(out, "get")
    assert [out.definitions[i].unit_id for i in get.definition_indices] == ["get-x", "get-x-scip"]
    assert get.candidates == OTHERS[:1] and get.picked_by == "same_file"
    lean = mcp_op_result("code.edit_context", out.model_dump(mode="json"), {}, None)
    assert lean["edit_targets"][0]["candidates"] == OTHERS[:1]
    assert lean["edit_targets"][0]["picked_by"] == "same_file"
    assert "picked_by" not in lean["edit_targets"][1]


@pytest.mark.parametrize(
    "names",
    [
        ["get", "open_reader"],  # nothing shares a file or a directory
        ["get"],  # a single bare name in a batch
        ["get", "put"],  # two bare names several files define
    ],
)
def test_a_batch_that_places_nothing_returns_every_definition(names):
    puts = [
        _row("put-lib", "lib.b::Cache::put", "lib/b.py"),
        _row("put-x", "x.y::W::put", "x/y.py"),
    ]
    repo = _Repo([*GETS, *puts, _row("open", "other.z::open_reader", "other/z.py")])
    out = _edit(repo, names=names)
    get = _target(out, "get")
    assert [out.definitions[i].unit_id for i in get.definition_indices] == [
        "get-x",
        "get-lib",
        "get-test",
    ]
    assert get.status == "ambiguous" and not get.candidates
    assert all("picked_by" not in target.model_dump() for target in out.edit_targets)


def test_a_single_name_returns_every_definition():
    out = _edit(_Repo(GETS), name="get")
    assert [d.unit_id for d in out.definitions] == ["get-x", "get-lib", "get-test"]
    assert out.ambiguous and not out.candidates and not out.edit_targets


def test_a_batch_of_names_with_one_definition_each_serves_the_reply_it_served_before():
    rows = [
        _row("open", "pkg.a.x::open_reader", "pkg/a/x.py"),
        _row("close", "pkg.a.y::close_reader", "pkg/a/y.py"),
    ]
    repo = _Repo(rows)
    out = _edit(repo, names=["open_reader", "pkg/a/y.py:close_reader", "missing"])
    assert [(d.unit_id, d.body) for d in out.definitions] == [
        ("open", "<body open>"),
        ("close", "<body close>"),
    ]
    plain = {
        "candidates": [],
        "resolved_by": "",
        "presence": [],
        "hierarchy": {},
        "documented_in": [],
    }
    targets = [target.model_dump() for target in out.edit_targets]
    assert all(target.pop("trace_run_id") for target in targets[:2])
    assert targets == [
        {"name": "open_reader", "status": "resolved", "definition_indices": [0], **plain},
        {
            "name": "pkg/a/y.py:close_reader",
            "status": "resolved",
            "definition_indices": [1],
            **plain,
            "resolved_by": "file_symbol",
        },
        {
            "name": "missing",
            "status": "not_found",
            "definition_indices": [],
            **plain,
            "trace_run_id": "",
        },
    ]
    assert repo.lookups.count("missing") == 1, "a name that resolves nothing is not read twice"
