"""The next page is a point read of what was ranked: the
cursor round-trips and rejects tampering, an expired cursor falls back to
a disclosed re-search, the seen-set prunes the fused list before
diversification, and a continuation page never touches the embedder."""

from __future__ import annotations

import asyncio
import time
import uuid
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.code.api.models_grep import CodeGrepInput
from server.code.api.models_search import CodeSearchInput
from server.code.app import grep
from server.code.app import search_cursor as paging
from server.code.app.search import handler as h
from server.code.app.search import shared
from server.code.domain.search_scope import SearchScope
from server.code.domain.units import CodeUnit
from server.core.errors import ValidationError
from server.settings import settings
from tests.unit.clock_fake import ManualClock


@pytest.fixture(autouse=True)
def _intel_on(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(settings, "code_intel_enabled", True)
    monkeypatch.setattr(settings, "code_org", "o")
    monkeypatch.setattr(settings, "code_namespace", "n")
    monkeypatch.setattr(settings, "code_trace_log_enabled", False)
    monkeypatch.setattr(settings, "code_risk_annotations", False)
    monkeypatch.setattr(settings, "code_search_cursor_enabled", True)


def _inp(**kw: Any) -> CodeSearchInput:
    base: dict[str, Any] = dict(query="how are background merges scheduled", top_k=2)
    base.update(kw)
    return CodeSearchInput(**base)


def _ph(inp: CodeSearchInput) -> str:
    return paging.params_hash(inp, rerank="", embedding_model="m")


# ---- cursor encoding -------------------------------------------------------


def test_cursor_round_trips_and_binds_kind_and_params() -> None:
    inp = _inp()
    c = paging.encode(kind="s", run_id="r1", offset=5, params=_ph(inp), indexed_commit="a" * 40)
    f = paging.decode(c, kind="s", params=_ph(inp))
    assert (f["r"], f["o"], f["c"]) == ("r1", 5, "a" * 12)
    assert not paging.expired(f)
    with pytest.raises(paging.CursorError):
        paging.decode(c, kind="g", params=_ph(inp))  # another operation
    with pytest.raises(paging.CursorError):
        paging.decode(c, kind="s", params=_ph(_inp(query="something else")))
    # page size and body fill are not ranking: the same cursor serves them
    assert _ph(_inp(top_k=10, token_budget=8000, bodies="none")) == _ph(inp)
    assert _ph(_inp(path_prefix="src/")) != _ph(inp)
    assert paging.params_hash(inp, rerank="builtin:openai", embedding_model="m") != _ph(inp)


def test_tampered_cursor_is_rejected() -> None:
    import base64
    import json

    inp = _inp()
    c = paging.encode(kind="s", run_id="r1", offset=5, params=_ph(inp), indexed_commit="")
    raw = json.loads(base64.urlsafe_b64decode(c + "=" * (-len(c) % 4)))
    raw["o"] = 50  # move the offset without re-signing
    forged = base64.urlsafe_b64encode(json.dumps(raw).encode()).decode().rstrip("=")
    with pytest.raises(paging.CursorError, match="checksum"):
        paging.decode(forged, kind="s", params=_ph(inp))
    with pytest.raises(paging.CursorError):
        paging.decode("not-a-cursor", kind="s", params=_ph(inp))


def test_cursors_are_signed_with_the_root_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every process holds the root secret, so a cursor one issues decodes on
    another whatever key signs tokens; a changed root secret retires it."""
    from datetime import datetime

    from server.auth import keyring

    inp = _inp()

    def _cursor() -> str:
        return paging.encode(kind="s", run_id="r1", offset=5, params=_ph(inp), indexed_commit="")

    monkeypatch.setattr(settings, "jwt_secret", "root-secret")
    issued = _cursor()
    monkeypatch.setattr(
        keyring,
        "_view",
        keyring._View(
            loaded=True, keys={"k2": keyring.SigningKey("k2", "HS256", "new-key", "", datetime.min)}
        ),
    )
    for cursor in (issued, _cursor()):
        assert paging.decode(cursor, kind="s", params=_ph(inp))["o"] == 5
    monkeypatch.setattr(settings, "jwt_secret", "another-root-secret")
    with pytest.raises(paging.CursorError, match="checksum"):
        paging.decode(issued, kind="s", params=_ph(inp))


def test_expiry_is_anchored_at_issue_time(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "code_search_memo_ttl_s", 60)
    f = {"t": int(time.time()) - 120}
    assert paging.expired(f)
    assert not paging.expired({"t": int(time.time())})


# ---- paging over a pool ----------------------------------------------------


def _pool(n: int) -> list[dict[str, Any]]:
    return [{"id": f"c{i}", "path": f"src/f{i}.cpp", "score": 1.0 - i / 100} for i in range(n)]


def test_take_page_skips_excluded_and_keeps_pool_positions() -> None:
    entries, nxt, more = paging.take_page(_pool(10), offset=2, size=3, exclude={"c3"})
    assert [e["id"] for e in entries] == ["c2", "c4", "c5"]
    assert nxt == 6 and more
    entries, nxt, more = paging.take_page(_pool(10), offset=8, size=5, exclude=set())
    assert [e["id"] for e in entries] == ["c8", "c9"] and nxt == 10 and not more


def test_rebuild_drops_units_whose_chunk_is_gone() -> None:
    entries = _pool(3)
    rows = [
        {
            "chunk_id": "c0",
            "path": "src/f0.cpp",
            "content": "int a;",
            "start_line": 1,
            "end_line": 2,
            "scope": "a",
            "kind": "function",
        },
        {
            "chunk_id": "c2",
            "path": "src/f2.cpp",
            "content": "int c;",
            "start_line": 5,
            "end_line": 6,
            "scope": "",
            "kind": "other",
        },
    ]
    units = paging.rebuild_units(entries, rows)
    assert [u.unit_id for u in units] == ["c0", "c2"]
    assert units[0].score == 1.0 and units[0].body == "int a;" and units[1].symbol == ""


def test_disclose_marks_drift_and_fallback() -> None:
    d = paging.disclose({"commit": "b" * 40}, page_commit="a" * 40, offset=5, fallback="")
    assert d["page_stale"] is True and d["page_offset"] == 5 and "page_fallback" not in d
    d = paging.disclose({"commit": "a" * 40}, page_commit="a" * 40, offset=0, fallback="expired")
    assert d["page_stale"] is False and d["page_fallback"] == "expired"


# ---- exclude_unit_ids in the search service -------------------------------


def test_exclude_filters_before_diversify() -> None:
    from server.code.app.search.window import _exclude

    units = [CodeUnit(unit_id=f"c{i}", path="p", score=1.0) for i in range(5)]
    work: dict[str, int] = {}
    kept = _exclude(units, ["c1", "c3", "zzz"], work)
    assert [u.unit_id for u in kept] == ["c0", "c2", "c4"]
    assert work["excluded_units"] == 2


# ---- handler: page 2 is a point read with zero embeddings ------------------


class _Repo:
    def __init__(self) -> None:
        self.key_reads: list[list[tuple[str, str]]] = []

    async def chunks_by_keys(self, org, ns, model, keys):
        self.key_reads.append(list(keys))
        return [
            {
                "chunk_id": cid,
                "path": path,
                "content": f"body of {cid}",
                "start_line": 1,
                "end_line": 3,
                "scope": f"fn_{cid}",
                "kind": "function",
            }
            for path, cid in keys
        ]

    async def all_state(self, org, ns):
        return {}


class _Embedder:
    model_name = "m"
    calls = 0

    async def embed(self, text):
        _Embedder.calls += 1
        return [0.0]


def _payload(n: int) -> dict[str, Any]:
    return {
        "v": 1,
        "kind": "s",
        "query": "q",
        "route": "hybrid",
        "model": "m",
        "params": "x",
        "served": 2,
        "pool": _pool(n),
        "calib": {
            "retrieval_risk": "medium",
            "retrieval_confidence": 0.7,
            "route_agreement": 0.5,
            "calibration_explanation": "e",
            "top_similarity": 0.61,
            "score_explanation": "rrf",
        },
    }


def _drive(monkeypatch: pytest.MonkeyPatch, inp: CodeSearchInput, row: dict[str, Any] | None):
    repo = _Repo()
    monkeypatch.setattr(h, "CodeRepo", lambda: repo)
    monkeypatch.setattr(h, "_embedding_model_name", lambda: "m")

    async def _as_of(repo_, org, ns):
        return {"commit": "b" * 40}

    async def _get_pool(org, ns, key):
        _get_pool.keys.append((org, ns, key))  # type: ignore[attr-defined]
        return row

    _get_pool.keys = []  # type: ignore[attr-defined]
    monkeypatch.setattr(h, "index_as_of", _as_of)
    monkeypatch.setattr("server.code.app.common.index_as_of", _as_of)
    monkeypatch.setattr(paging, "get_pool", _get_pool)

    async def _no_search(*a, **k):
        raise AssertionError("a continuation page must not run the legs")

    import server.code.app.search as svc

    monkeypatch.setattr(svc, "search", _no_search)
    from server.embedding import embedder as emb

    monkeypatch.setattr(emb, "get_embedder", lambda: _Embedder())
    _Embedder.calls = 0
    return repo, _get_pool


def _fixture_pool_id(inp: CodeSearchInput, run_id: str) -> str:
    return f"{run_id}.{paging.search_scope_digest(shared._scope_of(inp))}"


def _fixture_search_cursor(
    inp: CodeSearchInput, *, offset: int, run_id: str = "run1", commit: str = ""
) -> str:
    return paging.encode(
        kind="s",
        run_id=_fixture_pool_id(inp, run_id),
        offset=offset,
        params=_ph(inp),
        indexed_commit=commit,
    )


def test_page_two_is_a_point_read_with_zero_embedding_calls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    inp = _inp(top_k=2, exclude_unit_ids=["c3"])
    ph = paging.params_hash(inp, rerank="", embedding_model="m")
    cursor = _fixture_search_cursor(inp, offset=2, commit="a" * 40)
    row = {"payload": _payload(6), "indexed_commit": "a" * 40, "created_at": None}
    repo, get_pool = _drive(monkeypatch, inp.model_copy(update={"cursor": cursor}), row)

    out = asyncio.run(h.handle_code_search(inp.model_copy(update={"cursor": cursor})))

    assert get_pool.keys == [("o", "n", paging.pool_key("s", _fixture_pool_id(inp, "run1")))]
    assert repo.key_reads == [[("src/f2.cpp", "c2"), ("src/f4.cpp", "c4")]]  # by full key
    assert [u.unit_id for u in out.results] == ["c2", "c4"]
    assert out.results[0].body == "body of c2" and out.results[0].score == 0.98
    assert out.route == "hybrid+page" and out.retrieval_risk == "medium"
    assert out.retrieval_work["embedding_calls"] == 0 and _Embedder.calls == 0
    assert out.as_of["page_offset"] == 2 and out.as_of["page_stale"] is True
    assert out.as_of["page_commit"] == "a" * 40
    assert out.has_more and out.next_cursor
    nxt = paging.decode(out.next_cursor, kind="s", params=ph)
    assert nxt["o"] == 5 and nxt["r"] == _fixture_pool_id(inp, "run1")


def test_delivery_page_expires_with_its_head(monkeypatch: pytest.MonkeyPatch) -> None:
    hint = dict(path="src/f2.cpp", start_line=1, end_line=3, commit="a" * 40, blob_sha="b" * 40)
    inp = _inp(delivered_ranges=[hint])
    cursor = _fixture_search_cursor(inp, offset=2, commit=hint["commit"])
    payload = dict(_payload(6), delivery_head=hint["commit"])
    repo, _ = _drive(monkeypatch, inp, {"payload": payload, "indexed_commit": hint["commit"]})
    current = "c" * 40

    async def head(org: str, ns: str, key: str) -> str:
        assert (org, ns, key) == ("o", "n", "git_head")
        return current

    monkeypatch.setattr(repo, "get_state", head, raising=False)
    request = inp.model_copy(update={"cursor": cursor})
    with pytest.raises(ValidationError, match="visible code changed"):
        asyncio.run(h.handle_code_search(request))
    assert repo.key_reads == []
    current = "a" * 40
    page = asyncio.run(h.handle_code_search(request))
    assert [u.unit_id for u in page.results] == ["c2", "c3"]


def test_a_pool_row_without_notes_serves_its_page_whole(monkeypatch: pytest.MonkeyPatch) -> None:
    """A pool row a previous build parked has no `degraded` key: its page is served and
    names no note."""
    from server.observability import degradations

    inp = _inp(top_k=2)
    cursor = _fixture_search_cursor(inp, offset=2)
    payload = _payload(6)
    assert "degraded" not in payload
    _drive(monkeypatch, inp, {"payload": payload, "indexed_commit": "", "created_at": None})
    degradations.begin()
    out = asyncio.run(h.handle_code_search(inp.model_copy(update={"cursor": cursor})))
    assert [u.unit_id for u in out.results] == ["c2", "c3"]
    assert degradations.current() == []


def test_last_page_has_no_cursor(monkeypatch: pytest.MonkeyPatch) -> None:
    inp = _inp(top_k=5)
    cursor = _fixture_search_cursor(inp, offset=4)
    row = {"payload": _payload(6), "indexed_commit": "", "created_at": None}
    _drive(monkeypatch, inp, row)
    out = asyncio.run(h.handle_code_search(inp.model_copy(update={"cursor": cursor})))
    assert [u.unit_id for u in out.results] == ["c4", "c5"]
    assert not out.has_more and out.next_cursor == "" and "page_stale" not in out.as_of


@pytest.mark.parametrize("length", [6, 8])
async def test_a_budget_cut_resumes_at_the_first_unserved_live_card(
    monkeypatch: pytest.MonkeyPatch, length: int
) -> None:
    inp = _inp(top_k=3, bodies="none", token_budget=100, exclude_unit_ids=["c2"])
    row = {"payload": _payload(length), "indexed_commit": ""}
    repo, _ = _drive(monkeypatch, inp, row)
    read = repo.chunks_by_keys

    async def live(*args):
        return [r for r in await read(*args) if r["chunk_id"] != "c4"]

    monkeypatch.setattr(repo, "chunks_by_keys", live)
    page = await h.handle_code_search(
        inp.model_copy(update={"cursor": _fixture_search_cursor(inp, offset=2)})
    )
    assert [u.unit_id for u in page.results] == ["c3"]
    assert page._pool.at == [3] and page.retrieval_work["excluded_units"] == 1
    assert page.has_more and paging.decode(page.next_cursor, kind="s", params=_ph(inp))["o"] == 5
    last = await h.handle_code_search(
        inp.model_copy(update={"cursor": page.next_cursor, "token_budget": 0})
    )
    assert [u.unit_id for u in last.results] == [f"c{i}" for i in range(5, length)]
    assert not last.has_more


@pytest.mark.parametrize("offset", [2, 3])
async def test_an_optional_declaration_does_not_displace_a_card(
    monkeypatch: pytest.MonkeyPatch, offset: int
) -> None:
    from server.code.app.search.ranked_calls import place_ranked_calls
    from server.code.domain.units import estimate_unit_tokens
    from tests.unit.test_code_python_configuration import _QUERY, _cursor_pool, _example

    source, st, rows, hidden = _example()
    order = await place_ranked_calls(source, "acme", "code-packets", st, rows, _QUERY, hidden)
    pool = _cursor_pool(st, order, monkeypatch, served=offset)
    inp = _inp(query=_QUERY, top_k=4 - offset, bodies="none", token_budget=0)
    cursor = _fixture_search_cursor(inp, offset=offset)
    repo, _ = _drive(
        monkeypatch, inp, {"payload": dict(_payload(5), pool=pool), "indexed_commit": ""}
    )
    chunks = [
        dict(
            chunk_id=u.unit_id,
            path=u.path,
            scope=u.symbol,
            kind=u.kind,
            content=u.body,
            start_line=u.start_line,
            end_line=u.end_line,
        )
        for u in [*order[offset:4], *hidden]
    ]
    monkeypatch.setattr(repo, "chunks_by_keys", AsyncMock(return_value=chunks))
    full = await h.handle_code_search(inp.model_copy(update={"cursor": cursor}))
    assert "strict=False" in full.results[-1].signature
    plain = [u.model_copy(update={"signature": ""}) for u in full.results]
    budget = sum(map(estimate_unit_tokens, plain))
    page = await h.handle_code_search(
        inp.model_copy(update={"cursor": cursor, "token_budget": budget})
    )
    assert page.results == plain and page.tokens_returned == budget
    assert paging.decode(page.next_cursor, kind="s", params=_ph(inp))["o"] == 4
    empty = await h.handle_code_search(inp.model_copy(update={"cursor": cursor, "token_budget": 1}))
    assert not empty.results and empty.next_cursor == page.next_cursor


@pytest.mark.parametrize("budget,top_k", [(300, 5), (500, 10)])
@pytest.mark.parametrize("use_default", [False, True])
def test_small_page_budget_keeps_results_before_optional_annotations(
    monkeypatch: pytest.MonkeyPatch, budget: int, top_k: int, use_default: bool
) -> None:
    monkeypatch.setattr(settings, "code_risk_annotations", True)
    monkeypatch.setattr(settings, "code_search_token_budget", budget if use_default else 0)
    inp = _inp(top_k=top_k, token_budget=None if use_default else budget)
    cursor = _fixture_search_cursor(inp, offset=1)
    row = {"payload": _payload(12), "indexed_commit": "", "created_at": None}
    _drive(monkeypatch, inp, row)
    out = asyncio.run(h.handle_code_search(inp.model_copy(update={"cursor": cursor})))
    assert out.results and not out.abstain
    assert out.tokens_returned <= budget


@pytest.mark.parametrize("default", [0, 2400])
def test_page_plan_uses_the_deployment_budget_and_honours_the_request(
    monkeypatch: pytest.MonkeyPatch, default: int
) -> None:
    monkeypatch.setattr(settings, "code_search_token_budget", default)
    assert shared.page_plan(_inp(query="MergeTreeData::loadDataParts")).token_budget == default
    assert shared.page_plan(_inp()).token_budget == default
    assert shared.page_plan(_inp(query="MergeTreeData::loadDataParts", token_budget=500)) == (
        shared.PagePlan(token_budget=500, bodies="auto", annotate=False, reserve=0)
    )
    assert shared.page_plan(_inp(token_budget=0)).token_budget == 0
    assert shared.page_plan(_inp(token_budget=20000)).token_budget == 20000


@pytest.mark.parametrize("default", [0, 1400])
def test_page_two_of_a_symbol_query_is_budgeted_as_page_one(
    monkeypatch: pytest.MonkeyPatch, default: int
) -> None:
    """A continuation uses the same deployment budget as the first page."""
    from server.code.domain import units as units_mod

    monkeypatch.setattr(settings, "code_search_token_budget", default)
    inp = _inp(query="MergeTreeData::loadDataParts", top_k=2)
    cursor = _fixture_search_cursor(inp, offset=2)
    row = {"payload": _payload(6), "indexed_commit": "", "created_at": None}
    _drive(monkeypatch, inp, row)
    budgets: list[int] = []
    real = units_mod.budget_units

    def spy(units: Any, token_budget: int, **kw: Any) -> Any:
        budgets.append(token_budget)
        return real(units, token_budget, **kw)

    monkeypatch.setattr(units_mod, "budget_units", spy)
    asyncio.run(h.handle_code_search(inp.model_copy(update={"cursor": cursor})))
    assert budgets == [shared.page_plan(inp).token_budget] == [default]


def test_cursor_for_another_query_is_a_400(monkeypatch: pytest.MonkeyPatch) -> None:
    other = _inp(query="something else entirely")
    cursor = paging.encode(
        kind="s",
        run_id="run1",
        offset=2,
        params=paging.params_hash(other, rerank="", embedding_model="m"),
        indexed_commit="",
    )
    inp = _inp(cursor=cursor)
    _drive(monkeypatch, inp, {"payload": _payload(6), "indexed_commit": "", "created_at": None})
    with pytest.raises(ValidationError, match="invalid cursor"):
        asyncio.run(h.handle_code_search(inp))


@pytest.mark.parametrize(
    "changed",
    [
        {"path_globs": ["other/**"]},
        {"exclude_globs": ["src/**"]},
        {"langs": ["go"]},
        {"pattern": "other"},
        {"regex": True},
        {"case_sensitive": True},
    ],
)
@pytest.mark.parametrize("state", ["live", "missing", "expired"])
def test_search_cursor_rejects_changed_filters_before_pool_or_research(
    monkeypatch: pytest.MonkeyPatch, changed: dict[str, Any], state: str
) -> None:
    clock = ManualClock(100)
    monkeypatch.setattr(paging, "time", clock)
    monkeypatch.setattr(settings, "code_search_memo_ttl_s", 60)
    inp = _inp(path_globs=["src/**"], exclude_globs=["test/**"], langs=["cpp"], pattern="needle")
    cursor = _issue_fixture_search_cursor(monkeypatch, inp)
    clock.advance(61 if state == "expired" else 4)
    row = {"payload": _payload(6), "indexed_commit": "", "created_at": None}
    repo, get_pool = _drive(monkeypatch, inp, None if state == "missing" else row)

    with pytest.raises(ValidationError, match="different search filters"):
        asyncio.run(h.handle_code_search(inp.model_copy(update={"cursor": cursor, **changed})))
    assert get_pool.keys == [] and repo.key_reads == []


def _issue_fixture_search_cursor(monkeypatch: pytest.MonkeyPatch, inp: CodeSearchInput) -> str:
    from server.code.app.search import CodeSearchResult

    units = [CodeUnit(unit_id=f"c{i}", path=f"src/f{i}.cpp", score=1.0) for i in range(6)]
    result = CodeSearchResult(units=units[:2], pool=units, route="hybrid")
    monkeypatch.setattr(paging, "put_pool", lambda *args, **kw: None)
    cursor, _ = h._issue_search_cursor(
        inp,
        "o",
        "n",
        result,
        run_id="run1",
        embedding_model="m",
        indexed_commit="",
        scope=shared._scope_of(inp),
    )
    return cursor


def test_search_cursor_continues_with_equivalent_filters(monkeypatch: pytest.MonkeyPatch) -> None:
    inp = _inp(
        path_globs=["src/**", "test/**"], exclude_globs=["generated/**"], langs=["python", "cpp"]
    )
    cursor = _issue_fixture_search_cursor(monkeypatch, inp)
    row = {"payload": _payload(6), "indexed_commit": "", "created_at": None}
    repo, get_pool = _drive(monkeypatch, inp, row)
    continuation = inp.model_copy(
        update={
            "cursor": cursor,
            "path_globs": ["test/**", " src/** ", "test/**"],
            "exclude_globs": [" generated/** ", "generated/**"],
            "langs": [" CPP ", ".PY"],
            "regex": True,
            "case_sensitive": True,
            "top_k": 1,
            "token_budget": 300,
            "bodies": "none",
            "exclude_unit_ids": ["c2"],
        }
    )
    out = asyncio.run(h.handle_code_search(continuation))
    assert [u.unit_id for u in out.results] == ["c3"]
    assert out.results[0].elided and out.results[0].body == ""
    assert out.as_of["page_offset"] == 2 and "page_fallback" not in out.as_of
    assert get_pool.keys == [("o", "n", paging.pool_key("s", _fixture_pool_id(inp, "run1")))]
    assert repo.key_reads == [[("src/f3.cpp", "c3")]] and _Embedder.calls == 0


@pytest.mark.parametrize("state", ["legacy", "missing", "expired"])
def test_search_cursor_research_preserves_verified_offset(
    monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    from server.code.app import search as service

    clock = ManualClock(100)
    monkeypatch.setattr(paging, "time", clock)
    monkeypatch.setattr(settings, "code_search_memo_ttl_s", 60)
    inp = _inp(path_globs=["src/**"], pattern="needle", bodies="none")
    cursor = (
        paging.encode(kind="s", run_id="legacy", offset=2, params=_ph(inp), indexed_commit="")
        if state == "legacy"
        else _issue_fixture_search_cursor(monkeypatch, inp)
    )
    clock.advance(4 if state == "missing" else 61)
    _, get_pool = _drive(monkeypatch, inp, None)
    searched: list[SearchScope] = []

    async def search(*args, top_k, scope, **kwargs):
        searched.append(scope)
        units = [CodeUnit(unit_id=f"c{i}", path=f"src/f{i}.cpp", score=1.0) for i in range(6)]
        return service.CodeSearchResult(
            units=units[kwargs["page_offset"] : top_k], pool=units, route="hybrid"
        )

    async def thresholds(*args):
        return (0, 0, 0)

    async def coverage_note(*args):
        return "Index coverage note."

    monkeypatch.setattr(h, "resolve_code_thresholds", thresholds)
    monkeypatch.setattr(h, "embedding_coverage_note", coverage_note)
    monkeypatch.setattr(h, "_search_embedder", lambda inp: (None, "m"))
    monkeypatch.setattr(paging, "put_pool", lambda *args, **kw: None)
    monkeypatch.setattr(service, "search", search)
    out = asyncio.run(h.handle_code_search(inp.model_copy(update={"cursor": cursor})))
    offset = 0 if state == "legacy" else 2
    expected_fallback = {
        "legacy": "search_scope_unrecorded",
        "missing": "pool_not_found",
        "expired": "expired",
    }
    assert out.as_of["page_offset"] == offset
    assert out.as_of["page_fallback"] == expected_fallback[state]
    assert [u.unit_id for u in out.results] == [f"c{offset}", f"c{offset + 1}"]
    assert searched == [shared._scope_of(inp)]
    assert len(get_pool.keys) == (1 if state == "missing" else 0)
    assert out.note.startswith("Index coverage note.")
    assert ("Pagination restarted" in out.note) is (state == "legacy")
    assert out.next_cursor
    reissued = paging.decode(out.next_cursor, kind="s", params=_ph(inp))
    assert reissued["o"] == offset + 2
    assert reissued["r"].endswith(f".{paging.search_scope_digest(shared._scope_of(inp))}")


def _research_units(monkeypatch: pytest.MonkeyPatch, units: list[CodeUnit]):
    from server.code.app import search as service
    from server.code.app.search import pipeline

    plans = []
    annotated = []

    async def search(*args, **kwargs):
        plans.append((kwargs["top_k"], kwargs["token_budget"]))
        return await pipeline.search(*args, **kwargs)

    async def annotate(result, prefetch, *, reserve):
        annotated.append(([u.unit_id for u in result.units], reserve))
        return 0

    async def thresholds(*args):
        return (0, 0, 0)

    async def coverage_note(*args):
        return ""

    _drive(monkeypatch, _inp(), None)
    monkeypatch.setattr(h, "resolve_code_thresholds", thresholds)
    monkeypatch.setattr(h, "embedding_coverage_note", coverage_note)
    monkeypatch.setattr(h, "_search_embedder", lambda inp: (None, "m"))
    monkeypatch.setattr(h, "_annotate_served", annotate)
    monkeypatch.setattr(paging, "put_pool", lambda *args, **kw: None)
    monkeypatch.setattr(pipeline, "_gather_legs", AsyncMock())
    monkeypatch.setattr(pipeline, "_fuse", lambda *_: (units, "rrf"))
    monkeypatch.setattr(pipeline, "_calibrate", lambda *args, **kwargs: True)
    monkeypatch.setattr(pipeline, "_rank_units", AsyncMock(return_value=units))
    monkeypatch.setattr(service, "search", search)
    return plans, annotated


@pytest.mark.parametrize(
    "case",
    [
        "support",
        "group",
        "named",
        "short",
        "unrelated",
        "location",
        "cards",
        "partial",
        "window",
        "continuation",
        "split-line",
        "split-head",
        "generous",
    ],
)
async def test_unused_annotation_tokens_can_complete_a_call_on_the_first_page(
    monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    from server.code.app import risk
    from server.code.app.search import pipeline
    from server.code.domain.units import budget_units, estimate_unit_tokens

    monkeypatch.setattr(settings, "code_risk_annotations", True)
    rows = [
        CodeUnit(
            unit_id=name,
            path=f"src/{name}.py",
            symbol=f"src.{name}::{name}",
            kind="function",
            body=f"def {name}(value):\n    return value\n",
            start_line=1,
            end_line=2,
        )
        for name in ("render", "format", "width", "label", "pad", "other")
    ]
    helper = rows[4]
    lines = 350 if case == "generous" else 70
    helper.body = "def pad(value):\n" + "    value = value.strip()\n" * lines + "    return value\n"
    helper.end_line = lines + 2
    if case == "window":
        helper.granularity = "window"
    if case == "continuation":
        helper.body = "# … continued from def pad(value):\n" + helper.body
    if case == "split-line":
        helper.body = helper.body.rstrip() + " # … line continues\n"
    if case == "split-head":
        rows.append(
            helper.model_copy(
                update={
                    "unit_id": "more",
                    "start_line": helper.end_line + 1,
                    "end_line": helper.end_line + 1,
                    "body": "# … continued from def pad(value):\n    return value\n",
                }
            )
        )
    plans, _ = _research_units(monkeypatch, rows)

    async def order(repo, org, ns, st, ranked, **kwargs):
        if case == "split-head":
            from tests.unit.test_code_related_methods import _order

            ranked = await _order(st, ranked, "What does pad.pad(value) return?")
            assert len(ranked) == 6
        st.result.pool = ranked
        if case != "named":
            st.body_group = ("render", "format", "pad") if case == "group" else ("render", "format")
            if case not in ("group", "unrelated"):
                st.supporting_ids = ("pad",)
        return ranked

    def attach(units):
        hop = [{"name": "clean", "path": helper.path, "line": 2}]
        staged = [(u, 2, 3, True, hop if u.unit_id == "pad" else []) for u in units]
        return risk.apply_staged(staged, reserve_tokens=risk.reserve_for(5))

    async def annotate(result, prefetch, *, reserve):
        if case == "partial":
            result.legs_timed_out.append("vector")
        return attach(result.units)

    monkeypatch.setattr(pipeline, "_order_window", order)
    monkeypatch.setattr(h, "_annotate_served", annotate)
    expand = AsyncMock(return_value=0)
    monkeypatch.setattr(h, "_expand_top_to_file", expand)
    query = "What does render.render(value) return?"
    if case == "named":
        query = "What does pad.pad(value) return?"
    elif case == "location":
        query = "Where is render.render(value) defined?"
    bodies = "none" if case == "cards" else "auto"
    full = [u.model_copy() for u in rows[:5]]
    attach(full)
    cap = sum(map(estimate_unit_tokens, full)) - int(case == "short")
    initial = cap - risk.reserve_for(5)
    before, cost = budget_units([u.model_copy() for u in rows[:5]], initial, bodies=bodies)
    assert before[-1].elided
    cost += attach(before)
    inp = _inp(query=query, top_k=5, fresh=True, token_budget=cap, bodies=bodies)
    page = await h.handle_code_search(inp)
    assert plans == [(5, initial)]
    assert expand.await_count == int(case == "generous")
    assert paging.decode(page.next_cursor, kind="s", params=_ph(inp))["o"] == 5
    if case in ("support", "group", "named"):
        assert page.results == full and page.tokens_returned == cap
    else:
        assert page.results == before and page.tokens_returned == cost


@pytest.mark.parametrize(
    "size,budget,annotate", [(5, 400, True), (5, 170, False), (2, 100, False), (2, 500, True)]
)
def test_research_spends_the_page_budget_only_past_the_offset(
    monkeypatch: pytest.MonkeyPatch, size: int, budget: int, annotate: bool
) -> None:
    from server.code.domain.units import budget_units

    monkeypatch.setattr(settings, "code_risk_annotations", True)
    units = [
        CodeUnit(
            unit_id=f"c{i}", path=f"src/stage{i}.py", kind="function", symbol=f"stage{i}", body="b"
        )
        for i in range(12)
    ]
    _, annotated = _research_units(monkeypatch, units)
    inp = _inp(top_k=size, token_budget=budget, bodies="none", annotate=annotate)
    plan = shared.page_plan(inp)
    expected, tokens = budget_units(units[5 : 5 + size], budget - plan.reserve, bodies="none")
    page = asyncio.run(h._page_by_research(inp, offset=5, reason="pool_not_found"))
    assert expected and page.results == expected
    assert page.tokens_returned == tokens <= budget
    ids = [u.unit_id for u in expected]
    assert annotated == ([(ids, plan.reserve)] if plan.annotate else [])
    assert page._pool.at == list(range(5, 5 + len(expected)))
    assert paging.decode(page.next_cursor, kind="s", params=_ph(inp))["o"] == 5 + len(expected)


@pytest.mark.parametrize("offset,budget", [(5, 1), (6, 500)])
def test_research_without_a_returnable_hit_does_not_reissue_the_offset(
    monkeypatch: pytest.MonkeyPatch, offset: int, budget: int
) -> None:
    _research_units(monkeypatch, [CodeUnit(unit_id=f"c{i}", path="p") for i in range(6)])
    inp = _inp(token_budget=budget)
    page = asyncio.run(h._page_by_research(inp, offset=offset, reason="expired"))
    assert not page.results and not page.next_cursor and not page.has_more


def test_expired_cursor_tracks_the_returned_bodies_and_stops_at_the_pool_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.code.app.search import _POOL_KEEP, serve

    clock = ManualClock(100)
    monkeypatch.setattr(paging, "time", clock)
    monkeypatch.setattr(settings, "code_search_memo_ttl_s", 60)
    monkeypatch.setattr(settings, "code_search_token_budget", 300)
    units = [
        CodeUnit(unit_id=f"c{i}", path=f"src/u{i}.py", body=f"body {i}")
        for i in range(_POOL_KEEP + 1)
    ]
    plans, _ = _research_units(monkeypatch, units)

    async def track(*args, served_ids, **kwargs):
        return {"served": served_ids}

    monkeypatch.setattr(serve, "_track", track)
    inp = _inp(top_k=5, bodies="auto", track_path=units[-2].path)
    cursor = _fixture_search_cursor(inp, offset=_POOL_KEEP - 2)
    clock.advance(61)
    page = asyncio.run(h.handle_code_search(inp.model_copy(update={"cursor": cursor})))
    assert plans == [(_POOL_KEEP, 300)]
    assert page.results == units[-3:-1] and page.tokens_returned <= 300
    assert page.tracked["served"] == [u.unit_id for u in page.results]
    assert page.as_of["page_fallback"] == "expired"
    assert not page.has_more and not page.next_cursor


@pytest.mark.parametrize("size", [2, 4])
def test_research_does_not_issue_a_cursor_beyond_the_stored_pool(monkeypatch, size):
    monkeypatch.setattr(settings, "code_search_cursor_pool", 5)
    units = [CodeUnit(unit_id=f"c{i}", path=f"p{i}") for i in range(8)]
    _research_units(monkeypatch, units)
    inp = _inp(top_k=size)
    page = asyncio.run(h._page_by_research(inp, offset=3, reason="pool_not_found"))
    assert page.results == units[3:5]
    assert not page.has_more and not page.next_cursor
    assert page._pool.at == [3, 4]
    call = _cut(page, inp, 1)
    assert paging.decode(call.arguments["cursor"], kind="s", params=_ph(inp))["o"] == 4


@pytest.mark.parametrize("bodies,budget", [("none", 150), ("auto", 0)])
def test_research_that_returns_only_symbols_keeps_the_verified_offset(monkeypatch, bodies, budget):
    from server.code.app.search import symbol

    _research_units(monkeypatch, [])
    rows = [
        dict(
            symbol_id=f"s{i}",
            path=f"src/f{i}.rs",
            start_line=1,
            end_line=3,
            qualified_name="MyFunction",
            tier="treesitter",
        )
        for i in range(4)
    ]
    monkeypatch.setattr(symbol, "_exact_rows", AsyncMock(return_value=(rows, "exact")))
    source = AsyncMock(return_value="fn MyFunction() {}")
    monkeypatch.setattr(symbol, "symbol_body", source)
    inp = _inp(query="MyFunction", bodies=bodies, token_budget=budget)
    page = asyncio.run(h._page_by_research(inp, offset=2, reason="expired"))
    assert [u.unit_id for u in page.results] == ["s2", "s3"]
    assert page.route == "symbol_exact+page_fallback"
    assert not page.has_more and not page.next_cursor
    assert source.await_count == (2 if bodies == "auto" else 0)
    assert not budget or page.tokens_returned <= budget


def test_research_pays_for_the_history_section_and_only_the_requested_anchors(monkeypatch):
    from server.code.app.search import pipeline

    units = [CodeUnit(unit_id=f"c{i}", path=f"src/f{i}.rs") for i in range(4)]
    _research_units(monkeypatch, [])

    async def history(repo, org, ns, st, **kwargs):
        st.history_units = units
        st.intent = SimpleNamespace(kind="number")
        st.history_section = {"prs": [{"files": [u.path for u in units]}]}

    monkeypatch.setattr(pipeline, "_gather_legs", history)
    inp = _inp(query="Check ticket #1234", bodies="none", token_budget=160)
    page = asyncio.run(h._page_by_research(inp, offset=2, reason="expired"))
    assert [u.unit_id for u in page.results] == ["c2", "c3"]
    assert page.route == "history_number+page_fallback"
    assert 0 < page.history["tokens"] < page.tokens_returned <= 160
    assert not page.has_more and not page.next_cursor


@pytest.mark.parametrize("fresh", [False, True])
def test_research_preserves_the_delivery_setting_in_the_next_cursor(monkeypatch, fresh):
    units = [CodeUnit(unit_id=f"c{i}", path=f"p{i}") for i in range(6)]
    _research_units(monkeypatch, units)
    inp = _inp(
        fresh=fresh,
        delivered_ranges=[
            dict(path="other.rs", start_line=1, end_line=2, commit="a" * 40, blob_sha="b" * 40)
        ],
    )
    page = asyncio.run(h._page_by_research(inp, offset=2, reason="expired"))
    assert page.results == units[2:4]
    assert paging.decode(page.next_cursor, kind="s", params=_ph(inp))["o"] == 4


def test_research_discloses_the_risk_rows_of_the_delivered_slice(monkeypatch):
    from server.code.app import unit_risk

    monkeypatch.setattr(settings, "code_risk_annotations", True)
    annotate = h._annotate_served
    units = [CodeUnit(unit_id=f"c{i}", path=f"p{i}") for i in range(6)]
    _research_units(monkeypatch, units)
    monkeypatch.setattr(h, "_annotate_served", annotate)
    row = SimpleNamespace(as_staged=lambda unit: (unit, 11, 2, True, []))
    read = AsyncMock(return_value={"c2": row, "c3": row})
    monkeypatch.setattr(unit_risk, "read_rows", read)
    inp = _inp(annotate=True, token_budget=600, bodies="none")
    page = asyncio.run(h._page_by_research(inp, offset=2, reason="expired"))
    read.assert_awaited_once()
    assert read.await_args.args[-1] == ["c2", "c3"]
    assert [u.churn for u in page.results] == [11, 11]
    assert page.retrieval_work["risk_source"] == "table"
    assert page.retrieval_work["risk_stale_units"] == 0
    assert page.tokens_returned <= 600


@pytest.mark.parametrize("budget", [None, 0, 3000, 20000])
def test_missing_pool_row_falls_back_to_a_disclosed_research(
    monkeypatch: pytest.MonkeyPatch, budget: int | None
) -> None:
    monkeypatch.setattr(settings, "code_search_token_budget", 0)
    inp = _inp(top_k=2, token_budget=budget)
    cursor = _fixture_search_cursor(inp, offset=2, run_id="gone")
    units = [
        CodeUnit(unit_id=f"c{i}", path="p", score=1.0, body="b" * (10000 if i >= 2 else 1))
        for i in range(5)
    ]
    plans, _ = _research_units(monkeypatch, units)
    seen: list[CodeSearchInput] = []
    handle = h.handle_code_search

    async def _fresh(fresh_inp: CodeSearchInput):
        seen.append(fresh_inp)
        return await handle(fresh_inp)

    monkeypatch.setattr(h, "handle_code_search", _fresh)
    out = asyncio.run(
        h._page_by_research(
            inp.model_copy(update={"cursor": cursor}), offset=2, reason="pool_not_found"
        )
    )
    assert seen[0].cursor == "" and seen[0].top_k == 2 and seen[0].fresh is True
    assert seen[0].token_budget == budget
    assert plans == [(4, budget or 0)]
    assert [u.unit_id for u in out.results] == ["c2", "c3"]
    if budget:
        assert out.tokens_returned <= budget
    else:
        assert all(u.body and not u.elided for u in out.results)
    assert out.route == "hybrid+page_fallback"
    assert out.as_of["page_fallback"] == "pool_not_found" and out.as_of["page_offset"] == 2
    assert paging.decode(out.next_cursor, kind="s", params=_ph(inp))["o"] == 4


def test_issue_skips_abstain_symbol_routes_and_exhausted_pools(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.code.app.search import CodeSearchResult

    puts: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(
        paging, "put_pool", lambda org, ns, key, payload, **kw: puts.append((key, payload))
    )
    units = [CodeUnit(unit_id=f"c{i}", path=f"p{i}", score=1.0, body="b") for i in range(6)]
    res = CodeSearchResult(units=units[:2], pool=units, route="hybrid")
    inp = _inp(top_k=2)
    scope = shared._scope_of(inp)

    def issue(result: CodeSearchResult, commit: str = "") -> tuple[str, Any]:
        return h._issue_search_cursor(
            inp,
            "o",
            "n",
            result,
            run_id="r",
            embedding_model="m",
            indexed_commit=commit,
            scope=scope,
        )

    c, served = issue(res, "a" * 40)
    assert c and puts[0][0] == paging.pool_key("s", _fixture_pool_id(inp, "r"))
    assert [e["id"] for e in puts[0][1]["pool"]] == [f"c{i}" for i in range(6)]
    assert all("body" not in e for e in puts[0][1]["pool"])  # ids and headers, never bodies
    f = paging.decode(
        c,
        kind="s",
        params=paging.params_hash(inp, rerank="", embedding_model="m"),
    )
    assert f["o"] == 2
    # the served units are the pool's head, where a cut of the answer continues
    assert served.at == [0, 1] and served.row is None
    # nothing past the page: no cursor, and the pool is held unstored for a cut to store
    c, held = issue(CodeSearchResult(units=units, pool=units))
    assert c == "" and held is not None and held.row is not None and len(puts) == 1
    # abstained / symbol route (no pool) / tier off: no cursor and no pool
    assert issue(CodeSearchResult(units=[], pool=units, abstain=True)) == ("", None)
    assert issue(CodeSearchResult(units=units[:2], route="symbol_exact")) == ("", None)
    monkeypatch.setattr(settings, "code_search_cursor_enabled", False)
    assert issue(res) == ("", None)
    assert len(puts) == 1


# ---- a reply budget's cut ----------------------------------------------------


def _answer(units: list[CodeUnit], pool: Any) -> Any:
    from server.code.api.models_search import CodeSearchOutput

    out = CodeSearchOutput(results=units, route="hybrid")
    out._pool = pool
    return out


def _cut(out: Any, inp: CodeSearchInput, kept: int) -> Any:
    """What the transport does with a cut that keeps the first `kept` units."""
    from server.transport.reply_budget import PARKERS

    dropped = [u.model_dump() for u in out.results[kept:]]
    return asyncio.run(PARKERS["code.search"](out, None, inp)(dropped, kept))


def test_a_cut_continues_in_the_pool_after_the_units_it_kept(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The cut names the call as sent with the cursor of the first unit it left out: the
    next page is a point read of the pool from there, which runs no leg and embeds
    nothing."""
    from server.code.app.search import CodeSearchResult

    monkeypatch.setattr(paging, "put_pool", lambda *args, **kw: None)
    inp = _inp(top_k=4, reply_chars=2000)
    units = [CodeUnit(unit_id=f"c{i}", path=f"src/f{i}.cpp", score=1.0) for i in range(6)]
    own, served = h._issue_search_cursor(
        inp,
        "o",
        "n",
        CodeSearchResult(units=units[:4], pool=units, route="hybrid"),
        run_id="run1",
        embedding_model="m",
        indexed_commit="",
        scope=shared._scope_of(inp),
    )
    call = _cut(_answer(units[:4], served), inp, 1)
    assert call.op == "code.search"
    sent = inp.model_dump(mode="json", exclude_unset=True)
    assert {k: v for k, v in call.arguments.items() if k != "cursor"} == sent
    assert {k: sent[k] for k in ("query", "top_k", "reply_chars")} == {
        "query": inp.query,
        "top_k": 4,
        "reply_chars": 2000,
    }
    fields = paging.decode(call.arguments["cursor"], kind="s", params=_ph(inp))
    assert fields["o"] == 1 and fields["r"] == _fixture_pool_id(inp, "run1")
    assert paging.decode(own, kind="s", params=_ph(inp))["t"] == fields["t"]
    row = {"payload": _payload(6), "indexed_commit": "", "created_at": None}
    repo, _ = _drive(monkeypatch, inp, row)
    page = asyncio.run(h.handle_code_search(CodeSearchInput(**call.arguments)))
    assert [u.unit_id for u in page.results] == ["c1", "c2", "c3", "c4"]
    assert repo.key_reads == [[(f"src/f{i}.cpp", f"c{i}") for i in range(1, 5)]]
    assert _Embedder.calls == 0


def test_a_cut_stores_the_pool_that_held_no_more_than_its_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pool no larger than the page names no cursor of its own and is not stored, until
    a cut needs it: the cut stores it once and names its position."""
    from server.code.app.search import CodeSearchResult

    puts: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(
        paging, "put_pool", lambda org, ns, key, payload, **kw: puts.append((key, payload))
    )
    inp = _inp(top_k=3)
    units = [CodeUnit(unit_id=f"c{i}", path=f"p{i}", score=1.0) for i in range(3)]
    own, served = h._issue_search_cursor(
        inp,
        "o",
        "n",
        CodeSearchResult(units=units, pool=units, route="hybrid"),
        run_id="r",
        embedding_model="m",
        indexed_commit="",
        scope=shared._scope_of(inp),
    )
    assert own == "" and puts == []
    call = _cut(_answer(units, served), inp, 1)
    assert [key for key, _ in puts] == [paging.pool_key("s", _fixture_pool_id(inp, "r"))]
    assert [e["id"] for e in puts[0][1]["pool"]] == ["c0", "c1", "c2"]
    assert paging.decode(call.arguments["cursor"], kind="s", params=_ph(inp))["o"] == 1
    _cut(_answer(units, served), inp, 2)
    assert len(puts) == 1, "the pool is stored once"


def test_a_cut_of_a_page_continues_at_the_pool_positions_it_served(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A page that skipped an excluded unit serves the others at their pool positions: its
    cut continues at the position of the first unit it left out, past the skipped one."""
    inp = _inp(top_k=3, exclude_unit_ids=["c3"])
    cursor = _fixture_search_cursor(inp, offset=2)
    row = {"payload": _payload(8), "indexed_commit": "", "created_at": None}
    _drive(monkeypatch, inp, row)
    paged = inp.model_copy(update={"cursor": cursor})
    page = asyncio.run(h.handle_code_search(paged))
    assert [u.unit_id for u in page.results] == ["c2", "c4", "c5"]
    call = _cut(page, paged, 1)
    fields = paging.decode(call.arguments["cursor"], kind="s", params=_ph(inp))
    assert fields["o"] == 4 and fields["r"] == _fixture_pool_id(inp, "run1")
    assert call.arguments["exclude_unit_ids"] == ["c3"]


def test_a_cut_of_a_fallback_page_continues_in_the_pool_searched_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A page whose pool was gone searched again and served the slice past its offset: the
    slice stands at those positions of the pool searched again, so its cut continues at
    the position of the first unit it left out there."""
    inp = _inp(top_k=3)
    cursor = _fixture_search_cursor(inp, offset=2, run_id="gone")
    units = [CodeUnit(unit_id=f"c{i}", path=f"p{i}", score=1.0, body="b") for i in range(6)]
    _research_units(monkeypatch, units)
    monkeypatch.setattr(h, "new_trace_run_id", lambda: "again")
    paged = inp.model_copy(update={"cursor": cursor})
    page = asyncio.run(h._page_by_research(paged, offset=2, reason="pool_not_found"))
    assert [u.unit_id for u in page.results] == ["c2", "c3", "c4"]
    assert page._pool.at == [2, 3, 4]
    call = _cut(page, paged, 1)
    fields = paging.decode(call.arguments["cursor"], kind="s", params=_ph(inp))
    assert fields["o"] == 3 and fields["r"] == _fixture_pool_id(inp, "again")


def _fitted(out: Any, inp: CodeSearchInput, chars: int) -> Any:
    """`out` fitted to `chars` as the transport fits a `code.search` reply over HTTP."""
    from server.code.api.ops import OPERATIONS
    from server.core.read_envelope import ReplyBudget
    from server.transport.reply_budget import HTTP_MEASURE, PARKERS, fit_reply

    (op,) = [op for op in OPERATIONS if op.name == "code.search"]
    assert op.reply_shape is not None
    return asyncio.run(
        fit_reply(
            out.model_dump(mode="json"),
            ReplyBudget(chars, "call"),
            op=op.name,
            args=lambda: inp.model_dump(mode="json", exclude_unset=True),
            shape=op.reply_shape,
            measure=HTTP_MEASURE,
            park=PARKERS[op.name](out, None, inp),
            result=out,
        )
    )


def test_a_cut_is_measured_with_the_cursor_it_names(monkeypatch: pytest.MonkeyPatch) -> None:
    """A reply is measured before its cut issues its cursor, with one as long as the
    longest a cut names, which is far longer than a page handle: a retry at the least
    budget a refusal names is served."""
    from server.core.errors import ReplyBudgetTooSmallError
    from server.transport.reply_budget import HTTP_MEASURE

    monkeypatch.setattr(paging, "put_pool", lambda *args, **kw: None)
    inp = _inp(top_k=4, reply_chars=1)
    units = [CodeUnit(unit_id=f"c{i}", path=f"p{i}", score=1.0, body="b" * 400) for i in range(4)]
    out = _answer(
        units,
        paging.ServedPool(
            org="o",
            ns="n",
            pool_id=_fixture_pool_id(inp, uuid.uuid4().hex),
            params=_ph(inp),
            indexed_commit="f" * 40,
            at=[0, 1, 2, 3],
        ),
    )
    with pytest.raises(ReplyBudgetTooSmallError) as refused:
        _fitted(out, inp, 1)
    least = int(refused.value.extra["min_reply_chars"])
    one = _fitted(out, inp, least)
    assert len(one.payload["results"]) == 1 and HTTP_MEASURE.whole(one.payload) <= least
    assert len(one.payload["cut"]["next"]["arguments"]["cursor"]) > 200


def test_a_cut_names_no_next_for_an_answer_served_from_no_pool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A symbol route's definitions, a search of several namespaces and a deployment with
    cursors off rank or keep no pool: the cut names no `next`. Neither does a cut that left
    nothing out, or of items that are not the answer's units."""
    monkeypatch.setattr(paging, "put_pool", lambda *args, **kw: None)
    inp = _inp(top_k=3)
    units = [CodeUnit(unit_id=f"c{i}", path=f"p{i}", score=1.0) for i in range(3)]
    assert _cut(_answer(units, None), inp, 1) is None
    pool = paging.ServedPool(
        org="o", ns="n", pool_id="r.s", params=_ph(inp), indexed_commit="", at=[0, 1, 2]
    )
    assert _cut(_answer(units, pool), inp, 3) is None
    assert _cut(_answer(units[:2], pool), inp, 1) is None


def test_a_memoized_answer_continues_in_the_pool_its_cursor_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stored answer replayed continues in the pool its own cursor names; one whose pool
    held no more than its page parks its own units; a symbol route's parks none."""
    from server.code.api.models_search import CodeSearchOutput

    monkeypatch.setattr(paging, "put_pool", lambda *args, **kw: None)
    inp = _inp(top_k=3)
    scope = shared._scope_of(inp)
    across = SimpleNamespace(org="o", ns="n", applied=None)
    units = [CodeUnit(unit_id=f"c{i}", path=f"p{i}", score=1.0) for i in range(3)]
    cursor = _fixture_search_cursor(inp, offset=3)
    out = CodeSearchOutput(results=units, route="hybrid+memo", next_cursor=cursor)
    pool = h._memo_pool(inp, out, across, embedding_model="m", scope=scope)  # type: ignore[arg-type]
    assert pool is not None and pool.pool_id == _fixture_pool_id(inp, "run1")
    assert pool.at == [0, 1, 2] and pool.row is None
    own = CodeSearchOutput(results=units, route="hybrid+memo", trace_run_id="t1")
    held = h._memo_pool(inp, own, across, embedding_model="m", scope=scope)  # type: ignore[arg-type]
    assert held is not None and held.row is not None
    assert [e["id"] for e in held.row["pool"]] == ["c0", "c1", "c2"]
    # definitions, or the chunks of a file that defines nothing
    for kind in ("symbol", "other"):
        exact = [CodeUnit(unit_id="s1", path="p", score=1.0, kind=kind)]
        defs = CodeSearchOutput(results=exact, route="symbol_exact+memo")
        assert h._memo_pool(inp, defs, across, embedding_model="m", scope=scope) is None  # type: ignore[arg-type]


# ---- grep ------------------------------------------------------------------


class _GrepRepo:
    def __init__(self, chunks: list[dict[str, Any]]) -> None:
        self._chunks = chunks

    async def grep_chunks(self, org, ns, pattern, **kw):
        return self._chunks

    async def symbols_by_ids(self, org, ns, ids):
        return []

    async def all_state(self, org, ns):
        return {}


def _chunk(path: str, n_lines: int, start: int = 1) -> dict[str, Any]:
    return {
        "path": path,
        "start_line": start,
        "end_line": start + n_lines - 1,
        "scope": "",
        "symbol_ids": [],
        "content": "\n".join(f"needle {i}" for i in range(n_lines)),
    }


@pytest.mark.parametrize("unmapped", [False, True])
def test_grep_excludes_paths_and_issues_a_cursor_for_the_extracted_tail(
    monkeypatch: pytest.MonkeyPatch,
    unmapped: bool,
) -> None:
    chunks = [_chunk("a.cpp", 3), _chunk("skip.cpp", 3), _chunk("b.cpp", 3)]
    if unmapped:
        chunks.append({**_chunk("container.cpp", 2), "kind": "class_skeleton", "end_line": 100})
    repo = _GrepRepo(chunks)
    monkeypatch.setattr(grep, "CodeRepo", lambda: repo)

    async def _as_of(repo_, org, ns):
        return {}

    monkeypatch.setattr(grep, "index_as_of", _as_of)
    monkeypatch.setattr("server.code.app.common.index_as_of", _as_of)
    puts: list[dict[str, Any]] = []
    monkeypatch.setattr(
        paging, "put_pool", lambda org, ns, key, payload, **kw: puts.append(payload)
    )

    inp = CodeGrepInput(pattern="needle", limit=4, exclude_unit_ids=["skip.cpp"])
    out = asyncio.run(grep.handle_code_grep(inp))
    assert len(out.matches) == 4 and {m["path"] for m in out.matches} == {"a.cpp", "b.cpp"}
    assert out.has_more and out.next_cursor and out.truncated
    assert out.partial is unmapped
    assert len(puts) == 1 and len(puts[0]["matches"]) == 6  # every extracted line, none skipped

    # page 2 from the stored lines: one point read, no chunk scan
    async def _get_pool(org, ns, key):
        assert key.startswith("cursor:g:")
        return {"payload": puts[0], "indexed_commit": "", "created_at": None}

    monkeypatch.setattr(paging, "get_pool", _get_pool)

    async def _no_grep(*a, **k):
        raise AssertionError("a grep page must not rescan chunks")

    repo.grep_chunks = _no_grep  # type: ignore[method-assign]
    page = asyncio.run(grep.handle_code_grep(inp.model_copy(update={"cursor": out.next_cursor})))
    assert [m["line"] for m in page.matches] == [2, 3] and page.matches[0]["path"] == "b.cpp"
    assert not page.has_more and page.as_of["page_offset"] == 4
    assert page.chunks_matched == len(chunks)
    assert page.partial is unmapped
    assert page.partial_reason == out.partial_reason


def test_grep_active_files_keep_the_same_priority_across_pages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths = ["lib/other.cpp", "src/peer.cpp", "src/work.cpp"]
    repo = _GrepRepo([_chunk(path, 2) for path in paths])
    monkeypatch.setattr(grep, "CodeRepo", lambda: repo)

    async def as_of(*_):
        return {}

    monkeypatch.setattr(grep, "index_as_of", as_of)
    monkeypatch.setattr("server.code.app.common.index_as_of", as_of)
    pools: list[dict[str, Any]] = []
    monkeypatch.setattr(
        paging, "put_pool", lambda org, ns, key, payload, **kw: pools.append(payload)
    )
    inp = CodeGrepInput(pattern="needle", limit=3, focus_paths=[paths[-1]])
    first = asyncio.run(grep.handle_code_grep(inp))
    assert first.next_cursor

    async def get_pool(*_):
        return {"payload": pools[0], "indexed_commit": "", "created_at": None}

    monkeypatch.setattr(paging, "get_pool", get_pool)
    next_request = inp.model_copy(update={"cursor": first.next_cursor})
    second = asyncio.run(grep.handle_code_grep(next_request))
    assert [(m["path"], m["line"]) for m in first.matches + second.matches] == [
        (path, i) for path in reversed(paths) for i in (1, 2)
    ]
    with pytest.raises(ValidationError, match="invalid cursor"):
        asyncio.run(grep.handle_code_grep(next_request.model_copy(update={"focus_paths": []})))


def test_grep_cursor_for_another_pattern_is_a_400(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(grep, "CodeRepo", lambda: _GrepRepo([]))
    c = paging.encode(
        kind="g",
        run_id="r",
        offset=4,
        params=grep._grep_params_hash(CodeGrepInput(pattern="other")),
        indexed_commit="",
    )
    with pytest.raises(ValidationError, match="invalid cursor"):
        asyncio.run(grep.handle_code_grep(CodeGrepInput(pattern="needle", cursor=c)))


def test_grep_cursor_validates_saved_path_filters(monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _GrepRepo([_chunk("src/main.py", 3)])
    monkeypatch.setattr(grep, "CodeRepo", lambda: repo)
    pools: dict[str, dict[str, Any]] = {}
    monkeypatch.setattr(
        paging, "put_pool", lambda org, ns, key, payload, **kw: pools.update({key: payload})
    )

    async def _get_pool(org, ns, key):
        return {"payload": pools[key], "indexed_commit": "", "created_at": None}

    async def _as_of(*args):
        return {}

    monkeypatch.setattr(paging, "get_pool", _get_pool)
    monkeypatch.setattr(grep, "index_as_of", _as_of)
    monkeypatch.setattr("server.code.app.common.index_as_of", _as_of)
    initial = CodeGrepInput(
        pattern="needle", limit=1, include_body=False, path_globs=["src/*.py", "other/**"]
    )
    first = asyncio.run(grep.handle_code_grep(initial))
    assert first.next_cursor
    params = grep._grep_params_hash(initial)
    fields = paging.decode(first.next_cursor, kind="g", params=params)
    trace_id, _, scope_digest = fields["r"].partition(".")
    assert trace_id == first.trace_run_id and len(scope_digest) == 64
    same_scope = initial.model_copy(
        update={"cursor": first.next_cursor, "path_globs": ["other/**", "src/*.py"], "limit": 2}
    )
    page = asyncio.run(grep.handle_code_grep(same_scope))
    assert [hit["line"] for hit in page.matches] == [2, 3]
    assert page.as_of["page_offset"] == 1
    for filters in (
        {"path_globs": ["other/**"]},
        {"path_globs": []},
        {"exclude_globs": ["src/main.py"]},
        {"langs": ["go"]},
    ):
        changed = initial.model_copy(update={"cursor": first.next_cursor, **filters})
        with pytest.raises(ValidationError, match="different path filters"):
            asyncio.run(grep.handle_code_grep(changed))

    # An old pool identifier cannot prove the scope that made its offset meaningful.
    legacy = paging.encode(kind="g", run_id=trace_id, offset=1, params=params, indexed_commit="")
    for filters in (initial.path_globs, []):
        request = same_scope.model_copy(update={"cursor": legacy, "path_globs": filters})
        restarted = asyncio.run(grep.handle_code_grep(request))
        assert [hit["line"] for hit in restarted.matches] == [1, 2]
        assert restarted.as_of["page_offset"] == 0
        assert restarted.as_of["page_fallback"] == "path_scope_unrecorded"


@pytest.mark.parametrize("expired", [False, True])
def test_grep_cursor_rerun_keeps_the_exact_path(
    monkeypatch: pytest.MonkeyPatch, expired: bool
) -> None:
    path = "src/main.py"

    class _ExactRepo(_GrepRepo):
        async def grep_chunks(self, org, ns, pattern, **kw):
            assert kw["scope"].exact_path == path
            return self._chunks

    async def _as_of(*args):
        return {}

    async def _no_pool(*args):
        return None

    repo = _ExactRepo([_chunk(path, 3)])
    monkeypatch.setattr(grep, "CodeRepo", lambda: repo)
    monkeypatch.setattr(grep, "index_as_of", _as_of)
    monkeypatch.setattr("server.code.app.common.index_as_of", _as_of)
    monkeypatch.setattr(grep, "_read_pool_settling", _no_pool)
    monkeypatch.setattr(paging, "put_pool", lambda *args, **kw: None)
    monkeypatch.setattr(paging, "expired", lambda fields: expired)
    initial = CodeGrepInput(pattern="needle", limit=1, include_body=False, path_prefix=path)
    first = asyncio.run(grep.handle_code_grep(initial, exact_path=path))
    assert first.next_cursor
    followup = initial.model_copy(update={"cursor": first.next_cursor})
    with pytest.raises(ValidationError, match="different path filters"):
        asyncio.run(grep.handle_code_grep(followup))
    second = asyncio.run(grep.handle_code_grep(followup, exact_path=path))
    assert [(hit["path"], hit["line"]) for hit in second.matches] == [(path, 2)]
    assert second.as_of["page_fallback"] == ("expired" if expired else "pool_not_found")


@pytest.mark.parametrize("related_fails", [False, True])
def test_grep_cursor_retains_exact_evidence_after_optional_scan(
    monkeypatch: pytest.MonkeyPatch, related_fails: bool
) -> None:
    old_commit = "a" * 40
    old_text = "label = consume(obj.attr, 1)"
    exact = [
        {**_chunk("a.py", 1), "content": "label = 1", "indexed_commit": old_commit},
        {**_chunk("b.py", 1), "content": old_text, "indexed_commit": old_commit},
    ]

    class _RelatedRepo(_GrepRepo):
        async def grep_chunks(self, org, ns, pattern, **kw):
            if isinstance(pattern, list):
                return exact
            if related_fails:
                raise RuntimeError("related scan unavailable")
            return [
                {**exact[1], "content": "label = consume(obj.attr, 2)", "indexed_commit": "b" * 40}
            ]

    async def _as_of(*args):
        return {}

    monkeypatch.setattr(grep, "CodeRepo", lambda: _RelatedRepo(exact))
    monkeypatch.setattr(grep, "index_as_of", _as_of)
    monkeypatch.setattr("server.code.app.common.index_as_of", _as_of)
    puts: list[dict[str, Any]] = []
    monkeypatch.setattr(
        paging, "put_pool", lambda org, ns, key, payload, **kw: puts.append(payload)
    )

    async def _get_pool(*args):
        return {"payload": puts[0], "indexed_commit": "", "created_at": None}

    monkeypatch.setattr(paging, "get_pool", _get_pool)
    request = CodeGrepInput(
        pattern=["consume(obj.attr", "label"], related_on_prefix=True, include_body=False, limit=1
    )
    first = asyncio.run(grep.handle_code_grep(request))
    assert first.next_cursor and first.partial
    assert first.related is None or not first.related.matches
    assert puts[0]["match_commits"] == [old_commit, old_commit]
    second = asyncio.run(
        grep.handle_code_grep(request.model_copy(update={"cursor": first.next_cursor}))
    )
    assert not second.partial and second.related is None
    assert [hit["text"] for hit in second.matches] == [old_text]


@pytest.mark.parametrize(
    "line_mapping",
    [None, 0, grep._GREP_LINE_MAPPING_VERSION - 1, grep._GREP_LINE_MAPPING_VERSION + 1],
)
def test_grep_reruns_pools_without_the_current_source_mapping(
    monkeypatch: pytest.MonkeyPatch,
    line_mapping: int | None,
) -> None:
    repo = _GrepRepo([_chunk("a.cpp", 3, start=10)])
    monkeypatch.setattr(grep, "CodeRepo", lambda: repo)

    async def _as_of(*args):
        return {}

    monkeypatch.setattr(grep, "index_as_of", _as_of)
    monkeypatch.setattr("server.code.app.common.index_as_of", _as_of)
    inp = CodeGrepInput(pattern="needle", limit=2)
    payload = {
        "matches": [{"path": "a.cpp", "line": n, "text": "old needle"} for n in range(900, 903)],
        "chunks_matched": 1,
        "truncated": False,
    }
    if line_mapping is not None:
        payload["line_mapping"] = line_mapping

    async def _get_pool(*args):
        return {"payload": payload, "indexed_commit": "", "created_at": None}

    monkeypatch.setattr(paging, "get_pool", _get_pool)
    cursor = grep._issue_grep_cursor(
        inp,
        "o",
        "n",
        payload["matches"],
        served=1,
        run_id="old",
        chunks_matched=1,
        truncated=False,
        match_commits={},
        scope=SearchScope(),
    )
    out = asyncio.run(grep.handle_code_grep(inp.model_copy(update={"cursor": cursor})))
    assert [hit["line"] for hit in out.matches] == [11, 12]
    assert out.as_of["page_fallback"] == "source_line_mapping_changed"
    assert out.partial and "restart pagination" in out.note
