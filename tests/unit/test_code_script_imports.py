"""A script example can use more than one import from the same module."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, patch

import pytest

from server.code.app.index import gitrepo
from server.code.app.search import connectivity as graph
from server.code.app.search import script_bindings, search
from server.code.app.search.state import CodeSearchResult
from server.code.domain.git_blob import blob_sha
from server.code.domain.units import budget_units, estimate_unit_tokens
from server.settings import settings
from tests.unit.code_search_world import Embedder
from tests.unit.test_code_search_called_helpers import _HEAD, _Packets, _row

_ALIAS = "I am using a message queue. After `import {consume, empty} from 'packets'`, what does `consume(7, () => empty)` return?"
_CALLS = """I use these functions with `consume`, `size` and `copy` imported.
```js
consume(packet, frame => {
  frame.length = 3
  seen = size(frame)
  snap = copy(frame)
  frame.length = 4
})
```
What does seen contain? What value do I see at snap.length?"""


class _Imports(_Packets):
    def __init__(self, ext: str = "ts") -> None:
        super().__init__()
        entry, worker, barrel, data = (
            f"lib/{p}.{ext}" for p in ("packets", "queue", "api", "data")
        )
        self.root = _row(
            "lib.queue::Queue::consume",
            3,
            "  consume(value, callback) {\n    const result = callback(value);\n"
            "    return result === MISSING ? null : result;\n  }\n",
            worker,
        )
        self.header = dict(
            _row("", 1, 'export { MISSING as empty, size, copy } from "./api";\n', entry),
            kind="other",
            symbol_ids=[],
        )
        self.alias = dict(
            _row("lib.data::MISSING", 1, "export const MISSING = Symbol();\n", data),
            kind="class_skeleton",
        )
        self.defs = [
            self.root,
            dict(
                _row("lib.packets::consume", 4, "export const consume = one.consume;\n", entry),
                kind="class_skeleton",
            ),
            self.alias,
            _row(
                "lib.data::size",
                3,
                "export function size(item) {\n  return item.length;\n}\n",
                data,
            ),
            _row(
                "lib.data::copy",
                8,
                "export function copy(item) {\n  return duplicate(item);\n}\n",
                data,
            ),
            _row(
                "lib.data::duplicate",
                12,
                "function duplicate(item) {\n  return {...item};\n}\n",
                data,
            ),
        ]
        self.extra = {
            worker: {1: 'import { MISSING } from "./api";', 2: "export class Queue {", 7: "}"},
            barrel: {1: 'export * from "./data";', 2: 'export * from "./queue";'},
            entry: {2: 'import {Queue} from "./api";', 3: "const one = new Queue();"},
        }
        self.leaders = [self.root, self.defs[1], self.alias, *self.rows, self.defs[-1], self.header]
        self.lookups = 0

    def source(self, path: str) -> bytes:
        lines = [""] * 30
        for row in [*self.defs, self.header]:
            if row["path"] == path:
                lines[row["start_line"] - 1 : row["end_line"]] = row["content"].splitlines()
        for line, content in self.extra.get(path, {}).items():
            lines[line - 1] = content
        return ("\n".join(lines) + "\n").encode()

    async def file_rows_for_paths(
        self, org: str, ns: str, paths: list[str]
    ) -> dict[str, dict[str, Any]]:
        assert (org, ns) == ("acme", "code-packets")
        present = {*self.extra, *(r["path"] for r in self.defs)}
        return {
            p: dict(indexed_commit=_HEAD, index_error="", loc=30, blob_sha=blob_sha(self.source(p)))
            for p in paths
            if p in present
        }

    async def symbols_named(
        self, org: str, ns: str, names: list[str], **kw: Any
    ) -> list[dict[str, Any]]:
        assert (org, ns) == ("acme", "code-packets")
        self.lookups += 1
        return [
            dict(
                name=r["scope"].split("::")[-1],
                qualified_name=r["scope"],
                path=r["path"],
                kind=r["kind"],
            )
            for r in self.defs
            if r["scope"].split("::")[-1] in names
        ]


@pytest.fixture(autouse=True)
def _signals(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "code_fusion_signals", True)


async def _search(repo: _Imports, query: str, **options: Any) -> CodeSearchResult:
    async def read(commit: str, path: str, **kw: Any) -> bytes:
        assert commit == _HEAD and 0 < kw["max_bytes"] <= 131072
        repo.blob_reads.append(path)
        return repo.source(path)

    with (
        patch.object(script_bindings, "repo_for_namespace", return_value=SimpleNamespace()),
        patch.object(script_bindings, "present_dir", AsyncMock(return_value="checkout")),
        patch.object(gitrepo.LocalBlobBatch, "read", AsyncMock(side_effect=read)),
    ):
        return await search(
            cast(Any, repo),
            "acme",
            "code-packets",
            query=query,
            embedder=Embedder(),
            rerank_endpoint="none",
            llm_legs="none",
            deadline_ms=0,
            **options,
        )


@pytest.mark.parametrize("ext", ["js", "ts"])
async def test_imported_value_keeps_the_public_alias_and_the_comparison(ext: str) -> None:
    repo = _Imports(ext)
    result = await _search(repo, _ALIAS)
    assert any("MISSING as empty" in u.body for u in result.units)
    assert any("=== MISSING" in u.body for u in result.units[:2])
    assert len({u.unit_id for u in result.pool}) == len(result.pool)
    assert repo.lookups == 1


@pytest.mark.parametrize("ext", ["js", "ts"])
async def test_imported_calls_reuse_the_name_lookup_and_include_the_returned_call(ext: str) -> None:
    repo = _Imports(ext)
    result = await _search(repo, _CALLS)
    assert {u.symbol for u in result.units[:2]} == {r["scope"] for r in repo.defs[:2]}
    assert [u.symbol for u in result.units[2:]] == [r["scope"] for r in repo.defs[3:]]
    assert repo.lookups == 1
    assert result.pool[:5] == result.units
    assert len({u.unit_id for u in result.pool}) == len(result.pool)
    assert "return {...item}" in result.units[-1].body
    cards, used = budget_units(result.units, 0, bodies="none")
    compact = await _search(repo, _CALLS, bodies="none", token_budget=used)
    assert compact.units == cards and compact.tokens_returned == sum(
        map(estimate_unit_tokens, cards)
    )


@pytest.mark.parametrize("query", [_CALLS, _ALIAS])
async def test_a_short_page_keeps_the_same_order_and_displays_complete_evidence(query: str) -> None:
    repo = _Imports()
    page = await _search(repo, query)
    short = await _search(repo, query.replace(" ", "  "), top_k=2)
    assert short.pool == page.pool
    assert short.units == page.units[:2]
    cards, _ = budget_units(page.units, 0, bodies="none")
    wanted = {2, 3, 4} if query == _CALLS else {1, 2, 3}
    # The budget first reserves every card. Some small helpers cost less than their card.
    limit = max(
        sum(map(estimate_unit_tokens, cards)),
        sum(estimate_unit_tokens(u if i in wanted else cards[i]) for i, u in enumerate(page.units)),
    )
    compact = await _search(repo, query, token_budget=limit)
    assert compact.tokens_returned <= limit
    assert all(compact.units[i].body == page.units[i].body for i in wanted)


@pytest.mark.parametrize("change", ["other-module", "type-only", "hidden", "shadow", "comment"])
async def test_only_a_compared_value_from_the_same_module_can_supply_the_alias(change: str) -> None:
    repo = _Imports()
    if change == "other-module":
        repo.extra["lib/queue.ts"][1] = 'import { MISSING } from "./mock";'
    elif change == "type-only":
        repo.header["content"] = repo.header["content"].replace("MISSING", "type MISSING")
    elif change == "hidden":
        repo.extra["lib/api.ts"][1] = 'export * from "./other";'
    elif change == "shadow":
        repo.root["content"] = repo.root["content"].replace(
            "value, callback", "value, callback, MISSING"
        )
    else:
        repo.root["content"] = repo.root["content"].replace("=== MISSING", "=== 3 /* MISSING */")
    result = await _search(repo, _ALIAS)
    assert "related_methods=" not in result.score_explanation
    assert all("MISSING as empty" not in u.body for u in result.units)


@pytest.mark.parametrize(
    "change", ["other-package", "mixed", "no-import", "locations", "other-name"]
)
async def test_do_not_read_source_for_unrelated_requests(change: str) -> None:
    query = {
        "other-package": _ALIAS.replace("packets", "different"),
        "mixed": _CALLS.replace("size(frame)", "frame.size()"),
        "no-import": _CALLS.replace(" imported", ""),
        "locations": _ALIAS.replace(
            "what does `consume(7, () => empty)` return", "where is consume defined"
        ),
        "other-name": _ALIAS.replace("() => empty", "() => alternate"),
    }[change]
    repo = _Imports()
    await _search(repo, query)
    assert not repo.blob_reads


@pytest.mark.parametrize(
    "change", ["same-name", "second-file", "missing", "two-modules", "excluded"]
)
async def test_ambiguous_or_missing_source_keeps_the_ranked_hits(change: str) -> None:
    repo = _Imports()
    options: dict[str, Any] = {}
    if change == "same-name":
        repo.defs.append(dict(repo.defs[3], chunk_id="again", start_line=20, end_line=22))
    elif change == "second-file":
        repo.defs.append(_row("lib.extra::copy", 1, "export function copy() {}\n", "lib/extra.ts"))
    elif change == "missing":
        del repo.extra["lib/api.ts"]
    elif change == "two-modules":
        repo.extra["lib/api.js"] = {1: 'export * from "./data";'}
    else:
        options["exclude_unit_ids"] = [str(repo.defs[3]["chunk_id"])]
    result = await _search(repo, _CALLS, **options)
    assert not any(u.symbol == "lib.data::size" for u in result.pool)
    assert "called_helpers=" not in result.score_explanation


@pytest.mark.parametrize("explicit", [False, True])
async def test_a_barrel_cannot_assume_a_directory_wins_over_a_file(explicit: bool) -> None:
    repo = _Imports()
    for row in repo.defs:
        if row["path"] == "lib/data.ts":
            row["path"] = "lib/data/index.ts"
    repo.extra["lib/data.ts"] = {1: "export function size() { return 0; }"}
    if explicit:
        repo.extra["lib/api.ts"][1] = 'export * from "./data/index";'
    page = await _search(repo, _CALLS)
    assert any(u.symbol == "lib.data::size" for u in page.units) is explicit


@pytest.mark.parametrize("explicit", [False, True])
async def test_a_comparison_must_resolve_the_exact_import_specifier(explicit: bool) -> None:
    repo = _Imports()
    repo.extra["lib/api/index.ts"] = {1: 'export * from "../data";'}
    repo.extra["lib/api.ts"] = {1: "export const MISSING = 0;"}
    repo.header["content"] = repo.header["content"].replace("./api", "./api/index")
    if explicit:
        repo.extra["lib/queue.ts"][1] = 'import { MISSING } from "./api/index";'
    page = await _search(repo, _ALIAS)
    assert any("MISSING as empty" in u.body for u in page.units) is explicit


async def test_a_shadowed_delegate_does_not_join_the_imported_pair() -> None:
    repo = _Imports()
    copy = repo.defs[4]
    copy["content"] = copy["content"].replace("copy(item)", "copy(item, duplicate)")
    page = await _search(repo, _CALLS)
    assert [u.symbol for u in page.units[2:4]] == ["lib.data::size", "lib.data::copy"]
    assert not any(u.symbol == "lib.data::duplicate" for u in page.units)


async def test_changed_revision_rejects_all_added_bodies() -> None:
    repo = _Imports()
    with patch.object(
        repo,
        "state_with_clock",
        AsyncMock(
            side_effect=[
                ({"code-packets": {"git_head": {"value": _HEAD, "version": v}}}, v) for v in (1, 2)
            ]
        ),
    ):
        result = await _search(repo, _CALLS)
    assert repo.blob_reads
    assert not any(u.symbol == "lib.data::size" for u in result.pool)
    assert "called_helpers=" not in result.score_explanation


async def test_a_direct_module_and_a_script_import_need_no_reexport_hop() -> None:
    repo = _Imports("js")
    repo.header["content"] = repo.header["content"].replace("./api", "./data")
    query = _CALLS.replace(
        _CALLS.splitlines()[0], "After `import {consume, size, copy} from 'packets'`, I run this."
    )
    result = await _search(repo, query)
    assert [u.symbol for u in result.units[2:]] == [r["scope"] for r in repo.defs[3:]]
    assert "lib/api.js" not in repo.blob_reads


@pytest.mark.parametrize("stop", ["deadline", "denied", "disabled", "stale"])
async def test_stop_before_serving_unverified_definitions(
    stop: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _Imports()
    if stop == "deadline":
        monkeypatch.setattr(graph, "walk_budget_ms", lambda *a, **kw: 0)
    elif stop == "denied":
        monkeypatch.setattr(graph, "_eligible", lambda *a: lambda p: p != "lib/data.ts")
    elif stop == "disabled":
        monkeypatch.setattr(settings, "code_fusion_signals", False)
    else:
        monkeypatch.setattr(script_bindings, "_verified_blob", AsyncMock(return_value=(None, 0)))
    result = await _search(repo, _CALLS)
    assert not repo.blob_reads
    assert not any(u.symbol == "lib.data::size" for u in result.pool)
    if stop == "deadline":
        assert result.retrieval_work["called_helpers_deadline"] == 1
