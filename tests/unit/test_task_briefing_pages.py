"""`code.context_pack` with a `task`, cut by a reply budget: the cut parks the hits of the
search the briefing was built around (`task_hits`, the transport's `PINNERS`), and every
replay of the cut sends their `page` and builds the briefing again from them with no
search. A hit the index no longer holds by its key is left out, the lessons follow the
text, and an unknown or expired page answers an empty briefing that says so."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import pytest

from server.code.api.models_context import CodeContextPackInput, CodeContextPackOutput
from server.code.app import context as hc
from server.code.app import result_lessons, task_hits
from server.code.app.index import task_pack as tp
from server.code.app.search import handler as hs
from server.core.read_envelope import ReplyBudget, bind_budget
from server.memory.app import path_lessons
from server.memory.app import search_pages as sp
from server.memory.app.loom_search import handler as search_handler
from server.observability import degradations
from server.operations.registry import OPERATIONS_BY_NAME
from server.settings import settings
from server.transport.reply_budget import HTTP_MEASURE, PINNERS, fit_answer
from tests.unit._search_pages_fakes import PageStore

ORG, NS = "acme", "acme-code"
TASK = "add a ledger export"
# A budget that cuts the briefing into several pages.
BUDGET = 650
OP = OPERATIONS_BY_NAME["code.context_pack"]


def _chunk(n: int) -> dict[str, Any]:
    return {
        "unit_id": f"chunk-{n}",
        "path": f"src/ledger_{n}.py",
        "start_line": n * 10 + 1,
        "end_line": n * 10 + 9,
        "symbol": f"src.ledger_{n}::export",
        "kind": "function",
        "score": 0.9 - n / 100,
        "body": "",
    }


SYMBOL = {
    "unit_id": "sym-1",
    "path": "src/exporter.py",
    "start_line": 3,
    "end_line": 40,
    "symbol": "src.exporter::Exporter",
    "kind": "symbol",
}
HITS = [_chunk(n) for n in range(8)] + [SYMBOL]
LESSONS = [
    {
        "path": f"src/ledger_{n}.py",
        "memory_key": f"ledger-rounding-{n}",
        "namespace": "acme-team",
        "excerpt": f"ledger_{n} rounds each entry to the cent before it sums them.",
        "code_state": "current",
    }
    for n in range(4)
]


class _Repo:
    """The code index: the chunks and symbols it holds now, by (path, unit id)."""

    def __init__(self) -> None:
        self.held = {(hit["path"], hit["unit_id"]) for hit in HITS}
        self.models: list[str] = []

    async def chunks_by_keys(
        self, org: str, ns: str, model: str, keys: list[tuple[str, str]]
    ) -> list[dict[str, Any]]:
        assert (org, ns) == (ORG, NS)
        self.models.append(model)
        return [{"path": p, "chunk_id": c} for p, c in keys if (p, c) in self.held]

    async def symbol_spans_by_ids(
        self, org: str, ns: str, ids: list[str], *, collapse: bool = True
    ) -> list[dict[str, Any]]:
        assert (org, ns, collapse) == (ORG, NS, False)
        return [{"path": p, "symbol_id": i} for p, i in self.held if i in ids]


class _Lessons:
    """The memories about the files a briefing names: `rows`, served to every call, and the
    files each call read them for."""

    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []
        self.read_for: list[list[str]] = []

    async def __call__(self, input: Any, paths: Any, started: float, **_: Any) -> Any:
        self.read_for.append(list(paths))
        return path_lessons.Lessons([dict(row) for row in self.rows])


@pytest.fixture
def lessons(monkeypatch: pytest.MonkeyPatch) -> _Lessons:
    found = _Lessons()
    monkeypatch.setattr(result_lessons, "lessons_for", found)
    return found


@pytest.fixture
def index(monkeypatch: pytest.MonkeyPatch, lessons: _Lessons) -> _Repo:
    repo = _Repo()
    monkeypatch.setattr(settings, "code_intel_enabled", True)
    monkeypatch.setattr(settings, "code_org", ORG)
    monkeypatch.setattr(settings, "code_namespace", NS)
    monkeypatch.setattr(hc, "CodeRepo", lambda: repo)
    monkeypatch.setattr(hc, "schedule_code_trace", lambda **_: None)
    monkeypatch.setattr(hs, "_embedding_model_name", lambda: "m")

    async def build(repo, org, ns, *, task, hits, token_budget, exclude_pr=0):
        lines = [f"# Task briefing: {task}"]
        lines += [f"- {h['path']}:{h['start_line']}-{h['end_line']} `{h['symbol']}`" for h in hits]
        lead = " — a lead from the index, to verify before relying on it"
        return "\n".join(line + lead for line in lines), [h["path"] for h in hits]

    monkeypatch.setattr(tp, "build_task_pack", build)
    return repo


@pytest.fixture
def traced(monkeypatch: pytest.MonkeyPatch, index: _Repo) -> list[str]:
    """The route of each code trace the handler stores."""
    routes: list[str] = []
    monkeypatch.setattr(hc, "schedule_code_trace", lambda **row: routes.append(row["route"]))
    return routes


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> PageStore:
    pages = PageStore()
    monkeypatch.setattr(task_hits, "get_client", lambda: pages)
    return pages


def _searching(monkeypatch: pytest.MonkeyPatch, hits: list[dict[str, Any]]) -> list[str]:
    """`code.search` finds `hits` for every call; returns the queries it was asked."""
    asked: list[str] = []

    class _Found:
        results = hits

    async def search(inp: Any) -> Any:
        asked.append(inp.query)
        return _Found()

    monkeypatch.setattr(hs, "handle_code_search", search)
    return asked


async def _answer(arguments: dict[str, Any], chars: int | None) -> dict[str, Any]:
    """The reply of the op's handler, lessons included, to `arguments` under a budget of
    `chars`, fitted as the transport fits it."""
    inp = CodeContextPackInput.model_validate(arguments)
    out = await OP.handler(inp)
    payload = out.model_dump(mode="json")
    with bind_budget(ReplyBudget(chars, "call") if chars else ReplyBudget()):
        fitted = await fit_answer(OP, out, payload, input_obj=inp, auth=None, measure=HTTP_MEASURE)
    return fitted.payload


async def _walk(chars: int, between: Callable[[], None] = lambda: None) -> list[dict[str, Any]]:
    """Every page of the task's briefing under `chars`, following each `cut.next` as given;
    `between` runs after the first page."""
    pages: list[dict[str, Any]] = []
    arguments: dict[str, Any] = {"task": TASK, "reply_chars": chars}
    for _ in range(40):
        page = await _answer(arguments, chars)
        assert HTTP_MEASURE.whole(page) <= chars
        pages.append(page)
        next_call = (page.get("cut") or {}).get("next")
        if next_call is None:
            return pages
        assert next_call["op"] == "code.context_pack"
        arguments = dict(next_call["arguments"])
        if len(pages) == 1:
            between()
    raise AssertionError("the walk did not end")


async def test_a_cut_briefing_parks_its_hits_and_each_replay_builds_it_with_no_search(
    monkeypatch: pytest.MonkeyPatch, index: _Repo, store: PageStore, traced: list[str]
) -> None:
    asked = _searching(monkeypatch, HITS)
    full = await _answer({"task": TASK}, None)
    assert full["source"] == "task" and "cut" not in full

    def no_search() -> None:
        async def refused(inp: Any) -> Any:
            raise AssertionError("a replay runs no search")

        monkeypatch.setattr(hs, "handle_code_search", refused)

    pages = await _walk(BUDGET, between=no_search)
    assert len(pages) >= 3 and asked == [TASK, TASK]
    assert "".join(page["context"] for page in pages) == full["context"]
    assert not any(page.get("set_changed") for page in pages)
    # One page holds the hits, which every replay names; it keeps what a briefing reads.
    handles = {page["cut"]["next"]["arguments"]["page"] for page in pages[:-1]}
    assert len(handles) == 1 and len(store.inserts) == 1
    parked = json.loads(store.inserts[0][1][0]["content"])
    assert (parked["v"], parked["op"], parked["model"]) == (5, "code.context_pack", "m")
    assert parked["hits"] == [{k: hit[k] for k in task_hits.KEPT} for hit in HITS]
    row = store.inserts[0][1][0]
    assert (row["org"], row["namespace"]) == (ORG, NS)
    assert set(index.models) == {"m"}
    # A replay is traced apart from the calls that searched.
    assert traced == ["pack_task"] * 2 + ["pack_task_page"] * (len(pages) - 1)


async def test_a_cut_briefing_serves_its_text_then_its_lessons_each_once(
    monkeypatch: pytest.MonkeyPatch, index: _Repo, store: PageStore, lessons: _Lessons
) -> None:
    _searching(monkeypatch, HITS)
    lessons.rows = LESSONS
    full = await _answer({"task": TASK}, None)
    assert [row["memory_key"] for row in full["lessons"]] == [r["memory_key"] for r in LESSONS]
    pages = await _walk(BUDGET)
    assert "".join(page["context"] for page in pages) == full["context"]
    assert [row for page in pages for row in page["lessons"]] == full["lessons"]
    # The text first: no page after the first that serves a lesson serves any text.
    first = next(n for n, page in enumerate(pages) if page["lessons"])
    assert first > 0 and not any(page["context"] for page in pages[first + 1 :])
    assert not any(page.get("set_changed") for page in pages)
    # Each replay reads the lessons again, for the files of the same briefing.
    assert len(lessons.read_for) == len(pages) + 1
    assert all(paths == lessons.read_for[0] for paths in lessons.read_for)


async def test_a_hit_the_index_no_longer_holds_by_its_key_is_left_out_and_the_page_says_so(
    monkeypatch: pytest.MonkeyPatch, index: _Repo, store: PageStore
) -> None:
    _searching(monkeypatch, HITS)

    def unheld() -> None:
        index.held -= {(HITS[-2]["path"], HITS[-2]["unit_id"]), (SYMBOL["path"], "sym-1")}

    pages = await _walk(BUDGET, between=unheld)
    assert pages[1].get("set_changed") is True
    served = "".join(page["context"] for page in pages)
    assert HITS[-2]["path"] not in served[len(pages[0]["context"]) :]
    assert SYMBOL["path"] not in served[len(pages[0]["context"]) :]


async def test_read_hits_keeps_the_hits_the_index_holds_in_parked_order(
    index: _Repo, store: PageStore
) -> None:
    searched = task_hits.Searched(ORG, NS, HITS)
    handle = await task_hits.park_hits(searched, CodeContextPackInput(task=TASK))
    index.held.discard((HITS[0]["path"], HITS[0]["unit_id"]))
    # A symbol is held where it was found: one defined at another path now is left out.
    index.held -= {(SYMBOL["path"], "sym-1")}
    index.held.add(("src/moved.py", "sym-1"))
    read = await task_hits.read_hits(index, ORG, NS, handle)  # type: ignore[arg-type]
    assert read is not None
    assert [hit["unit_id"] for hit in read] == [hit["unit_id"] for hit in HITS[1:-1]]
    assert read[0] == {k: HITS[1][k] for k in task_hits.KEPT}


async def test_an_unknown_or_expired_page_answers_an_empty_briefing_with_no_search(
    monkeypatch: pytest.MonkeyPatch, index: _Repo, store: PageStore, traced: list[str]
) -> None:
    asked = _searching(monkeypatch, HITS)
    degradations.begin()
    out = await hc.handle_code_context_pack(
        CodeContextPackInput(task=TASK, page="page/0123456789abcdef0123@0")
    )
    assert (out.context, out.source, out._searched) == ("", "task", None)
    assert asked == []
    assert degradations.current() == [f"code.context_pack: page_expired ({sp.PAGE_EXPIRED_REASON})"]
    assert traced == ["pack_page_expired"]


async def test_a_briefing_reads_its_own_pages_alone_and_no_search_reads_one(
    index: _Repo, store: PageStore
) -> None:
    """Each answers the other's handle as an unknown page: a briefing reads no memory page,
    `memory.search` reads version 2 pages alone and `search.query` none of this version."""
    briefing = await task_hits.park_hits(
        task_hits.Searched(ORG, NS, HITS), CodeContextPackInput(task=TASK)
    )
    owner = {**sp.page_owner(CodeContextPackInput()), "org": ORG, "namespace": NS}
    content = sp.encode_page(
        query=TASK,
        top_k=1,
        candidates_total=1,
        tail=[],
        namespaces_searched=[NS],
        namespaces_skipped=[],
        reply_cut=True,
        op="decision.precedents",
    )
    memory = sp.make_handle(await sp.store_page(store, **owner, content=content), 0)
    assert await task_hits.read_hits(index, ORG, NS, memory) is None  # type: ignore[arg-type]
    assert await sp.read_parked(store, ORG, NS, briefing) is None
    assert task_hits.PAGE_VERSION not in search_handler._PAGE_VERSIONS


async def test_a_task_whose_search_found_nothing_parks_no_hit_and_its_replay_serves_the_map(
    monkeypatch: pytest.MonkeyPatch, index: _Repo, store: PageStore, traced: list[str]
) -> None:
    asked = _searching(monkeypatch, [])

    async def render_map(repo, org, ns, prefix, budget):
        return hc._MapArtifact("# Repo map\n" + "- **src/** (included by 3)\n" * 40, "c")

    async def docs(org, ns, text, budget):
        return text

    monkeypatch.setattr(hc, "_render_map", render_map)
    monkeypatch.setattr(hc, "_with_repo_docs", docs)
    first = await hc.handle_code_context_pack(CodeContextPackInput(task=TASK))
    assert first.source == "orientation" and first._searched == task_hits.Searched(ORG, NS, [])
    pin = PINNERS["code.context_pack"](first, None, CodeContextPackInput(task=TASK))
    handle = (await pin())["page"]
    assert json.loads(store.inserts[0][1][0]["content"])["hits"] == []
    replay = await hc.handle_code_context_pack(CodeContextPackInput(task=TASK, page=handle))
    assert replay.source == "orientation" and replay.context == first.context
    assert asked == [TASK] and traced == ["pack_orientation", "pack_orientation_page"]


@pytest.mark.parametrize(
    "arguments",
    [
        {"pr_number": 7},
        {},
        {"task": TASK, "page": "page/0123456789abcdef0123@0"},
    ],
    ids=["a PR's pack", "the map", "a page"],
)
async def test_an_answer_whose_call_ran_no_search_pins_nothing(
    monkeypatch: pytest.MonkeyPatch,
    index: _Repo,
    store: PageStore,
    arguments: dict[str, Any],
) -> None:
    async def pack(org: str, ns: str, pr: int) -> dict[str, Any]:
        return {"pack": "# PR 7 pack", "merge_commit_sha": "abc"}

    async def render_map(repo, org, ns, prefix, budget):
        return hc._MapArtifact(text="# Repo map", commit_sha="c")

    async def docs(org, ns, text, budget):
        return text

    monkeypatch.setattr(index, "context_pack", pack, raising=False)
    monkeypatch.setattr(hc, "_render_map", render_map)
    monkeypatch.setattr(hc, "_with_repo_docs", docs)
    asked = _searching(monkeypatch, HITS)
    inp = CodeContextPackInput.model_validate(arguments)
    out: CodeContextPackOutput = await hc.handle_code_context_pack(inp)
    assert out._searched is None and asked == []
    assert await PINNERS["code.context_pack"](out, None, inp)() == {}
    assert store.inserts == []
