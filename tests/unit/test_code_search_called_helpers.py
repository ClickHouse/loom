"""A question about one function can need the short definitions behind its calls."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, patch
from uuid import UUID

import pytest

from server.code.app.search import connectivity as graph
from server.code.app.search import script_bindings, search
from server.code.app.search.state import CodeSearchResult
from server.code.app.search_fanout import FANOUT_MEMBER
from server.code.domain.git_blob import blob_sha
from server.code.domain.search_scope import build_scope
from server.code.domain.units import budget_units, estimate_unit_tokens
from server.observability import degradations
from server.settings import settings
from tests.unit.clock_fake import ManualClock, idle_time
from tests.unit.code_search_world import ChunkRepo, Embedder, chunk_row

_HEAD = "c" * 40
_QUERY = "How does trimPrefix decide which bytes to keep when the message is framed?"
_PATH = "lib/packet.ts"


def _row(name: str, start: int, text: str, path: str = _PATH) -> dict[str, Any]:
    return {
        **chunk_row("chunk-" + name, path, name, start),
        "symbol_ids": [name],
        "content": text,
        "end_line": start + len(text.splitlines()) - 1,
    }


class _Packets(ChunkRepo):
    def __init__(self) -> None:
        self.root = _row(
            "lib.packet::trimPrefix",
            1,
            "export function trimPrefix(bytes: number[]) {\n  return bytes.slice(offset() + 1);\n}\n",
        )
        self.root["chunk_id"] = UUID(int=1)
        self.defs = [
            self.root,
            _row(
                "lib.packet::offset",
                5,
                "function offset() {\n  if (framed()) return 2;\n  return 0;\n}\n",
            ),
            _row("lib.packet::framed", 10, "function framed() {\n  return enabled() && !raw;\n}\n"),
            _row("lib.packet::enabled", 15, "function enabled() {\n  return !!flags.header;\n}\n"),
        ]
        self.nested: list[dict[str, Any]] = []
        self.calls = [(0, 1, 2), (1, 2, 6), (2, 3, 11)]
        self.reads: list[str] = []
        self.blob_reads: list[str] = []
        self.leaders = [self.root, *self.rows]
        self.suffix = ""
        self.owner = "class Queue:"
        self.link = "import {unwrap} from './tasks.js';"

    def source(self, path: str) -> bytes:
        lines = [""] * 100
        if path == "lib/queue.py":
            lines[: len(self.owner.splitlines())] = self.owner.splitlines()
        if path == "lib/queue.ts":
            lines[0] = self.link
            lines[19], lines[34] = "class Queue {", "}"
        for row in self.defs:
            if row["path"] == path and row not in self.nested:
                lines[row["start_line"] - 1 : row["end_line"]] = row["content"].splitlines()
        return ("\n".join(lines) + "\n" + self.suffix).encode()

    async def lexical_search_chunks(self, *a, **kw):
        return [dict(r, lex_score=10 - i) for i, r in enumerate(self.leaders)]

    async def vector_search_chunks(self, *a, **kw):
        return [dict(r, distance=0.1 + i / 100) for i, r in enumerate(self.leaders)]

    async def pr_corpus_stats(self, org, ns, tokens, **kw):
        return [0] * len(tokens), 0

    async def get_state(self, org, ns, key):
        assert (org, ns, key) == ("acme", "code-packets", "git_head")
        return _HEAD

    async def live_paths_named(self, org, ns, name, *, limit):
        assert (org, ns, name) == ("acme", "code-packets", "package.json")
        return []

    async def symbols_named(self, org, ns, names, **kw):
        name = self.root["scope"].split("::")[-1]
        return (
            [
                dict(
                    name=name,
                    qualified_name=self.root["scope"],
                    path=self.root["path"],
                    kind="function",
                )
            ]
            if name in names
            else []
        )

    async def definition_chunks(self, org, ns, model, definitions, **kw):
        assert (org, ns, model) == ("acme", "code-packets", "fake-embed")
        return [
            r.copy()
            for r in self.defs
            if (r["path"], r["scope"]) in definitions and r not in self.nested
        ]

    async def state_with_clock(self, org, namespaces):
        assert (org, namespaces) == ("acme", ["code-packets"])
        return {"code-packets": {"git_head": {"value": _HEAD, "version": 1}}}, 1

    async def edges_for_symbols(self, org, ns, ids, **kw):
        assert (org, ns, kw["direction"]) == ("acme", "code-packets", "callees")
        assert kw["with_revision"] and kw["edge_kinds"] == ["calls"]
        self.reads.extend(ids)
        return [
            dict(
                from_symbol_id=self.defs[a]["scope"],
                from_qualified_name=self.defs[a]["scope"],
                to_symbol_id=self.defs[b]["scope"],
                to_qualified_name=self.defs[b]["scope"],
                path=self.defs[a]["path"],
                line=line,
                edge_kind="calls",
                confidence=1.0,
                tier="treesitter",
                indexed_commit=_HEAD,
            )
            for a, b, line in self.calls
            if self.defs[a]["scope"] in ids
        ][: kw["limit"]]

    async def symbol_spans_by_ids(self, org, ns, ids, *, source_only):
        assert (org, ns, source_only) == ("acme", "code-packets", True)
        return [
            dict(**r, symbol_id=r["scope"], qualified_name=r["scope"], extent_commit=_HEAD)
            for r in self.defs
            if r["scope"] in ids
        ]

    async def function_chunk_starts(self, org, ns, model, keys, *, revisions):
        assert revisions == {path: _HEAD for path, _, _ in keys}
        return {key: key[-1] for key in keys}

    async def file_rows_for_paths(self, org, ns, paths):
        return {
            p: dict(
                indexed_commit=_HEAD, index_error="", loc=100, blob_sha=blob_sha(self.source(p))
            )
            for p in paths
        }


@pytest.fixture(autouse=True)
def _settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "code_fusion_signals", True)


async def _find(repo: _Packets, query: str = _QUERY, **opts: Any) -> CodeSearchResult:
    loop = asyncio.get_running_loop()
    clock = ManualClock(t=loop.time())

    async def read(commit: str, path: str, **kw: Any) -> bytes:
        assert commit == _HEAD and 0 < kw["max_bytes"] <= 131072
        repo.blob_reads.append(path)
        return repo.source(path)

    # The manual clock jumps to the deadline while an external thread runs.
    async def local(fn: Any, *args: Any) -> Any:
        # Inline parsing spends no simulated time. Do not count a cold parser
        # launch against the next module's lock wait on the real clock.
        wait = script_bindings.bounded_parse.LOCK_WAIT
        assert wait.get() is not None
        token = wait.set(None)
        try:
            return fn(*args)
        finally:
            wait.reset(token)

    with (
        idle_time(loop, clock),
        patch.object(graph, "time", clock),
        patch.object(script_bindings, "asyncio", SimpleNamespace(to_thread=local)),
        patch.object(script_bindings, "repo_for_namespace", return_value=SimpleNamespace()),
        patch.object(script_bindings, "present_dir", AsyncMock(return_value="checkout")),
        patch.object(script_bindings.gitrepo.LocalBlobBatch, "read", AsyncMock(side_effect=read)),
    ):
        return await search(
            cast(Any, repo),
            "acme",
            "code-packets",
            query=query,
            embedder=Embedder(),
            **({"rerank_endpoint": "none", "llm_legs": "none", "deadline_ms": 0} | opts),
        )


async def test_short_return_chain_keeps_the_first_result_and_follows_the_named_function() -> None:
    repo = _Packets()
    repo.leaders = list(repo.rows)
    result = await _find(repo)
    assert [u.symbol for u in result.units] == [
        repo.rows[0]["scope"],
        *(r["scope"] for r in repo.defs),
    ]
    assert result.units == result.pool[:5]
    assert len(result.pool) == len({u.unit_id for u in result.pool}) == 8
    assert "flags.header" in result.units[-1].body
    assert [u.via for u in result.units] == [
        "both",
        "definition",
        "connectivity",
        "connectivity",
        "connectivity",
    ]
    assert [u.score for u in result.pool] == sorted((u.score for u in result.pool), reverse=True)
    assert len(repo.reads) == 3


async def test_a_complete_chain_fits_when_the_first_hit_stays_a_pointer() -> None:
    repo = _Packets()
    repo.leaders = list(repo.rows)
    repo.leaders[0] = {
        **repo.leaders[0],
        "content": "def send(bucket, key):\n    return bucket.transport.send(key)\n",
        "end_line": 2,
    }
    repo.defs[-1]["content"] = (
        "function enabled() {\n  return flags.header && flags.transport === 'binary';\n}\n"
    )
    full = await _find(repo, bodies="auto", token_budget=0)
    cards, _ = budget_units(full.units, 0, bodies="none")
    expected = [cards[0], *full.units[1:]]
    cap = sum(map(estimate_unit_tokens, expected))
    assert budget_units(full.units, cap)[0] != expected
    limited = await _find(repo, bodies="auto", token_budget=cap)
    assert limited.units == expected
    assert limited.tokens_returned == cap
    assert limited.pool == full.pool
    # A shorter page should not make room for only part of the chain.
    short_cap = cap - estimate_unit_tokens(expected[-1])
    short = await _find(repo, top_k=4, bodies="auto", token_budget=short_cap)
    assert short.units == budget_units(full.units[:4], short_cap)[0]
    assert short.pool == full.pool


@pytest.mark.parametrize(
    "query",
    [
        "Which functions wrap trimPrefix(bytes)?",
        "Which methods delegate to trimPrefix(bytes)?",
        "What wraps trimPrefix(bytes)?",
        "What wraps trimPrefix?",
        "What wraps `trimPrefix`?",
        "What delegates to trimPrefix?",
        "What delegates to 'trimPrefix'?",
        "What delegates to trimPrefix(bytes)?",
        "What forwards requests to trimPrefix(bytes)?",
        "Which helper wraps trimPrefix?",
        "Which exported function wraps trimPrefix?",
        "Which of the higher-level helpers wrap trimPrefix(bytes)?",
        "What forwards its arguments to trimPrefix?",
        "What forwards all its UTF8 bytes to trimPrefix?",
        "Which helper passes the raw bytes to trimPrefix?",
        "Which public API delegates to trimPrefix?",
        "Which function is responsible for wrapping trimPrefix?",
        "Which public API depends on trimPrefix?",
        "What returns the result of trimPrefix?",
        "How does send handle an exception from trimPrefix(bytes)?",
    ],
)
async def test_a_helper_chain_cannot_hide_the_requested_caller(query: str) -> None:
    repo = _Packets()
    repo.leaders = [dict(row, path="app/a.ts") for row in repo.rows]
    repo.leaders[0].update(
        content="export function send(bytes: number[]) {\n  return trimPrefix(bytes);\n}\n",
        end_line=3,
    )
    repo.defs[-1]["content"] = (
        "function enabled() {\n  return flags.header && flags.transport === 'binary';\n}\n"
    )
    full = await _find(repo, query, bodies="auto", token_budget=0)
    assert [u.symbol for u in full.units[:2]] == ["app.a::send", repo.root["scope"]]
    cards, _ = budget_units(full.units, 0, bodies="none")
    cap = sum(map(estimate_unit_tokens, [cards[0], *full.units[1:]]))
    expected = budget_units(full.units, cap)
    assert expected[0][0].body
    limited = await _find(repo, query, bodies="auto", token_budget=cap)
    assert (limited.units, limited.tokens_returned) == expected
    assert limited.pool == full.pool


def _worker() -> _Packets:
    repo = _Packets()
    path = "lib/queue.py"
    nested = (
        "        async def deliver():\n"
        "            try:\n"
        "                await self.prepare(item)()\n"
        "            except RuntimeError as error:\n"
        "                await self.report(error)\n"
    )
    repo.root = _row(
        "lib.queue::Queue::send_later",
        10,
        "    def send_later(self, item):\n" + nested + "        schedule(deliver())\n",
        path,
    )
    child = _row(repo.root["scope"] + "::deliver", 11, nested, path)
    repo.defs = [
        repo.root,
        child,
        _row(
            "lib.queue::Queue::prepare",
            18,
            "    def prepare(self,item):\n        return item.send\n",
            path,
        ),
        _row(
            "lib.queue::Queue::report",
            22,
            "    async def report(self,error):\n        await self.notify(error)\n        log(error)\n",
            path,
        ),
    ]
    repo.nested = [child]
    repo.calls = [(0, 1, 16), (1, 2, 13), (1, 3, 15)]
    repo.leaders = [repo.root, *repo.rows]
    return repo


_WORKER = "What happens when Queue.send_later fails while trying to deliver a message?"


async def test_nested_handler_needs_no_separate_callback_body() -> None:
    repo = _worker()
    result = await _find(repo, _WORKER)
    assert result.retrieval_work["called_helpers"] == 1
    assert [u.symbol for u in result.units[:2]] == [repo.root["scope"], repo.defs[-1]["scope"]]
    assert "await self.notify" in result.units[1].body
    assert repo.reads == [repo.root["scope"], repo.nested[0]["scope"]]
    assert repo.blob_reads == [repo.root["path"]]


@pytest.mark.parametrize(
    "setup",
    [
        "self.report = report",
        "self.send_later = report",
        "setattr(self, 'report', report)",
        "self.__dict__['report'] = report",
        "setter = self.__setattr__; setter('report', report)",
        "set_attr = setattr; set_attr(self, 'report', report)",
        "object.__setattr__(self, 'report', report)",
    ],
)
async def test_a_constructor_can_supply_another_callback(setup: str) -> None:
    repo = _worker()
    repo.owner += "\n    def __init__(self, report):\n        " + setup
    result = await _find(repo, _WORKER)
    assert result.units[1].symbol != repo.defs[-1]["scope"]


@pytest.mark.parametrize(
    "suffix",
    [
        "    report = other\n",
        "    def __getattribute__(self, name): return other\n",
        "Queue.report = other\n",
        "class Queue: pass\n",
        "class Broken",
    ],
)
async def test_the_indexed_methods_must_belong_to_the_same_unmodified_class(suffix: str) -> None:
    repo = _worker()
    repo.suffix = suffix
    result = await _find(repo, _WORKER)
    assert result.units[1].symbol != repo.defs[-1]["scope"]


async def test_a_constructor_can_store_an_unrelated_attribute() -> None:
    repo = _worker()
    repo.owner += "\n    def __init__(self, report):\n        self.name = report"
    result = await _find(repo, _WORKER)
    assert result.units[1].symbol == repo.defs[-1]["scope"]


@pytest.mark.parametrize("index", [0, -1])
@pytest.mark.parametrize("parameters", ["actual, /, self,", "self, /,"])
async def test_only_the_first_positional_parameter_receives_the_instance(
    index: int, parameters: str
) -> None:
    repo = _worker()
    row = repo.defs[index]
    row["content"] = row["content"].replace("(self,", "(" + parameters)
    result = await _find(repo, _WORKER)
    assert (result.units[1].symbol == repo.defs[-1]["scope"]) is parameters.startswith("self")


@pytest.mark.parametrize("start,end", [(15, 15), (11, 16)])
async def test_the_callback_extent_must_agree_with_the_enclosing_source(
    start: int, end: int
) -> None:
    repo = _worker()
    repo.nested[0].update(start_line=start, end_line=end)
    result = await _find(repo, _WORKER)
    assert not result.retrieval_work.get("called_helpers")


@pytest.mark.parametrize(
    "bind",
    [
        "deliver = other",
        "self = other",
        "self.report = other",
        "setattr(self, 'report', other)",
        "self.__dict__['report'] = other",
        "vars(self)['report'] = other",
        "self.__setattr__('report', other)",
        "object.__setattr__(self, 'report', other)",
        "namespace = self.__dict__; namespace['report'] = other",
        "setter = self.__setattr__; setter('report', other)",
        "setter = object.__setattr__; setter(self, 'report', other)",
        "remove = self.__delattr__; remove('report')",
        "access = object.__getattribute__; access(self, '__dict__')['report'] = other",
    ],
)
async def test_a_reassigned_callback_or_receiver_keeps_the_original_results(bind: str) -> None:
    repo = _worker()
    repo.root["content"] = repo.root["content"].replace("schedule(", f"{bind}; schedule(")
    result = await _find(repo, _WORKER)
    assert "called_helpers" not in result.retrieval_work
    assert not repo.reads


def _callback() -> _Packets:
    repo = _Packets()
    repo.root = _row(
        "lib.queue::Queue::process",
        21,
        "  process(job: Job) {\n"
        "    this.prepare(job);\n"
        "    return unwrap<\n"
        "      Response\n"
        "    >(() => job.run());\n"
        "  }\n",
        "lib/queue.ts",
    )
    repo.defs = [
        repo.root,
        _row(
            "lib.queue::Queue::prepare",
            30,
            "  prepare(job: Job) {\n    log(job);\n  }\n",
            "lib/queue.ts",
        ),
        _row(
            "lib.tasks::unwrap",
            5,
            "export function unwrap<T>(job: () => T) {\n  return job();\n}\n",
            "lib/tasks.ts",
        ),
    ]
    repo.calls = [(0, 1, 22), (0, 2, 23)]
    repo.leaders = [repo.root, *repo.rows]
    return repo


_CALLBACK = "What does Queue.process return if my callback throws an exception?"


@pytest.mark.parametrize("reason", ["timeout", "page", "cost"])
@pytest.mark.parametrize("spelling", ["process", "process(job)"])
async def test_an_unavailable_group_cannot_let_the_outline_hide_the_named_method(
    monkeypatch: pytest.MonkeyPatch, reason: str, spelling: str
) -> None:
    monkeypatch.setattr(settings, "code_search_file_saturation", 1.0)
    repo = _callback()
    repo.root["content"] = repo.root["content"].replace(
        "this.prepare(job);", "this.prepare(job); " * 12
    )
    outline = {
        **_row(
            "lib.queue::Queue",
            19,
            "class Queue {\n" + "  next(): void;\n" * 13 + "}\n",
            "lib/queue.ts",
        ),
        "kind": "class_skeleton",
    }
    repo.leaders = [outline, repo.root, *repo.rows]
    query, top_k = _CALLBACK.replace("process", spelling), 5
    if reason == "timeout":
        repo.edges_for_symbols = AsyncMock(side_effect=TimeoutError())
    else:
        top_k = 2 if reason == "page" else 3
        helper = repo.defs[2]
        helper["content"] = helper["content"].replace(
            "return job();", "log(job); " * 18 + "return job();"
        )
    page = await _find(repo, query, top_k=top_k, bodies="auto", token_budget=0)
    assert [u.symbol for u in page.units][:2] == [outline["scope"], repo.root["scope"]]
    if reason != "timeout":
        assert page.pool[2].symbol == "lib.tasks::unwrap"
    cards, _ = budget_units(page.units, 0, bodies="none")
    cap = sum(map(estimate_unit_tokens, [cards[0], page.units[1], *cards[2:]]))
    assert budget_units(page.units, cap)[0][1].elided
    with degradations.scoped():
        short = await _find(repo, query, top_k=top_k, bodies="auto", token_budget=cap)
        assert degradations.keepable() is (reason != "timeout")
    assert short.units[1].body == page.units[1].body
    assert short.pool == page.pool
    assert short.tokens_returned <= cap


@pytest.mark.parametrize("modifier", ["", "async ", "public ", "private static async "])
async def test_direct_return_with_type_arguments_can_reach_another_file(modifier: str) -> None:
    repo = _callback()
    repo.root["content"] = repo.root["content"].replace("process(", modifier + "process(")
    result = await _find(repo, _CALLBACK)
    assert result.units[1].symbol == "lib.tasks::unwrap"
    assert result.units[1].path == "lib/tasks.ts" and "return job()" in result.units[1].body
    assert repo.reads == [repo.root["scope"]]


@pytest.mark.parametrize(
    "declaration", ["const unused = () => {", "function unused() {", "const unused = function() {"]
)
async def test_a_return_inside_a_nested_function_is_not_the_callers_return(
    declaration: str,
) -> None:
    repo = _callback()
    repo.root["content"] = (
        repo.root["content"].replace("this.prepare(job);", declaration).removesuffix("  }\n")
        + "    };\n    return 0;\n  }\n"
    )
    repo.root["end_line"] += 2
    repo.calls = [(0, 2, 23)]
    result = await _find(repo, _CALLBACK)
    assert result.units[1].symbol != "lib.tasks::unwrap"


@pytest.mark.parametrize(
    "register, expected",
    [
        ("this.onJob", True),
        ("other.onJob", False),
        ("const unused = () => this.onJob", False),
    ],
)
async def test_a_method_can_supply_its_callback_directly_to_the_receiver(
    register: str, expected: bool
) -> None:
    repo = _callback()
    repo.root["content"] = (
        repo.root["content"]
        .replace("this.prepare(job);", register + "((job: Job) => {")
        .removesuffix("  }\n")
        + "    }, false);\n    return this;\n  }\n"
    )
    repo.root["end_line"] += 2
    repo.calls = [(0, 2, 23)]
    result = await _find(repo, _CALLBACK)
    assert (result.units[1].symbol == "lib.tasks::unwrap") is expected


@pytest.mark.parametrize("count", [12, 13])
async def test_two_index_tiers_count_each_site_once(count: int) -> None:
    repo = _callback()
    original = repo.edges_for_symbols

    async def tagged(*args: Any, **kw: Any) -> list[dict[str, Any]]:
        rows = await original(*args, **kw)
        rows.extend(dict(rows[0], line=i + 35) for i in range(count - len(rows)))
        return (rows + [dict(r, tier="scip") for r in rows])[: kw["limit"]]

    repo.edges_for_symbols = tagged
    repo.scip_stale_paths = AsyncMock(return_value=set())
    with degradations.scoped():
        result = await _find(repo, _CALLBACK)
        assert degradations.keepable() is (count == 12)
    assert (result.units[1].symbol == "lib.tasks::unwrap") is (count == 12)
    assert repo.scip_stale_paths.await_count == int(count == 12)


@pytest.mark.parametrize(
    "change",
    [
        "Queue.prototype.process = newProcess;",
        "Queue.prototype['process'] = newProcess;",
        "Object.defineProperty(Queue.prototype, 'process', desc);",
        "Queue = Other;",
    ],
)
async def test_a_replaced_script_method_must_not_promote_its_helper(change: str) -> None:
    repo = _callback()
    repo.suffix = change
    result = await _find(repo, _CALLBACK)
    assert not result.retrieval_work.get("called_helpers")


async def test_the_last_read_must_have_room_for_an_oversize_prefix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _callback()
    source = repo.source
    limit = script_bindings._MAX_BYTES - 1024

    def large(path: str) -> bytes:
        return source(path).ljust(limit if path == repo.root["path"] else 18000)

    monkeypatch.setattr(repo, "source", large)
    result = await _find(repo, _CALLBACK)
    assert repo.blob_reads == [repo.root["path"]]
    assert not result.retrieval_work.get("called_helpers")


@pytest.mark.parametrize("confirmed", [True, False])
async def test_decorated_owner_and_helper_need_their_indexed_starts(confirmed: bool) -> None:
    repo = _worker()
    spans = await repo.symbol_spans_by_ids(
        "acme", "code-packets", [r["scope"] for r in repo.defs], source_only=True
    )
    for row in (repo.root, repo.defs[-1]):
        row["start_line"] -= 1
        row["content"] = "    @observe\n" + row["content"]
    by_id = {row["scope"]: row for row in spans}

    async def original(org, ns, ids, **kwargs):
        return [by_id[sid] for sid in ids]

    async def starts(org, ns, model, keys, **kwargs):
        assert all(line == by_id[sid]["start_line"] for _, sid, line in keys)
        return {k: k[2] - int(confirmed) for k in keys}

    repo.symbol_spans_by_ids = original
    repo.function_chunk_starts = starts
    result = await _find(repo, _WORKER)
    assert (result.units[1].symbol == repo.defs[-1]["scope"]) is confirmed


@pytest.mark.parametrize(
    "mode",
    [
        "low",
        "caller",
        "member",
        "branch",
        "cycle",
        "large",
        "missing",
        "file",
        "name",
        "range",
        "other",
        "mixed",
        "nested",
        "header",
        "duplicate",
    ],
)
async def test_unconfirmed_call_sites_do_not_supply_source(mode: str) -> None:
    repo = _worker() if mode == "nested" else _Packets()
    if mode == "low":
        original = repo.edges_for_symbols

        async def low(*a, **kw):
            rows = await original(*a, **kw)
            return [dict(r, confidence=0.6) for r in rows]

        repo.edges_for_symbols = low
    elif mode == "caller":
        repo.calls[0] = (0, 1, 1)
    elif mode == "member":
        repo.root["content"] = repo.root["content"].replace("offset()", "bytes.offset()")
    elif mode == "branch":
        repo.defs.append(
            _row("lib.alt::offset", 3, "function offset() {\n return 0;\n}\n", "lib/alt.ts")
        )
        repo.calls.append((0, 4, 2))
    elif mode == "cycle":
        repo.calls[-1] = (2, 0, 11)
    elif mode == "large":
        repo.defs[-1]["content"] = repo.defs[-1]["content"].replace(
            "!!flags.header", " " * 1550 + "true"
        )
    elif mode == "missing":
        repo.nested = [repo.defs[-1]]
    elif mode == "file":
        repo.defs[1]["path"] = "tests/examples/packet.ts"
    elif mode == "name":
        repo.defs[-1]["content"] = repo.defs[-1]["content"].replace("enabled", "disabled")
    elif mode == "range":
        repo.defs[-1]["end_line"] += 2
    elif mode == "other":
        repo.defs[1]["kind"] = "class_skeleton"
    elif mode == "mixed":
        repo.defs[1]["symbol_ids"] += ["another"]
    elif mode == "nested":
        repo.defs[-1]["scope"] = "lib.queue::Other::report"
    elif mode == "duplicate":
        repo.defs[-1]["chunk_id"] = repo.defs[1]["chunk_id"]
    elif mode == "header":
        repo.root["content"] = repo.root["content"].replace("trimPrefix", "other")
    result = await _find(repo, _WORKER if mode == "nested" else _QUERY)
    assert "called_helpers" not in result.retrieval_work
    assert not any(u.via == "connectivity" for u in result.pool)


@pytest.mark.parametrize(
    "opts",
    [
        {"path_prefix": "lib/"},
        {"scope": build_scope(path_globs=["lib/**"])},
        {"extra_terms": ["framing"]},
        {"user_recent_dirs": ["lib"]},
        {"exclude_unit_ids": ["skip"]},
        {"focus_paths": ["lib/"]},
        {"sort_by": "fan_in"},
        {"report": "How do I trim the payload?"},
        {"kind_prior": "structural"},
        {"legs": "lexical"},
        {"legs": "vector"},
        {"query": "Where is trimPrefix defined?"},
        {"query": "Which tests call trimPrefix on an empty payload?"},
        {"query": "Who calls trimPrefix?"},
    ],
)
async def test_other_requests_do_not_open_the_graph(opts: dict[str, Any]) -> None:
    repo = _Packets()
    await _find(repo, **opts)
    assert not repo.reads


async def test_research_reconstructs_one_pool_and_keeps_existing_provenance() -> None:
    repo = _Packets()
    repo.leaders.append(repo.defs[1])
    first = await _find(repo, top_k=2, token_budget=350)
    later = await _find(repo, top_k=5, page_offset=2)
    assert first.pool == later.pool
    assert [u.unit_id for u in first.units + later.units] == [u.unit_id for u in first.pool[:5]]
    assert len({u.unit_id for u in first.pool}) == len(first.pool)
    assert first.pool[1].symbol == repo.defs[1]["scope"]
    assert first.pool[1].via == "both" and first.pool[1].lexical_rank > 1
    assert first.tokens_returned <= 350


@pytest.mark.parametrize(
    "failure", ["moved", "read", "late", "stale", "revision", "cap", "compiler", "head", "span"]
)
async def test_skipped_reads_keep_the_ranking_out_of_the_memo(failure: str) -> None:
    repo = _Packets()
    if failure == "moved":
        initial = await repo.state_with_clock("acme", ["code-packets"])
        other = await repo.state_with_clock("acme", ["code-packets"])
        other[0]["code-packets"]["git_head"]["version"] += 1
        repo.state_with_clock = AsyncMock(side_effect=[initial, other])
    elif failure == "read":
        repo.edges_for_symbols = AsyncMock(side_effect=ConnectionError())
    elif failure == "late":
        repo.edges_for_symbols = AsyncMock(side_effect=TimeoutError())
    elif failure == "stale":
        repo.file_rows_for_paths = AsyncMock(
            return_value={_PATH: dict(indexed_commit="a" * 40, index_error="", loc=25)}
        )
    elif failure == "revision":
        repo.function_chunk_starts = AsyncMock(return_value={})
    elif failure == "span":
        repo.leaders.append(dict(repo.defs[1], start_line=40, end_line=43))
    elif failure == "cap":
        repo.calls *= 13
    elif failure == "head":
        repo.state_with_clock = AsyncMock(return_value=({}, 0))
    elif failure == "compiler":
        original = repo.edges_for_symbols

        async def compiler(*a, **kw):
            return [dict(r, tier="scip") for r in await original(*a, **kw)]

        repo.edges_for_symbols = compiler
        repo.scip_stale_paths = AsyncMock(return_value={_PATH})
    with degradations.scoped():
        result = await _find(repo)
        assert not degradations.keepable()
    assert len(result.units) == 5 and not any(u.via == "connectivity" for u in result.pool)
    assert result.units[0].symbol == repo.root["scope"]


async def test_a_refusal_during_an_optional_read_reaches_the_caller() -> None:
    repo = _Packets()
    repo.edges_for_symbols = AsyncMock(side_effect=PermissionError())
    with pytest.raises(PermissionError):
        await _find(repo)


@pytest.mark.parametrize(
    "parameter",
    [
        "offset: () => number",
        "offset = fallback",
        "{offset}: Config",
        "[offset]: Config",
        r"\u006fffset: () => number",
    ],
)
async def test_a_parameter_can_hide_a_same_file_declaration(parameter: str) -> None:
    repo = _Packets()
    repo.root["content"] = repo.root["content"].replace(
        "bytes: number[]", f"bytes: number[], {parameter}"
    )
    result = await _find(repo)
    assert not any(u.via == "connectivity" for u in result.pool)
    assert not repo.reads


async def test_a_helper_can_bind_its_own_parameter() -> None:
    repo = _Packets()
    repo.defs[1]["content"] = repo.defs[1]["content"].replace(
        "offset()", "offset(framed = fallback)"
    )
    result = await _find(repo)
    assert not any(u.via == "connectivity" for u in result.pool)


@pytest.mark.parametrize(
    "suffix",
    [
        "offset = special;",
        "function change() { offset = special; }\nchange();",
        "({offset} = replacements);",
        r"\u006fffset = special;",
        "function offset() { return 5; }",
        "function change() { framed = special; }",
        "trimPrefix = other;",
        "function change() { enabled = () => false; }",
    ],
)
async def test_a_rebound_module_helper_is_not_an_answer(suffix: str) -> None:
    repo = _Packets()
    repo.suffix = suffix
    result = await _find(repo)
    assert not any(u.via == "connectivity" for u in result.pool)
    assert not result.retrieval_work.get("called_helpers")


@pytest.mark.parametrize(
    "link",
    [
        "",
        "import {unwrap} from './other.js';",
        "const unwrap = other;",
        "import type {unwrap} from './tasks.js';",
        "import {type unwrap} from './tasks.js';",
        "import {read as unwrap} from './tasks.js';",
    ],
)
async def test_a_different_import_cannot_confirm_a_call(link: str) -> None:
    repo = _callback()
    repo.link = link
    result = await _find(repo, _CALLBACK)
    assert not any(u.via == "connectivity" for u in result.pool)


@pytest.mark.parametrize("reason", ["stale", "oversize", "mismatch", "invalid"])
async def test_verify_local_bytes_within_one_allowance(
    monkeypatch: pytest.MonkeyPatch, reason: str
) -> None:
    repo = _Packets()
    source = repo.source(_PATH)
    if reason == "stale":
        monkeypatch.setattr(repo, "source", lambda _: source)
        repo.defs[1]["content"] = repo.defs[1]["content"].replace("return 0;", "return 6;")
    elif reason == "oversize":
        repo.suffix = "/*" + "x" * script_bindings._MAX_BYTES + "*/"
    elif reason == "invalid":
        repo.suffix = "let = ("
    else:
        original = repo.file_rows_for_paths

        async def change(*args: Any) -> dict[str, Any]:
            rows = await original(*args)
            repo.suffix = "// moved"
            return rows

        monkeypatch.setattr(repo, "file_rows_for_paths", change)
    with degradations.scoped():
        result = await _find(repo)
        if reason in ("oversize", "mismatch"):
            assert not degradations.keepable()
    assert not any(u.via == "connectivity" for u in result.pool)


@pytest.mark.parametrize("case", ["both", "reversed", "conflict", "stale", "revision"])
async def test_agreement_on_a_call_site_keeps_the_compiler_freshness_check(case: str) -> None:
    repo = _Packets()
    original = repo.edges_for_symbols

    async def tagged(*args: Any, **kwargs: Any):
        rows = await original(*args, **kwargs)
        copy = [dict(r, tier="scip") for r in rows]
        if case == "conflict":
            copy[0]["to_symbol_id"] += "-another"
        if case == "revision":
            copy[0]["indexed_commit"] = "d" * 40
        return copy + rows if case == "reversed" else rows + copy

    repo.edges_for_symbols = tagged
    repo.scip_stale_paths = AsyncMock(return_value={_PATH} if case == "stale" else set())
    with degradations.scoped():
        result = await _find(repo)
        assert degradations.keepable() is (case not in ("stale", "revision"))
    assert result.retrieval_work.get("called_helpers", 0) == (
        3 if case in ("both", "reversed") else 0
    )


async def test_fanout_members_do_not_use_a_local_graph() -> None:
    repo = _Packets()
    token = FANOUT_MEMBER.set(True)
    try:
        await _find(repo)
    finally:
        FANOUT_MEMBER.reset(token)
    assert not repo.reads


async def test_no_time_left_for_a_walk_preserves_the_page_without_a_memo_entry() -> None:
    repo = _Packets()
    with degradations.scoped(), patch.object(graph, "walk_budget_ms", return_value=0):
        result = await _find(repo)
        assert not degradations.keepable()
    assert not repo.reads
    assert result.units == result.pool == result.pool[:5]


@pytest.mark.parametrize("elapsed,kept", [(0.26, True), (0.36, False)])
async def test_a_named_call_has_room_to_verify_its_source_but_cannot_overrun(
    elapsed: float, kept: bool
) -> None:
    repo = _Packets()
    read = repo.edges_for_symbols

    async def delayed(*args: Any, **kwargs: Any) -> Any:
        if not repo.reads:
            cast(ManualClock, graph.time).advance(elapsed)
        return await read(*args, **kwargs)

    repo.edges_for_symbols = delayed
    with degradations.scoped():
        out = await _find(repo)
        assert any(u.via == "connectivity" for u in out.units) is kept
        assert degradations.keepable() is kept


def test_the_call_path_leaves_time_to_serve_the_page() -> None:
    assert graph.walk_budget_ms(180, metric="called_helpers") == 130
    assert graph.walk_budget_ms(45, metric="called_helpers") == 0
    assert graph.walk_budget_ms(None, metric="called_helpers") == 350
    assert graph.walk_budget_ms(None, metric="connectivity") == 150


@pytest.mark.parametrize(
    "statement", ["return offset < range;", "return bytes.offset();", "if (offset()) return bytes;"]
)
async def test_a_comparison_member_or_guard_alone_cannot_start_a_walk(statement: str) -> None:
    repo = _Packets()
    repo.root["content"] = repo.root["content"].replace(
        "return bytes.slice(offset() + 1);", statement
    )
    await _find(repo)
    assert not repo.reads


@pytest.mark.parametrize(
    "original, replacement",
    [
        ("def deliver():", "def deliver(self=other):"),
        ("await self.prepare", "global self; await self.prepare"),
        ("schedule(deliver())", "def unused(): schedule(deliver())"),
        ("schedule(deliver())", "unused = lambda: schedule(deliver())"),
    ],
)
async def test_the_receiver_and_call_must_belong_to_the_enclosing_method(
    original: str, replacement: str
) -> None:
    repo = _worker()
    repo.root["content"] = repo.root["content"].replace(original, replacement)
    repo.suffix = "self = OtherQueue()\n"
    result = await _find(repo, _WORKER)
    assert not result.retrieval_work.get("called_helpers")
    assert not repo.reads


async def test_graph_reads_stats_only_for_newly_loaded_units() -> None:
    repo = _Packets()
    repo.leaders.extend(repo.defs[1:3])
    stats = AsyncMock(return_value={repo.defs[3]["scope"]: {"fan_in_nontest": 9}})
    repo.symbol_stats = stats
    result = await _find(repo)
    assert result.units[3].fan_in == 9
    stats.assert_awaited_with("acme", "code-packets", [repo.defs[3]["scope"]])
