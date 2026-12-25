"""A search over several namespaces interleaves their ranks under one budget
and one deadline.

`namespaces` on code.search runs the single-namespace search per entry,
concurrently; ranks are interleaved round-robin (scores are not comparable
across namespaces — idf is per namespace), the interleaved list is budgeted
like a single call, a namespace past the deadline is dropped and disclosed,
every namespace is authorized before anything runs (fail closed), and an
unset field leaves the handler path and the wire payload byte for byte the
single-namespace ones.
"""

from __future__ import annotations

import asyncio
import uuid
from functools import partial
from typing import Any
from unittest.mock import patch

import pytest
from pydantic import ValidationError as PydanticValidationError

import server.auth.authz as authz
from server.auth import reach
from server.auth.context import set_current_auth
from server.auth.jwt import AuthInfo
from server.code.api.models_search import CodeSearchInput, CodeSearchOutput
from server.code.app import search_fanout as fo
from server.code.app.search import handler as h
from server.code.domain import search_scope
from server.code.domain.units import CodeUnit, estimate_unit_tokens
from server.core.caller_regex import compile_caller_regex
from server.core.errors import AuthInsufficientError, BackendTimeoutError, ValidationError
from server.operations.base import Role

# ---- fixtures ------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _fresh_count_slots() -> Any:
    """The counts' slots sized from this test's pool, whatever another test sized them
    from: a count's width is half of them."""
    fo._count_slots.cache_clear()
    yield
    fo._count_slots.cache_clear()


def _inp(**kw: Any) -> CodeSearchInput:
    base: dict[str, Any] = dict(query="how are quotas parsed", top_k=5, org="acme")
    base.update(kw)
    return CodeSearchInput(**base)


def _unit(ns: str, i: int, *, body: str = "int f() { return 1; }") -> CodeUnit:
    return CodeUnit(
        unit_id=f"{ns}-c{i}",
        path=f"src/{ns}/f{i}.cpp",
        start_line=1,
        end_line=9,
        symbol=f"f{i}",
        kind="function",
        body=body,
        score=round(1.0 - i / 100, 4),
    )


def _out(
    ns: str, n: int, *, abstain: bool = False, route: str = "hybrid", **kw: Any
) -> CodeSearchOutput:
    base: dict[str, Any] = dict(
        results=[] if abstain else [_unit(ns, i) for i in range(n)],
        route=route,
        abstain=abstain,
        abstain_code="no_match" if abstain else "",
        abstain_reason="nothing matched" if abstain else "",
        retrieval_risk="abstain" if abstain else "low",
        retrieval_confidence=0.7,
        calibration_explanation=f"calib-{ns}",
        score_explanation=f"rrf-{ns}",
        retrieval_work={"lexical_queries": 1, "vector_queries": 1},
        as_of={"commit": f"{ns}-commit"},
        trace_run_id=f"run-{ns}",
        tokens_returned=100,
        top_similarity=0.5,
    )
    base.update(kw)
    return CodeSearchOutput(**base)


class _Single:
    """Stands in for the single-namespace handler: canned outputs per
    namespace, optional per-namespace delay, records what it was asked."""

    def __init__(
        self, outputs: dict[str, CodeSearchOutput], delays: dict[str, float] | None = None
    ) -> None:
        self.outputs = outputs
        self.delays = delays or {}
        self.calls: list[CodeSearchInput] = []

    async def __call__(self, inp: CodeSearchInput) -> CodeSearchOutput:
        self.calls.append(inp)
        await asyncio.sleep(self.delays.get(inp.namespace, 0.0))
        return self.outputs[inp.namespace]


def _fan(inp: CodeSearchInput, single: _Single) -> CodeSearchOutput:
    return asyncio.run(fo.fan_out(inp, single))


# ---- payload identity when unset -----------------------------------------------


def test_unset_namespaces_leave_the_unit_and_response_payloads_unchanged() -> None:
    unit = _unit("n", 1)
    assert "namespace" not in unit.model_dump()
    assert "namespace" in unit.model_copy(update={"namespace": "n"}).model_dump()
    out = _out("n", 2)
    dumped = out.model_dump()
    assert "fanout" not in dumped and "fanout" not in out.model_dump_json()
    assert out.model_dump(exclude={"trace_run_id"}) == {
        k: v for k, v in dumped.items() if k != "trace_run_id"
    }
    assert "fanout" in out.model_copy(update={"fanout": {"namespaces": ["a"]}}).model_dump()
    # the memo round trip reads a payload without the key
    assert CodeSearchOutput.model_validate_json(out.model_dump_json()).fanout == {}


def test_unset_namespaces_never_enter_the_fan_out_path(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Stop(Exception):
        pass

    async def _never(*a: Any, **k: Any) -> Any:
        raise AssertionError("fan_out must not run for a single-namespace request")

    def _stop(org: str, ns: str) -> tuple[str, str]:
        raise _Stop((org, ns))

    monkeypatch.setattr(fo, "fan_out", _never)
    monkeypatch.setattr(h, "resolve_code_identity", _stop)
    with pytest.raises(_Stop) as e:
        asyncio.run(h.handle_code_search(_inp(namespace="only")))
    assert e.value.args[0] == ("acme", "only")  # the single path, on the request's namespace


def test_one_entry_is_the_plain_single_namespace_search_on_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _Stop(Exception):
        pass

    def _stop(org: str, ns: str) -> tuple[str, str]:
        raise _Stop((org, ns))

    monkeypatch.setattr(h, "resolve_code_identity", _stop)
    with pytest.raises(_Stop) as e:
        asyncio.run(h.handle_code_search(_inp(namespaces=["solo"])))
    assert e.value.args[0] == ("acme", "solo")


@pytest.mark.parametrize("scope", [{"namespaces": ["solo"]}, {"repo_group": "one"}])
def test_single_repository_keeps_connectivity(
    monkeypatch: pytest.MonkeyPatch, scope: dict[str, Any]
) -> None:
    async def group(inp: CodeSearchInput) -> tuple[str, list[str]]:
        return inp.org, ["solo"]

    async def single(inp: CodeSearchInput, org: str, ns: str, started: float) -> CodeSearchOutput:
        assert ns == "solo" and inp.connectivity == "support"
        return _out(ns, 1)

    monkeypatch.setattr(fo, "group_scope", group)
    monkeypatch.setattr(h, "_single_search", single)
    asyncio.run(h.handle_code_search(_inp(**scope, connectivity="support")))


def test_multi_repository_ignores_relative_focus_paths() -> None:
    single = _Single({"a": _out("a", 1), "b": _out("b", 1)})
    hint = dict(path="src/one.py", start_line=1, end_line=2, commit="a" * 40, blob_sha="b" * 40)
    _fan(_inp(namespaces=["a", "b"], focus_paths=["src/one.py"], delivered_ranges=[hint]), single)
    assert [call.delivered_ranges for call in single.calls] == [[], []]
    assert [call.focus_paths for call in single.calls] == [[], []]


def test_multi_repository_skips_connectivity() -> None:
    single = _Single({"a": _out("a", 1), "b": _out("b", 1)})
    _fan(_inp(namespaces=["a", "b"], connectivity="weighted"), single)
    assert [call.connectivity for call in single.calls] == ["off", "off"]


def test_handler_dispatches_two_namespaces_to_the_fan_out(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[tuple[list[str], Any]] = []

    async def _fake(inp: CodeSearchInput, single: Any) -> CodeSearchOutput:
        seen.append((inp.namespaces, single))
        return _out("a", 0)

    monkeypatch.setattr(fo, "fan_out", _fake)
    asyncio.run(h.handle_code_search(_inp(namespaces=["a", "b"])))
    assert seen == [(["a", "b"], h.handle_code_search)]


# ---- validation ------------------------------------------------------------------


def test_namespaces_are_trimmed_deduplicated_and_led_by_namespace() -> None:
    inp = _inp(namespace="a", namespaces=[" b ", "a", "b", "c"])
    assert inp.namespaces == ["b", "a", "c"]  # present already: not moved
    assert _inp(namespace="lead", namespaces=["x", "y"]).namespaces == ["lead", "x", "y"]
    assert _inp(namespaces=["x"]).namespaces == ["x"] and _inp().namespaces == []
    with pytest.raises(PydanticValidationError):
        _inp(namespaces=[f"n{i}" for i in range(9)])
    with pytest.raises(PydanticValidationError):
        _inp(namespaces=["x" * 129])
    with pytest.raises(PydanticValidationError):
        _inp(namespaces=["  "])


def test_fan_out_refuses_a_cursor_and_the_deployment_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.settings import settings

    single = _Single({"a": _out("a", 2), "b": _out("b", 2), "c": _out("c", 2)})
    with pytest.raises(ValidationError, match="ONE ranked pool"):
        _fan(_inp(namespaces=["a", "b"], cursor="abc"), single)
    monkeypatch.setattr(settings, "code_search_fanout_max_namespaces", 2)
    with pytest.raises(ValidationError, match="cap of 2"):
        _fan(_inp(namespaces=["a", "b", "c"]), single)
    assert single.calls == []  # refused before any namespace ran
    assert len(_fan(_inp(namespaces=["a", "b"]), single).results) == 4


# ---- authorization ---------------------------------------------------------------


def test_one_unreadable_namespace_refuses_the_whole_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _no_grant(org: str, namespace: str, subject: str) -> Role | None:
        return None

    monkeypatch.setattr(authz, "_lookup_grant", _no_grant)
    single = _Single({"ns-b": _out("ns-b", 2), "ns-a": _out("ns-a", 2)})
    set_current_auth(
        AuthInfo(
            subject="bob@x",
            org="acme",
            namespaces=("ns-b",),
            roles=(Role.VIEWER,),
            is_service_account=False,
        )
    )
    try:
        with pytest.raises(AuthInsufficientError, match="ns-a"):
            _fan(_inp(namespaces=["ns-b", "ns-a"]), single)
        assert single.calls == []  # fail closed: nothing ran, nothing was trimmed
    finally:
        set_current_auth(None)
    # no auth context (auth disabled): open, as everywhere else
    assert len(_fan(_inp(namespaces=["ns-b", "ns-a"]), single).results) == 4


def test_a_one_entry_list_is_authorized_before_it_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    """The gate checks `namespace`; a one-entry `namespaces` becomes the namespace the
    search runs on, so it is authorized first, as each entry of a longer list is."""

    async def _no_grant(org: str, namespace: str, subject: str) -> Role | None:
        return None

    monkeypatch.setattr(authz, "_lookup_grant", _no_grant)
    set_current_auth(
        AuthInfo(
            subject="bob@x",
            org="acme",
            namespaces=("code-default",),
            roles=(Role.VIEWER,),
            is_service_account=False,
        )
    )
    try:
        with pytest.raises(AuthInsufficientError, match="code-secret"):
            asyncio.run(h.handle_code_search(_inp(namespaces=["code-secret"])))

        # the namespace the caller reads is searched, as the plain single search
        class _Stop(Exception):
            pass

        def _stop(org: str, ns: str) -> tuple[str, str]:
            if ns == "code-default" and org == "acme":
                raise _Stop(ns)
            return org, ns

        monkeypatch.setattr(h, "resolve_code_identity", _stop)
        with pytest.raises(_Stop, match="code-default"):
            asyncio.run(h.handle_code_search(_inp(namespaces=["code-default"])))
    finally:
        set_current_auth(None)


# ---- interleave ------------------------------------------------------------------


def test_ranks_interleave_round_robin_skipping_abstained_and_exhausted_namespaces() -> None:
    single = _Single(
        {
            "a": _out("a", 1),
            "b": _out("b", 0, abstain=True),
            "c": _out("c", 4),
        }
    )
    out = _fan(_inp(namespaces=["a", "b", "c"], top_k=4), single)
    assert [u.unit_id for u in out.results] == ["a-c0", "c-c0", "c-c1", "c-c2"]
    assert [u.namespace for u in out.results] == ["a", "c", "c", "c"]
    assert out.route == "hybrid+fanout" and not out.abstain and out.retrieval_risk == "low"
    assert out.as_of == {"commit": "a-commit"} and out.trace_run_id == "run-a"
    assert out.next_cursor == "" and not out.has_more
    assert "no continuation" in out.score_explanation
    assert out.fanout["namespaces"] == ["a", "b", "c"] and out.fanout["interleave"] == "rank"
    assert out.fanout["dropped"] == []
    per = out.fanout["per_namespace"]
    assert per["b"]["abstain"] is True and per["b"]["results"] == 0
    assert per["c"] == {
        "ms": per["c"]["ms"],
        "results": 4,
        "abstain": False,
        "route": "hybrid",
        "commit": "c-commit",
        "trace_run_id": "run-c",
    }
    assert out.retrieval_work == {
        "lexical_queries": 3,
        "vector_queries": 3,
        "fanout_namespaces": 3,
        "fanout_dropped": 0,
    }
    # the per-namespace calls carried the same request minus the list
    assert [c.namespace for c in single.calls] == ["a", "b", "c"]
    assert all(c.namespaces == [] and c.query == "how are quotas parsed" for c in single.calls)


def test_every_namespace_abstaining_abstains_with_the_first_ones_reason() -> None:
    single = _Single({"a": _out("a", 0, abstain=True), "b": _out("b", 0, abstain=True)})
    out = _fan(_inp(namespaces=["a", "b"]), single)
    assert (
        out.abstain and out.abstain_code == "no_match" and out.abstain_reason == "nothing matched"
    )
    assert out.retrieval_risk == "abstain" and out.results == []


def test_risk_is_the_best_among_namespaces_that_returned() -> None:
    single = _Single(
        {
            "a": _out("a", 2, retrieval_risk="high"),
            "b": _out("b", 2, retrieval_risk="medium"),
            "c": _out("c", 0, abstain=True),
        }
    )
    assert _fan(_inp(namespaces=["a", "b", "c"]), single).retrieval_risk == "medium"


# ---- deadline ------------------------------------------------------------------


def test_a_namespace_past_the_deadline_is_dropped_and_disclosed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.settings import settings

    monkeypatch.setattr(settings, "code_search_fanout_timeout_ms", 80)
    single = _Single({"a": _out("a", 2), "slow": _out("slow", 2)}, delays={"slow": 2.0})
    out = _fan(_inp(namespaces=["a", "slow"]), single)
    assert [u.namespace for u in out.results] == ["a", "a"]
    assert out.fanout["dropped"] == ["slow"] and "slow" not in out.fanout["per_namespace"]
    assert out.fanout["timeout_ms"] == 80
    assert (
        out.retrieval_work["fanout_dropped"] == 1
        and "dropped=['slow']" in out.calibration_explanation
    )
    assert not out.abstain


def test_every_namespace_past_the_deadline_abstains_and_says_so(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.settings import settings

    monkeypatch.setattr(settings, "code_search_fanout_timeout_ms", 30)
    single = _Single({"a": _out("a", 2), "b": _out("b", 2)}, delays={"a": 2.0, "b": 2.0})
    out = _fan(_inp(namespaces=["a", "b"]), single)
    assert out.abstain and out.results == [] and out.fanout["dropped"] == ["a", "b"]
    assert "deadline" in out.abstain_reason and out.route == "hybrid+fanout"


# ---- budget ------------------------------------------------------------------------


def test_the_interleaved_list_is_budgeted_like_a_single_call() -> None:
    fat = "x = 1;\n" * 400  # ~700 tokens a body
    single = _Single(
        {
            "a": _out("a", 3, results=[_unit("a", i, body=fat) for i in range(3)]),
            "b": _out("b", 3, results=[_unit("b", i, body=fat) for i in range(3)]),
        }
    )
    out = _fan(_inp(namespaces=["a", "b"], top_k=6, token_budget=1600), single)
    assert len(out.results) == 6  # every slot is represented, elided when needed
    whole = [not u.elided for u in out.results]
    assert whole[0] and not all(whole) and whole == sorted(whole, reverse=True)  # trailing elide
    assert out.tokens_returned == sum(estimate_unit_tokens(u) for u in out.results)
    assert out.tokens_returned <= 1600
    # and exactly what one namespace's call under the same budget would serve
    alone, alone_tokens = fo.budget(
        [_unit("a", i, body=fat) for i in range(6)], _inp(top_k=6, token_budget=1600)
    )
    assert alone_tokens <= 1600 and sum(not u.elided for u in alone) == sum(whole)


def test_bodies_none_keeps_cards_only() -> None:
    single = _Single({"a": _out("a", 2), "b": _out("b", 2)})
    out = _fan(_inp(namespaces=["a", "b"], bodies="none"), single)
    assert all(u.elided and u.body == "" for u in out.results)


# ---- unit tagging + span --------------------------------------------------------------


def test_served_units_carry_their_namespace_on_the_wire_and_the_span_says_fanout() -> None:
    single = _Single({"a": _out("a", 1), "b": _out("b", 1)})
    stamped: list[dict[str, Any]] = []
    with patch(
        "server.code.app.spans.set_code_span_attributes",
        side_effect=lambda **f: stamped.append(f),
    ):
        out = _fan(_inp(namespaces=["a", "b"], top_k=2), single)
    wire = out.model_dump()
    assert [u["namespace"] for u in wire["results"]] == ["a", "b"]
    assert wire["fanout"]["per_namespace"]["a"]["results"] == 1
    assert stamped and stamped[-1]["fanout"] == 2 and stamped[-1]["fanout_dropped"] == 0


# ---- audience ------------------------------------------------------------------------

_GROUP_G = reach.Audience("group", "g", "group:g")


class _Counts:
    """Stands in for the withheld count: records each statement's arguments and the
    deadline the client would give it, and answers `found`, raises `fails` (a
    RuntimeError when True), or sleeps `delay` first."""

    def __init__(
        self, found: dict[str, int], *, fails: bool | Exception = False, delay: float = 0.0
    ) -> None:
        self.found = found
        self.fails = fails
        self.delay = delay
        self.calls: list[dict[str, Any]] = []

    async def __call__(
        self, org: str, namespaces: list[str], model: str, tokens: list[str], **kw: Any
    ) -> dict[str, int]:
        from server.core import ch

        self.calls.append(
            {"org": org, "namespaces": namespaces, "model": model, "tokens": tokens, **kw}
            | {"bound": ch.class_timeout_s("read")}
        )
        await asyncio.sleep(self.delay)
        if isinstance(self.fails, Exception):
            raise self.fails
        if self.fails:
            raise RuntimeError("count failed")
        return {ns: n for ns, n in self.found.items() if ns in namespaces}


class _Corpus:
    """Each namespace's chunks as their lexeme sets. Answers the corpus-statistics read as
    `code_corpus_stats` does and the withheld count as `lexical_candidate_counts` does,
    each after a short wait, and records the namespaces of each count statement, the
    tokens each namespace was counted on, the query tags and best-effort claims the calls
    ran under and the most calls of each kind in flight at once. A call `refused` names
    raises BusyError, as a best-effort statement that finds no pool slot free does."""

    def __init__(self, chunks: dict[str, list[frozenset[str]]]) -> None:
        self.chunks = chunks
        self.counted: dict[str, list[str]] = {}
        self.statements: list[list[str]] = []
        self.tags: set[str] = set()
        self.claims: list[Any] = []
        self.refused: set[tuple[str, str]] = set()
        self.running = {"stats": 0, "counts": 0}
        self.peak = {"stats": 0, "counts": 0}

    async def _call(self, kind: str, namespaces: list[str]) -> None:
        from server.core import ch

        self.tags.add(ch.current_query_tag())
        self.claims.append(ch._best_effort_var.get())
        if any((kind, ns) in self.refused for ns in namespaces):
            raise ch.BusyError("no ClickHouse slot free for best-effort work")
        self.running[kind] += 1
        self.peak[kind] = max(self.peak[kind], self.running[kind])
        try:
            await asyncio.sleep(0.01)
        finally:
            self.running[kind] -= 1

    async def stats(
        self, org: str, ns: str, tokens: list[str]
    ) -> tuple[dict[str, int], int, float]:
        await self._call("stats", [ns])
        df = {t: sum(t in c for c in self.chunks[ns]) for t in tokens}
        return {t: n for t, n in df.items() if n}, len(self.chunks[ns]), 1.0

    async def counts(
        self, org: str, namespaces: list[str], model: str, tokens: list[str], **kw: Any
    ) -> dict[str, int]:
        await self._call("counts", namespaces)
        self.statements.append(list(namespaces))
        self.counted.update(dict.fromkeys(namespaces, tokens))
        return {
            ns: min(kw["cap"], sum(1 for c in self.chunks[ns] if c & set(tokens)))
            for ns in namespaces
        }


def _narrowed(monkeypatch: pytest.MonkeyPatch, reads: set[str], counts: _Counts) -> list[str]:
    """Bind nothing yet; make the audience read `reads`, the count answer `counts`, and
    record the audience each `authorize` runs under."""
    from server.code.store.index import CodeRepo

    async def _reads(org: str, audience: reach.Audience) -> frozenset[str]:
        return frozenset(reads)

    authorized_under: list[str] = []

    async def _authorize(org: str, namespaces: list[str], *, op: str = "code.search") -> None:
        bound = reach.current()
        authorized_under.append(bound.audience.kind if bound is not None else "")

    monkeypatch.setattr(reach, "_namespaces", _reads)
    monkeypatch.setattr(fo, "authorize", _authorize)
    monkeypatch.setattr(CodeRepo, "lexical_candidate_counts", staticmethod(counts))
    monkeypatch.setattr(h, "_embedding_model_name", lambda: "model-m")
    return authorized_under


def _fan_under(
    audience: reach.Audience, inp: CodeSearchInput, single: _Single, *, tag: str = ""
) -> tuple[CodeSearchOutput, frozenset[str]]:
    from server.core.ch import query_tag

    async def run() -> tuple[CodeSearchOutput, frozenset[str]]:
        with query_tag(tag), reach.bound(reach.Reach(org="acme", audience=audience)):
            out = await fo.fan_out(inp, single)
            return out, reach.withheld_namespaces()

    return asyncio.run(run())


def test_under_a_group_audience_only_what_it_reads_is_searched_and_the_rest_counted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.code.app.index import corpus_stats
    from server.code.domain.index import query_trim
    from server.settings import settings

    counts = _Counts({"s": 3, "b": 200})
    authorized_under = _narrowed(monkeypatch, {"a"}, counts)
    stats_read: list[str] = []

    async def _stats(repo: Any, org: str, ns: str, *a: Any) -> tuple[dict[str, int], int, float]:
        stats_read.append(ns)
        return {}, 0, 0.0

    monkeypatch.setattr(corpus_stats, "stats", _stats)
    single = _Single({"a": _out("a", 2), "s": _out("s", 2), "b": _out("b", 2)})
    inp = _inp(namespaces=["a", "s", "b"], path_prefix="src/")
    out, withheld = _fan_under(_GROUP_G, inp, single)

    # the list is authorized on the caller's own grants, and only `a` is searched
    assert authorized_under == ["self"]
    assert [c.namespace for c in single.calls] == ["a"]
    assert [u.namespace for u in out.results] == ["a", "a"] and not out.abstain
    assert out.fanout["namespaces"] == ["a"]
    # one count names the withheld namespaces, from the lexical leg's own plan: a question
    # within the cap is searched by its lexemes as they come, so no statistics are read
    plan = query_trim.plan(inp.query, [], settings.code_search_query_max_tokens, {})
    assert not plan.active and stats_read == []
    assert len(counts.calls) == 1
    call = counts.calls[0]
    assert call["namespaces"] == ["s", "b"] and call["org"] == "acme"
    assert call["model"] == "model-m" and call["tokens"] == list(plan.tokens)
    assert call["cap"] == 200 and call["path_prefix"] == "src/"
    # the count's claim bounds the statement, and the statement sends no bound of its own
    assert call["settings"] == {
        "timeout_before_checking_execution_speed": 0,
        "timeout_overflow_mode": "throw",
    }
    assert 0 < call["bound"] <= settings.code_search_fanout_timeout_ms / 1000
    # the reply counts what the audience lost and names none of it
    assert out.coverage is not None and not out.coverage.complete
    assert out.coverage.withheld == {"audience": 203}
    assert [(leg.leg, leg.state, leg.reason) for leg in out.coverage.legs] == [
        ("code", "partial", "audience")
    ]
    wire = out.model_dump_json()
    assert '"s"' not in wire and '"b"' not in wire
    assert withheld == {"s", "b"}


_LONG = "how does the server parse the quota limits that a tenant sets in its yaml config"


def _long_question(monkeypatch: pytest.MonkeyPatch, *, report_prose: bool = False) -> _Corpus:
    """Withheld `s`, `c` and `b` for a question past `code_search_query_max_tokens` (3
    here): `c` holds what `s` holds, so the two search the same lexemes."""
    from server.code.store.index import CodeRepo
    from server.settings import settings

    common = frozenset({"how", "does", "the", "server", "that", "its", "config"})
    s_chunks = (
        [common] * 150
        + [frozenset({"parse"})]
        + [frozenset({"quota"})] * 2
        + [frozenset({"tenant"})] * 3
    )
    b_chunks = (
        [common] * 300
        + [frozenset({"quota"})]
        + [frozenset({"tenant"})] * 2
        + [frozenset({"yaml"})] * 4
    )
    corpus = _Corpus({"s": s_chunks, "c": list(s_chunks), "b": b_chunks})
    _narrowed(monkeypatch, {"a"}, _Counts({}))
    monkeypatch.setattr(CodeRepo, "lexical_candidate_counts", staticmethod(corpus.counts))
    monkeypatch.setattr(CodeRepo, "code_corpus_stats", staticmethod(corpus.stats))
    monkeypatch.setattr(settings, "code_corpus_stats_ttl_s", 0)
    monkeypatch.setattr(settings, "code_search_query_max_tokens", 3)
    monkeypatch.setattr(settings, "code_search_report_prose", report_prose)
    return corpus


def _long_inp(query: str = _LONG) -> CodeSearchInput:
    return _inp(query=query, namespaces=["a", "s", "c", "b"])


@pytest.mark.parametrize(
    ("query", "report_prose"),
    [
        (_LONG, False),
        (_LONG + "\n```\nTraceback in zebra_frame of unicorn_handler\n```\n", True),
    ],
    ids=["long question", "report searched by its prose"],
)
def test_a_long_question_is_counted_on_the_lexemes_each_withheld_lexical_leg_searches(
    monkeypatch: pytest.MonkeyPatch, query: str, report_prose: bool
) -> None:
    """Fails when the count reads a question longer than `code_search_query_max_tokens`
    by its first lexemes, or a report as sent where the search reads its prose: the
    lexical leg of each withheld namespace searches the rarest lexemes there of the text
    the search reads, so such a count also holds every chunk with a common word. Two
    namespaces that search the same lexemes are counted in one statement."""
    from server.code.app.search.lexical import _lexical_terms
    from server.code.domain.index import query_trim
    from server.code.store.index import CodeRepo

    corpus = _long_question(monkeypatch, report_prose=report_prose)
    single = _Single({ns: _out(ns, 2) for ns in "ascb"})
    out, _ = _fan_under(_GROUP_G, _long_inp(query), single, tag="code.search req-1")
    # the request's tag stays first, so the request's work counts the statements
    assert corpus.tags == {"code.search req-1 audience_count"}
    # each statement ran under the count's one best-effort claim, bounded by its deadline
    assert len({id(c) for c in corpus.claims}) == 1
    assert corpus.claims[0] is not None and corpus.claims[0].deadline > 0

    # the leg keeps the three rarest lexemes of each namespace; the first 32 are all 14
    plan = query_trim.plan(_LONG, [], 3, {})
    assert plan.active and len(plan.tokens) == 14

    async def leg(ns: str) -> list[str]:
        return (await _lexical_terms(CodeRepo(), "acme", ns, plan.tokens, {}, plan))[0]

    rarest = {
        "s": ["parse", "quota", "tenant"],
        "c": ["parse", "quota", "tenant"],
        "b": ["quota", "tenant", "yaml"],
    }
    assert {ns: asyncio.run(leg(ns)) for ns in rarest} == rarest
    assert corpus.counted == rarest
    assert sorted(corpus.statements) == [["b"], ["s", "c"]]
    # 1 + 2 + 3 chunks in `s` and in `c`, 1 + 2 + 4 in `b`: the legs' candidates there
    assert out.coverage is not None and out.coverage.withheld == {"audience": 19}


@pytest.mark.parametrize("failure", ["fails", "late"])
def test_a_corpus_statistics_read_that_fails_or_runs_out_of_time_leaves_the_count_out(
    monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    """Fails when a long question's count sends its statements without the rarest
    lexemes, or leaves a statistics read that fails or does not finish inside the
    fan-out's deadline out of `degraded`."""
    from server.code.store.index import CodeRepo
    from server.observability import degradations
    from server.settings import settings

    corpus = _long_question(monkeypatch)

    async def stats(org: str, ns: str, tokens: list[str]) -> tuple[dict[str, int], int, float]:
        if failure == "fails":
            raise RuntimeError("stats failed")
        await asyncio.sleep(2.0)
        return await corpus.stats(org, ns, tokens)

    async def run() -> tuple[CodeSearchOutput, list[str]]:
        degradations.begin()
        with reach.bound(reach.Reach(org="acme", audience=_GROUP_G)):
            out = await fo.fan_out(_long_inp(), single)
        return out, degradations.current()

    monkeypatch.setattr(CodeRepo, "code_corpus_stats", staticmethod(stats))
    monkeypatch.setattr(settings, "code_search_fanout_timeout_ms", 100)
    single = _Single({"a": _out("a", 2)})
    out, notes = asyncio.run(run())
    noted = {"fails": "RuntimeError", "late": "the count did not finish in time"}[failure]
    assert notes == [f"code_index: audience_uncounted ({noted})"]
    assert corpus.statements == [] and len(out.results) == 2
    assert out.coverage is not None and out.coverage.withheld == {}


def _fan_noting(inp: CodeSearchInput, single: _Single) -> tuple[CodeSearchOutput, list[str]]:
    """The fan-out of `inp` under the group audience, and the notes it made."""
    from server.observability import degradations

    async def run() -> tuple[CodeSearchOutput, list[str]]:
        degradations.begin()
        with reach.bound(reach.Reach(org="acme", audience=_GROUP_G)):
            out = await fo.fan_out(inp, single)
        return out, degradations.current()

    return asyncio.run(run())


def _count_noting(inp: CodeSearchInput, withheld: list[str]) -> tuple[int | None, list[str]]:
    """`_count_withheld` of `withheld` for `inp` alone, and the notes it made."""
    from server.observability import degradations

    async def run() -> tuple[int | None, list[str]]:
        degradations.begin()
        n = await fo._count_withheld("acme", inp, withheld, 2_000)
        return n, degradations.current()

    return asyncio.run(run())


def test_a_search_that_runs_no_lexical_leg_is_not_counted_and_says_so(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a search with `legs="vector"` counts lexical candidates: it reads none,
    and its vector leg can read fewer chunks than the count holds (a namespace still
    embedding, a short vector shortlist)."""
    counts = _Counts({"s": 200})
    _narrowed(monkeypatch, {"a"}, counts)
    single = _Single({"a": _out("a", 2)})
    out, notes = _fan_noting(_inp(namespaces=["a", "s"], legs="vector"), single)
    assert counts.calls == []
    assert notes == ["code_index: audience_uncounted (the search runs no lexical leg)"]
    assert out.coverage is not None and out.coverage.withheld == {}
    assert [(leg.state, leg.reason) for leg in out.coverage.legs] == [("partial", "audience")]


@pytest.mark.parametrize(
    ("refused", "cap", "sent"),
    [(("stats", "b"), 2, []), (("counts", "b"), 1, [["s", "c"]])],
    ids=["a later statistics read", "a later count statement"],
)
def test_a_statement_that_finds_no_pool_slot_free_leaves_the_count_out(
    monkeypatch: pytest.MonkeyPatch, refused: tuple[str, str], cap: int, sent: list[list[str]]
) -> None:
    """Fails when a statement of the count past the first `fanout_cap()` calls is sent
    without its own check for a free pool slot, or when its refusal is not named: each
    statement runs under the count's best-effort claim, which refuses it when no slot is
    free at once."""
    from server.settings import settings

    corpus = _long_question(monkeypatch)
    corpus.refused = {refused}
    monkeypatch.setattr(settings, "code_search_fanout_max_namespaces", cap)
    n, notes = _count_noting(_long_inp(), ["s", "c", "b"])
    busy = "the ClickHouse slots for best-effort work are busy"
    assert (n, notes) == (None, [f"code_index: audience_uncounted ({busy})"])
    assert corpus.statements == sent
    # every call, the refused one included, ran under one claim
    assert len({id(c) for c in corpus.claims}) == 1 and corpus.claims[0] is not None


class _Driver:
    """The driver under a real `CHClient`, answering from `corpus` as ClickHouse would:
    the corpus-statistics snapshot of `loom.code_term_df` and the withheld count over
    `loom.code_chunks`. Each statement takes a few ms; it records the most of the counts'
    slots held while one ran, and the most statements of each best-effort claim at once."""

    def __init__(self, corpus: _Corpus) -> None:
        from server.core.schema import status

        self.corpus = corpus
        self.ledger = [{"filename": f} for f in status.repo_migrations()]
        self.peak = 0
        self.running: dict[int, int] = {}
        self.claim_peak: dict[int, int] = {}

    def rows(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        if "loom._migrations" in sql:
            return self.ledger
        if "SELECT 1 AS one" in sql:
            return [{"one": 1}]
        if "FROM loom.code_term_df" in sql:
            chunks = self.corpus.chunks[params["ns"]]
            df = {t: sum(t in c for c in chunks) for t in params["terms"] if t}
            totals = {"term": "", "df": len(chunks), "avgdl": 1.0}
            return [totals] + [{"term": t, "df": n, "avgdl": 0.0} for t, n in df.items() if n]
        if "FROM loom.code_chunks FINAL" in sql:
            tokens, cap = set(params["wh_tokens"]), params["wh_cap"]
            return [
                {
                    "namespace": ns,
                    "n": min(cap, sum(1 for c in self.corpus.chunks[ns] if c & tokens)),
                }
                for ns in params["wh_ns"]
            ]
        raise AssertionError(f"unexpected statement: {sql}")

    async def query(self, sql: str, parameters: Any = None, settings: Any = None, **_k: Any):
        from server.core import ch

        claim = ch._best_effort_var.get()
        key = id(claim) if claim is not None else 0  # 0: a read outside the lane
        self.running[key] = self.running.get(key, 0) + 1
        self.claim_peak[key] = max(self.claim_peak.get(key, 0), self.running[key])
        self.peak = max(self.peak, fo._count_slots().in_use)
        try:
            await asyncio.sleep(0.005)
            rows = self.rows(sql, parameters or {})
        finally:
            self.running[key] -= 1
        result = type("Result", (), {})()
        result.column_names = tuple(rows[0]) if rows else ()
        result.result_rows = [tuple(r.values()) for r in rows]
        return result

    async def close(self) -> None:
        return None


def test_two_counts_on_a_pool_below_64_send_more_statements_than_its_lane_and_both_finish(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a count sends more statements at once than half the counts' slots: on a
    pool of 32 the counts hold 4, and a claim counts its own statements against them, so a
    count as wide as `fanout_cap()` (8) refuses its own fifth statement, and one as wide as
    the slots leaves none for a second count. Each count here sends eight statements (six
    statistics reads and two counts) through the real client's best-effort hold."""
    from server.code.store.index import CodeRepo
    from server.core import ch, ch_schema_guard
    from server.core.schema import status
    from server.observability import degradations
    from server.settings import settings

    plain = (CodeRepo.lexical_candidate_counts, CodeRepo.code_corpus_stats)
    corpus = _long_question(monkeypatch)
    monkeypatch.setattr(CodeRepo, "lexical_candidate_counts", plain[0])
    monkeypatch.setattr(CodeRepo, "code_corpus_stats", plain[1])
    corpus.chunks.update({f"{ns}2": corpus.chunks[ns] for ns in ("s", "c", "b")})
    monkeypatch.setattr(settings, "ch_pool_maxsize", 32)
    monkeypatch.setattr(
        ch_schema_guard, "_schema_guard", {"at": None, "tables": {}, "refreshing": False}
    )
    status.reset_cache()
    driver = _Driver(corpus)
    client = ch.CHClient()
    client._client = driver
    monkeypatch.setattr(ch, "_ch", client)
    withheld = ["s", "c", "b", "s2", "c2", "b2"]

    async def run() -> tuple[list[int | None], list[str]]:
        degradations.begin()
        one = partial(fo._count_withheld, "acme", _long_inp(), withheld, 5_000)
        return list(await asyncio.gather(one(), one())), degradations.current()

    try:
        counts, notes = asyncio.run(run())
    finally:
        status.reset_cache()
    # 1 + 2 + 3 chunks in each of the four like `s`, 1 + 2 + 4 in each like `b`
    assert (counts, notes) == ([38, 38], [])
    assert fo._count_slots().limit == 4 and fo._count_width() == 2
    # each count's own statements, the schema guard's ledger read aside
    in_lane = {k: n for k, n in driver.claim_peak.items() if k}
    assert len(in_lane) == 2 and max(in_lane.values()) == 2
    # both claims held the counts' slots at once, and never more than the 4 there are
    assert fo._count_width() < driver.peak <= 4 and fo._count_slots().in_use == 0


def test_the_count_runs_at_most_fanout_cap_reads_and_statements_at_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the statistics reads or the count statements of a repository group's
    withheld members run more than `fanout_cap()` at once."""
    from server.settings import settings

    corpus = _long_question(monkeypatch)
    monkeypatch.setattr(settings, "code_search_fanout_max_namespaces", 1)
    n, notes = _count_noting(_long_inp(), ["s", "c", "b"])
    assert (n, notes) == (19, [])
    assert corpus.peak == {"stats": 1, "counts": 1}
    assert sorted(corpus.statements) == [["b"], ["s", "c"]]


def test_the_first_failed_statistics_read_stops_the_reads_still_running_or_waiting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a statistics read that fails leaves the others running or still sends
    those waiting for a slot: their statements would outlive the count."""
    from server.code.store.index import CodeRepo
    from server.settings import settings

    corpus = _long_question(monkeypatch)
    started: list[str] = []
    stopped: list[str] = []

    async def stats(org: str, ns: str, tokens: list[str]) -> tuple[dict[str, int], int, float]:
        started.append(ns)
        if ns == "c":
            await asyncio.sleep(0.01)
            raise RuntimeError("stats failed")
        try:
            await asyncio.sleep(5.0)
        except asyncio.CancelledError:
            stopped.append(ns)
            raise
        return await corpus.stats(org, ns, tokens)

    monkeypatch.setattr(CodeRepo, "code_corpus_stats", staticmethod(stats))
    monkeypatch.setattr(settings, "code_search_fanout_max_namespaces", 2)
    n, notes = _count_noting(_long_inp(), ["s", "c", "b"])
    assert (n, notes) == (None, ["code_index: audience_uncounted (RuntimeError)"])
    # `s` was running and is stopped; `b`, waiting for a slot, is never sent
    assert (started, stopped) == (["s", "c"], ["s"])
    assert corpus.statements == []


def test_a_count_that_fails_or_runs_out_of_time_leaves_the_read_served_and_says_so(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a withheld count that fails or does not finish inside the fan-out's
    deadline is left out of `degraded`: the reply then reads as if the audience lost no
    lexical candidate, since `withheld.audience` is left out for a count of zero too. A
    count stopped by its statement's bound reads as one stopped by the wait: the two end
    together."""
    from server.observability import degradations
    from server.settings import settings

    async def run() -> tuple[CodeSearchOutput, list[str]]:
        degradations.begin()
        with reach.bound(reach.Reach(org="acme", audience=_GROUP_G)):
            out = await fo.fan_out(_inp(namespaces=["a", "s"]), single)
        return out, degradations.current()

    single = _Single({"a": _out("a", 2), "s": _out("s", 2)})
    monkeypatch.setattr(settings, "code_search_fanout_timeout_ms", 100)
    late = ["code_index: audience_uncounted (the count did not finish in time)"]
    cases = {
        "fails": (_Counts({}, fails=True), ["code_index: audience_uncounted (RuntimeError)"]),
        "late": (_Counts({"s": 4}, delay=2.0), late),
        # the statement's own bound, the claim's deadline, ran out before the wait's
        "statement late": (_Counts({}, fails=BackendTimeoutError("read exceeded 0.1 s")), late),
        "answers": (_Counts({}), []),
    }
    for case, (counts, noted) in cases.items():
        _narrowed(monkeypatch, {"a"}, counts)
        out, notes = asyncio.run(run())
        assert len(out.results) == 2 and not out.abstain
        assert out.coverage is not None and not out.coverage.complete
        assert out.coverage.withheld == {}
        assert [(leg.state, leg.reason) for leg in out.coverage.legs] == [("partial", "audience")]
        assert notes == noted, case


def test_an_audience_that_reads_none_of_the_list_searches_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    counts = _Counts({"a": 1, "b": 2})
    _narrowed(monkeypatch, set(), counts)
    single = _Single({"a": _out("a", 2), "b": _out("b", 2)})
    out, _ = _fan_under(
        reach.Audience("public", sent="public"), _inp(namespaces=["a", "b"]), single
    )
    assert single.calls == []
    assert out.abstain and out.abstain_code == "no_match" and out.results == []
    assert out.abstain_reason == "the audience reads none of the namespaces named"
    assert out.coverage is not None and out.coverage.withheld == {"audience": 3}


def test_an_audience_that_reads_the_whole_list_is_served_and_counts_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    counts = _Counts({})
    _narrowed(monkeypatch, {"a", "b"}, counts)
    single = _Single({"a": _out("a", 1), "b": _out("b", 1)})
    out, withheld = _fan_under(_GROUP_G, _inp(namespaces=["a", "b"]), single)
    assert len(single.calls) == 2 and counts.calls == [] and withheld == frozenset()
    assert out.coverage is None and "coverage" not in out.model_dump()


def test_a_query_with_no_lexical_token_counts_nothing_and_reads_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    counts = _Counts({"s": 9})
    _narrowed(monkeypatch, {"a"}, counts)
    single = _Single({"a": _out("a", 1), "s": _out("s", 1)})
    # one letter is no lexeme
    out, _ = _fan_under(_GROUP_G, _inp(query="a ?", namespaces=["a", "s"]), single)
    assert counts.calls == [] and out.coverage is not None
    assert out.coverage.withheld == {} and not out.coverage.complete


def test_an_audience_whose_reach_cannot_be_read_refuses_the_search(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.core.errors import BackendUnavailableError

    counts = _Counts({})
    _narrowed(monkeypatch, set(), counts)

    async def _unread(org: str, audience: reach.Audience) -> frozenset[str]:
        raise BackendUnavailableError("the audience's groups could not be read; retry")

    monkeypatch.setattr(reach, "_namespaces", _unread)
    single = _Single({"a": _out("a", 1), "b": _out("b", 1)})
    with pytest.raises(BackendUnavailableError):
        _fan_under(_GROUP_G, _inp(namespaces=["a", "b"]), single)
    assert single.calls == [] and counts.calls == []


def test_a_namespace_the_caller_cannot_read_is_refused_and_never_counted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.code.store.index import CodeRepo

    async def _no_grant(org: str, namespace: str, subject: str) -> Role | None:
        return None

    async def _reads(org: str, audience: reach.Audience) -> frozenset[str]:
        return frozenset({"ns-b"})

    counts = _Counts({"ns-a": 5})
    monkeypatch.setattr(authz, "_lookup_grant", _no_grant)
    monkeypatch.setattr(reach, "_namespaces", _reads)
    monkeypatch.setattr(CodeRepo, "lexical_candidate_counts", staticmethod(counts))
    single = _Single({"ns-b": _out("ns-b", 2), "ns-a": _out("ns-a", 2)})
    set_current_auth(
        AuthInfo(
            subject="bob@x",
            org="acme",
            namespaces=("ns-b",),
            roles=(Role.VIEWER,),
            is_service_account=False,
        )
    )
    try:
        with pytest.raises(AuthInsufficientError, match="ns-a"):
            _fan_under(_GROUP_G, _inp(namespaces=["ns-b", "ns-a"]), single)
    finally:
        set_current_auth(None)
    assert single.calls == [] and counts.calls == []


def _group_of(monkeypatch: pytest.MonkeyPatch, members: list[str]) -> list[str]:
    """Make every repository group hold `members`; record the audience each resolution
    runs under."""
    from server.code.app import groups

    scoped_under: list[str] = []

    async def scope_of(inp: CodeSearchInput, *, op: str) -> tuple[str, list[str]]:
        bound = reach.current()
        scoped_under.append(bound.audience.kind if bound is not None else "")
        return "acme", list(members)

    monkeypatch.setattr(groups, "scope_of", scope_of)
    return scoped_under


def test_a_repository_group_under_an_audience_searches_what_it_reads_and_counts_the_rest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a group's members are authorized under the audience, which refuses the
    whole group for a member the audience does not read, instead of on the caller's own
    grants and then cut by the audience."""
    counts = _Counts({"s": 4})
    _narrowed(monkeypatch, {"a"}, counts)
    scoped_under = _group_of(monkeypatch, ["a", "s"])
    single = _Single({"a": _out("a", 2), "s": _out("s", 2)})
    monkeypatch.setattr(h, "handle_code_search", single)

    async def run() -> tuple[CodeSearchOutput, frozenset[str]]:
        with reach.bound(reach.Reach(org="acme", audience=_GROUP_G)):
            out = await h._code_search(_inp(repo_group="checkout"))
            return out, reach.withheld_namespaces()

    stamped: list[dict[str, Any]] = []
    with patch(
        "server.code.app.spans.set_code_span_attributes",
        side_effect=lambda **f: stamped.append(f),
    ):
        out, withheld = asyncio.run(run())
    assert scoped_under == ["self"]
    assert [c.namespace for c in single.calls] == ["a"]
    assert [c["namespaces"] for c in counts.calls] == [["s"]]
    assert out.fanout["repo_group"] == "checkout" and out.fanout["namespaces"] == ["a"]
    assert out.coverage is not None and out.coverage.withheld == {"audience": 4}
    assert withheld == {"s"} and '"s"' not in out.model_dump_json()
    # the span keeps the group's size beside the members searched
    assert (stamped[-1]["group_members"], stamped[-1]["fanout"]) == (2, 1)


def test_a_group_left_with_one_member_is_authorized_again_under_the_audience(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the one member of a group is searched alone without the audience's
    check, which a one-entry list gets, or when a read for the caller alone pays for it."""

    class _Stop(Exception):
        pass

    def _stop(org: str, ns: str) -> tuple[str, str]:
        raise _Stop(ns)

    authorized_under = _narrowed(monkeypatch, {"a"}, _Counts({}))
    scoped_under = _group_of(monkeypatch, ["s"])
    monkeypatch.setattr(h, "resolve_code_identity", _stop)

    async def run(audience: reach.Audience | None) -> None:
        if audience is None:
            await h._code_search(_inp(repo_group="checkout"))
            return
        with reach.bound(reach.Reach(org="acme", audience=audience)):
            await h._code_search(_inp(repo_group="checkout"))

    with pytest.raises(_Stop) as e:
        asyncio.run(run(None))
    assert e.value.args[0] == "s" and authorized_under == [] and scoped_under == [""]
    with pytest.raises(_Stop):
        asyncio.run(run(_GROUP_G))
    assert authorized_under == ["group"] and scoped_under == ["", "self"]


def test_under_an_audience_the_gate_checks_a_list_or_group_search_for_the_caller_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the transport gate checks a list or repository-group search under the
    audience: a named or default namespace the audience does not read would refuse the
    whole search before the handler cuts the list and counts what it withholds. A
    one-namespace search stays checked under the audience."""
    from server.auth import tenancy
    from server.operations.registry import OPERATIONS_BY_NAME
    from server.transport import gates

    async def _noop(*a: Any, **k: Any) -> None:
        return None

    async def _reads(org: str, audience: reach.Audience) -> frozenset[str]:
        return frozenset({"a"})

    monkeypatch.setattr(reach, "_namespaces", _reads)
    monkeypatch.setattr(authz, "_check_caller", _noop)
    monkeypatch.setattr(authz, "_missing_words", lambda *a: "cannot access")
    monkeypatch.setattr(tenancy, "acted_for_and_held", _noop)
    monkeypatch.setattr(gates, "bot_flags_gate", lambda *a, **k: None)
    monkeypatch.setattr("server.auth.personal_namespace.ensure_personal_namespace_cached", _noop)
    op = OPERATIONS_BY_NAME["code.search"]
    auth = AuthInfo(
        subject="bob@x",
        org="acme",
        namespaces=("s", "a", "b"),
        roles=(Role.VIEWER,),
        is_service_account=False,
    )

    async def admitted(**body: Any) -> bool:
        inp = _inp(**body)
        target = gates.authz_target(
            op, org=inp.org, namespace=inp.namespace, auth=auth, payload=inp
        )
        with reach.bound(reach.Reach(org="acme", audience=_GROUP_G)):
            try:
                await gates.authorize(op, auth, target, transport="http")
            except PermissionError:
                return False
            return reach.current() is not None and reach.current().audience == _GROUP_G

    async def run() -> dict[str, bool]:
        return {
            "list led by a withheld namespace": await admitted(namespace="s", namespaces=["a"]),
            "group named by a withheld member": await admitted(namespace="s", repo_group="g"),
            "one withheld namespace": await admitted(namespace="s"),
            "one namespace the audience reads": await admitted(namespace="a"),
        }

    assert asyncio.run(run()) == {
        "list led by a withheld namespace": True,
        "group named by a withheld member": True,
        "one withheld namespace": False,
        "one namespace the audience reads": True,
    }


# ---- a regex pattern -------------------------------------------------------------------


def _compiles(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every pattern a search scope compiles from here on, in order."""
    compiled: list[str] = []

    def counted(pattern: str, **options: Any) -> Any:
        compiled.append(pattern)
        return compile_caller_regex(pattern, **options)

    monkeypatch.setattr(search_scope, "compile_caller_regex", counted)
    return compiled


class _Scoped(_Single):
    """A member that builds the request's scope first, as the single-namespace search
    does."""

    async def __call__(self, inp: CodeSearchInput) -> CodeSearchOutput:
        h._scope_of(inp)
        return await super().__call__(inp)


def test_a_fan_out_compiles_a_regex_pattern_once_for_its_members_and_its_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each member builds the request's scope, and so does the count of what the audience
    is withheld. RE2's verdict on the pattern is kept, so the fan-out compiles it once."""
    compiled = _compiles(monkeypatch)
    counts = _Counts({"s": 3})
    _narrowed(monkeypatch, {"a", "b", "c"}, counts)
    single = _Scoped({ns: _out(ns, 1) for ns in "abc"})
    # A pattern no other test's scope holds.
    pattern = rf"quota_{uuid.uuid4().hex}\w+"
    inp = _inp(namespaces=["a", "b", "c", "s"], pattern=pattern, regex=True)
    out, _ = _fan_under(_GROUP_G, inp, single)
    assert [c.namespace for c in single.calls] == ["a", "b", "c"] and len(out.results) == 3
    [count] = counts.calls
    assert (count["namespaces"], count["scope"].pattern) == (["s"], pattern)
    assert compiled == [pattern]
    # The other case is another program, so another verdict.
    h._scope_of(inp.model_copy(update={"case_sensitive": True}))
    assert compiled == [pattern, pattern]


def test_a_refused_regex_pattern_is_refused_at_each_call(monkeypatch: pytest.MonkeyPatch) -> None:
    """A refusal is not kept: each scope built on the pattern compiles it and refuses it."""
    compiled = _compiles(monkeypatch)
    refused = _inp(pattern="quota(", regex=True)
    for _ in range(2):
        with pytest.raises(ValidationError, match=r"missing \)"):
            h._scope_of(refused)
    assert compiled == ["quota(", "quota("]
