"""The walk checks every definition against one batch of live file rows."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from tests.unit.test_code_search_connectivity import _ORDER, _Repo, _row, _run, _site, _state


@pytest.mark.parametrize("extend", [False, True])
async def test_each_symbol_and_file_is_read_once_in_a_walk(monkeypatch, extend):
    repo, st = _Repo(), _state()
    rejected = [] if extend else ["missing", "overload", "outside"]
    repo.sites.extend(_site("handler", s) for s in rejected)
    repo.rows["outside"] = _row("outside", "private/api.py")
    if extend:
        repo.sites += [_site("check", "leaf"), _site("check", "sibling")]
        repo.rows["sibling"] = _row("sibling", "src/check.py")

    lookup = repo.symbol_spans_by_ids

    async def spans(org, ns, ids, *, source_only):
        rows = await lookup(org, ns, ids, source_only=source_only)
        return [r for r in rows if r["symbol_id"] != "missing"] + [
            dict(r, path="src/other.py") for r in rows if r["symbol_id"] == "overload"
        ]

    symbols = AsyncMock(side_effect=spans)
    files = AsyncMock(wraps=repo.file_rows_for_paths)
    monkeypatch.setattr(repo, "symbol_spans_by_ids", symbols)
    monkeypatch.setattr(repo, "file_rows_for_paths", files)
    units = await _run(repo, st, prefix="src/")
    assert not st.result.partial
    assert {u.symbol for u in units} == set(_ORDER) | ({"check", "leaf"} if extend else {"check"})
    first = sorted(["check", "handler", "writer", *rejected])
    assert [c.args[2] for c in symbols.await_args_list] == [first] + (
        [["leaf", "sibling"]] if extend else []
    )
    paths = ["src/check.py", "src/handler.py", "src/writer.py"]
    files.assert_awaited_once_with("org", "ns", sorted(paths + (["src/leaf.py"] if extend else [])))


@pytest.mark.parametrize("bad", ["seed", "leaf", "shared", "absent", "error"])
async def test_one_bad_definition_drops_the_whole_walk_before_scoring(monkeypatch, bad):
    repo, st = _Repo(), _state()
    repo.sites.append(_site("check", "leaf"))
    if bad == "shared":
        repo.rows["leaf"] = dict(_row("leaf", "src/check.py"), end_line=11)
    lookup = repo.file_rows_for_paths

    async def files(org, ns, paths):
        rows = await lookup(org, ns, paths)
        if bad == "absent":
            rows.pop("src/leaf.py", None)
        elif bad == "error" and "src/leaf.py" in rows:
            rows["src/leaf.py"]["index_error"] = "parse"
        elif bad in ("seed", "leaf"):
            path = "src/handler.py" if bad == "seed" else "src/leaf.py"
            if path in rows:
                rows[path]["indexed_commit"] = "a" * 40
        return rows

    monkeypatch.setattr(repo, "file_rows_for_paths", files)
    units = await _run(repo, st)
    assert [u.symbol for u in units] == _ORDER
    assert st.result.partial_reason == "connectivity: stale definition"
    assert not repo.stats_calls and "connectivity_support" not in st.work


@pytest.mark.parametrize("stale", ["definition", "call"])
async def test_a_revision_mismatch_names_the_stale_row(monkeypatch, stale):
    repo, st = _Repo(), _state()
    lookup = repo.symbol_spans_by_ids

    async def spans(org, ns, ids, *, source_only):
        rows = await lookup(org, ns, ids, source_only=source_only)
        for row in rows:
            if row["symbol_id"] == "check":
                row["extent_commit"] = "a" * 40
        return rows

    if stale == "definition":
        monkeypatch.setattr(repo, "symbol_spans_by_ids", spans)
    else:
        repo.sites[1]["indexed_commit"] = "a" * 40
    units = await _run(repo, st)
    assert [u.symbol for u in units] == _ORDER
    assert st.result.partial_reason == f"connectivity: stale {stale}"
