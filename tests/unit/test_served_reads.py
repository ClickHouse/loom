"""Served reads: the keys an agent read's answer returned, recorded by the op."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.app import served_reads
from server.observability import consumer as consumer_mod
from server.observability.consumer import SOURCE_SELF_REPORTED
from tests.unit._search_plan import SEARCHED


@pytest.fixture
def written(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    from server.memory.store import served

    calls: list[dict[str, Any]] = []

    async def _rec(org: str, ns_keys: dict[str, list[str]], **kw: Any) -> int:
        calls.append({"org": org, "ns_keys": ns_keys, **kw})
        return 1

    monkeypatch.setattr(served, "record_served", _rec)
    return calls


def _run(handler: Any, input: Any, consumer: str = "codex", auth: Any = None) -> Any:
    """`handler`'s answer to `input` once its background writes ran, under `consumer` and
    the principal `auth`."""
    from server.auth.context import set_current_auth
    from server.memory.app import after_write

    async def _go() -> Any:
        consumer_mod.set_current_consumer(consumer, SOURCE_SELF_REPORTED if consumer else "")
        set_current_auth(auth)
        try:
            out = await handler(input)
            await after_write.drain()
            return out
        finally:
            set_current_auth(None)
            consumer_mod.set_current_consumer("", "")

    return asyncio.run(_go())


def _hit(key: str, ns: str = "n") -> SimpleNamespace:
    return SimpleNamespace(memory_key=key, namespace=ns, parent_memory_key="")


def _wrapped(keys_of: Any, out: Any) -> Any:
    async def handler(_input: Any) -> Any:
        return out

    return served_reads.records_served(keys_of)(handler)


def _search_input(**kw: Any) -> SimpleNamespace:
    return SimpleNamespace(
        **{
            "org": "o",
            "namespace": "n",
            "agent": "codex",
            "auto_touch": True,
            "reinforce": True,
            **kw,
        }
    )


@pytest.mark.parametrize("credit", ["credited", "not_credited (no_closer)"])
def test_a_search_records_what_it_returned_credited_or_not(
    written: list[dict[str, Any]], credit: str
) -> None:
    out = SimpleNamespace(results=[_hit("a"), _hit("b", ns="m")], reinforcement=credit)
    _run(_wrapped(served_reads.search_keys, out), _search_input())
    assert written == [
        {
            "org": "o",
            "ns_keys": {"n": ["a"], "m": ["b"]},
            "agent": "codex",
            "scope": WHOLE_NAMESPACE,
            # No caller: the pick takes no label condition.
            "label": None,
        }
    ]


def test_the_pick_takes_the_callers_label_condition_over_the_names_targets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a read with a caller records its served row without the caller's label
    condition, or takes it over a shadow's name, whose condition holds none of the
    shadow's label sets, or loads it as a read that serves: a background write would note
    namespaces on the request's shared record while the reply is built. A read with no
    caller takes none."""
    from server.auth import context
    from server.core import label_scope, request_work
    from server.core.label_scope import LabelScope
    from server.memory.app import recall_credit

    asked: list[tuple[str, tuple[str, ...] | None]] = []
    collecting: list[bool] = []

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        asked.append((org, targets))
        collecting.append(request_work._served.get() is not None)
        return LabelScope(targets=targets)

    monkeypatch.setattr(label_scope, "_loader", load)
    names = ["n~derived", "n", "m"]
    assert asyncio.run(recall_credit.reader_label("o", names)) is None
    assert asked == []
    monkeypatch.setattr(context, "current_auth", lambda: SimpleNamespace(subject="reader"))

    async def collected() -> LabelScope | None:
        with request_work.collect_served():
            return await recall_credit.reader_label("o", names)

    label = asyncio.run(collected())
    assert asked == [("o", ("m", "n"))] and label == LabelScope(targets=("m", "n"))
    assert collecting == [False]


def test_a_read_with_a_caller_records_under_the_callers_label(
    written: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the served write of a read whose request binds a principal passes no
    label condition, or one other than the loader's scope over the targets of the
    answer's names: the read would land on the newest copy of a key whatever its label."""
    from server.auth.jwt import AuthInfo
    from server.core import label_scope
    from server.core.label_scope import LabelScope
    from server.operations.base import Role

    asked: list[tuple[str, tuple[str, ...] | None]] = []

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        asked.append((org, targets))
        return LabelScope(targets=targets, shadows={"n~derived": (7,)})

    monkeypatch.setattr(label_scope, "_loader", load)
    reader = AuthInfo(
        subject="reader", org="o", namespaces=("*",), roles=(Role.VIEWER,), is_service_account=False
    )
    out = SimpleNamespace(
        results=[_hit("a", ns="n~derived"), _hit("b", ns="m")], reinforcement=None
    )
    _run(_wrapped(served_reads.ask_keys, out), _search_input(), auth=reader)
    assert asked == [("o", ("m", "n"))]
    assert [(w["ns_keys"], w["label"]) for w in written] == [
        (
            {"n~derived": ["a"], "m": ["b"]},
            LabelScope(targets=("m", "n"), shadows={"n~derived": (7,)}),
        )
    ]


def test_a_read_whose_label_state_cannot_be_read_records_nothing(
    written: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the served row of a read with a caller is written once the loader raises
    (a grant it cannot read): with no condition the pick would land on the newest copy of
    the key whatever its label. The read still answers."""
    from server.auth.jwt import AuthInfo
    from server.core import label_scope
    from server.core.label_scope import LabelScope
    from server.operations.base import Role

    async def unreadable(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        raise RuntimeError("grants unread")

    monkeypatch.setattr(label_scope, "_loader", unreadable)
    reader = AuthInfo(
        subject="reader", org="o", namespaces=("*",), roles=(Role.VIEWER,), is_service_account=False
    )
    out = SimpleNamespace(results=[_hit("a", ns="n~derived")], reinforcement=None)
    assert _run(_wrapped(served_reads.ask_keys, out), _search_input(), auth=reader) is out
    assert written == []


def test_a_search_without_usage_records_nothing(written: list[dict[str, Any]]) -> None:
    untouched = SimpleNamespace(results=[_hit("a")], reinforcement=None)
    _run(_wrapped(served_reads.search_keys, untouched), _search_input(auto_touch=False))
    assert written == []


def test_memory_stack_records_its_stored_rows() -> None:
    entries = [
        SimpleNamespace(section="pinned", memory_key="pin1", namespace=""),
        SimpleNamespace(section="recent_recall", memory_key="r1", namespace=""),
        # a procedure matched in another of the caller's namespaces records there
        SimpleNamespace(section="procedure", memory_key="deploy", namespace="proj-a"),
        SimpleNamespace(section="profile", memory_key="role", namespace=""),
        SimpleNamespace(section="knowledge", memory_key="", namespace=""),
    ]
    out = SimpleNamespace(entries=entries)
    keys = served_reads.stack_keys(SimpleNamespace(namespace="n"), out)
    assert keys == [("n", "pin1"), ("n", "r1"), ("proj-a", "deploy")]


def _query_out(search: Any) -> Any:
    """search.query's answer over `search`, its section's models kept beside the dumped
    rows as the handler keeps them (`_memory_hits`, `_private_hits`)."""
    from server.memory.api.models_loom_search import SearchOutput

    out = SearchOutput.model_validate(
        {"memory": search.model_dump(mode="json"), "coverage": SEARCHED}
    )
    out._memory_hits = list(search.results)
    out._private_hits = list(getattr(search, "private_results", None) or [])
    return out


def test_search_query_records_the_memory_hits_it_kept() -> None:
    """Each kept row is keyed by its hit, whose stored namespace a dumped row has lost: a
    labelled row by its target's derived shadow. A hit past the section's rows, and one
    with no key, record nothing."""
    inp = SimpleNamespace(namespace="n")
    labelled = SimpleNamespace(memory_key="s", namespace="n", _row_namespace="n~derived")
    kept = SimpleNamespace(
        memory={
            "results": [{"memory_key": "a"}, {"x": 1}, {"memory_key": "s"}],
            "private_results": [{"memory_key": "note"}],
        },
        _memory_hits=[_hit("a"), _hit(""), labelled, _hit("dropped")],
        _private_hits=[_hit("note")],
    )
    assert served_reads.search_query_keys(inp, kept) == [
        ("n", "a"),
        ("n~derived", "s"),
        ("n", "note"),
    ]
    credited = SimpleNamespace(
        memory={"reinforcement": "credited", "results": [{"memory_key": "a"}]},
        _memory_hits=[_hit("a")],
        _private_hits=[],
    )
    assert served_reads.search_query_keys(inp, credited) == [("n", "a")]


def test_ask_and_procedure_match_record_what_they_return() -> None:
    inp = SimpleNamespace(namespace="n", reinforce=True)
    assert served_reads.ask_keys(inp, SimpleNamespace(results=[_hit("a")])) == [("n", "a")]
    match = SimpleNamespace(memory_key="p", namespace="")
    assert served_reads.procedure_keys(inp, SimpleNamespace(matches=[match])) == [("n", "p")]


@pytest.mark.parametrize(
    ("agent", "consumer"),
    [
        ("*", "loom-ui"),  # the dashboard
        ("*", "loom-assistant"),  # the assistant
        ("latency-bench", "codex"),  # a bench label on the agent
        ("codex", "eval-w8"),  # a bench label on the consumer
        ("*", ""),  # a sentinel agent with no named consumer: a probe
        ("-", ""),
    ],
)
def test_reads_that_are_not_an_agents_record_nothing(
    written: list[dict[str, Any]], agent: str, consumer: str
) -> None:
    out = SimpleNamespace(results=[_hit("a")])
    _run(_wrapped(served_reads.ask_keys, out), _search_input(agent=agent), consumer=consumer)
    assert written == []


def test_a_sentinel_agent_with_a_named_consumer_records_the_consumer(
    written: list[dict[str, Any]],
) -> None:
    """`*` is the SDK's and MCP's cross-agent read and a pack's own: the named consumer
    behind it is who read, so the inspector's "Served to" can name it."""
    out = SimpleNamespace(results=[_hit("a")])
    _run(_wrapped(served_reads.ask_keys, out), _search_input(agent="*"), consumer="codex")
    assert [w["agent"] for w in written] == ["codex"]


def test_a_failing_key_read_never_fails_the_answer(written: list[dict[str, Any]]) -> None:
    def broken(_i: Any, _o: Any) -> list[tuple[str, str]]:
        raise RuntimeError("boom")

    out = SimpleNamespace(results=[])
    assert _run(_wrapped(broken, out), _search_input()) is out
    assert written == []


def _answers() -> dict[str, tuple[Any, Any]]:
    """Per agent read op: a real input, and a real answer whose recorded key is `k`."""
    from server.memory.api.models_ask import MemoryAskInput, MemoryAskOutput
    from server.memory.api.models_context import ContextPackInput, ContextPackOutput
    from server.memory.api.models_for_file import MemoryForFileInput, MemoryForFileOutput
    from server.memory.api.models_lifecycle import MemoryStackInput, MemoryStackOutput
    from server.memory.api.models_loom_search import SearchInput
    from server.memory.api.models_procedure import ProcedureMatchInput, ProcedureMatchOutput
    from server.memory.api.models_search import MemorySearchInput, MemorySearchOutput

    search = MemorySearchOutput(results=[_real_hit("k")], embedding_model="e")
    pack = ContextPackOutput(rendered="", sections={}, section_count=0, token_budget=1)
    pack._served_rows = [("n", "k")]
    for_file = MemoryForFileOutput(
        path="a.py",
        total=1,
        hits=[],
        printed=[{"namespace": "n", "memory_key": "k", "line": "- k: v"}],
    )
    stack = MemoryStackOutput.model_validate(
        {
            "entries": [{"section": "pinned", "memory_key": "k", "tokens": 1}],
            "tokens_used": 1,
            "tokens_budget": 10,
            "truncated": False,
            "section_counts": {},
        }
    )
    match = ProcedureMatchOutput.model_validate(
        {
            "matches": [
                {
                    "name": "p",
                    "situation": "s",
                    "steps": [],
                    "similarity": 0.9,
                    "memory_key": "k",
                    "namespace": "n",
                }
            ]
        }
    )
    ident = {"org": "o", "namespace": "n", "agent": "codex"}
    return {
        "memory.search": (MemorySearchInput(**ident, query="q"), search),
        "search.query": (SearchInput(**ident, query="q"), _query_out(search)),
        "context.pack": (ContextPackInput(**ident, query="q"), pack),
        "memory.stack": (MemoryStackInput(**ident), stack),
        "memory.ask": (
            MemoryAskInput(**ident, query="q"),
            MemoryAskOutput(answer="", results=[_real_hit("k")]),
        ),
        "procedure.match": (ProcedureMatchInput(**ident, situation="s"), match),
        "memory.for_file": (MemoryForFileInput(org="o", namespace="n", path="a.py"), for_file),
    }


@pytest.mark.parametrize(
    "name",
    [
        "memory.search",
        "search.query",
        "context.pack",
        "memory.stack",
        "memory.ask",
        "procedure.match",
        "memory.for_file",
    ],
)
def test_each_agent_read_op_records_what_its_answer_returned(
    monkeypatch: pytest.MonkeyPatch, written: list[dict[str, Any]], name: str
) -> None:
    """Through the registered op's own handler, its answer stood in: the op records the
    key its answer returned (memory.for_file, with no agent, under the consumer)."""
    from server.operations.registry import OPERATIONS_BY_NAME

    input, answer = _answers()[name]

    async def _answer(_input: Any) -> Any:
        return answer

    handler = OPERATIONS_BY_NAME[name].handler
    monkeypatch.setattr(handler, "__wrapped__", _answer)
    assert _run(handler, input) is answer
    assert [w["ns_keys"] for w in written] == [{"n": ["k"]}]


def _continued_recall_ops() -> list[str]:
    """The recall ops a cut continues by replaying the call (`ReplyResume`)."""
    from server.operations.registry import OPERATIONS_BY_NAME
    from server.operations.reply_shape import ReplyResume

    ops = OPERATIONS_BY_NAME
    return [n for n in served_reads.RECALL_OPS if issubclass(ops[n].input_model, ReplyResume)]


@pytest.mark.parametrize("name", _continued_recall_ops())
def test_a_continued_call_records_no_key_its_first_page_recorded(
    monkeypatch: pytest.MonkeyPatch, written: list[dict[str, Any]], name: str
) -> None:
    """A `next` replays the call from the position earlier pages served, a `reply_offset`
    past 0 or characters into the item there: the first page wrote a served row for every
    key of the answer, so a later page writes none. A `reply_offset` of 0 alone names no
    position, so its call writes the row a first call does."""
    from server.operations.registry import OPERATIONS_BY_NAME

    input, answer = _answers()[name]

    async def _answer(_input: Any) -> Any:
        return answer

    handler = OPERATIONS_BY_NAME[name].handler
    monkeypatch.setattr(handler, "__wrapped__", _answer)
    _run(handler, input)
    assert [w["ns_keys"] for w in written] == [{"n": ["k"]}]
    written.clear()
    for later in ({"reply_offset": 1}, {"reply_offset": 0, "reply_item_offset": 40}):
        assert _run(handler, input.model_copy(update=later)) is answer
    assert written == []
    assert _run(handler, input.model_copy(update={"reply_offset": 0})) is answer
    assert [w["ns_keys"] for w in written] == [{"n": ["k"]}]


def test_a_recall_op_continues_by_replay() -> None:
    # The test above runs over at least one op.
    assert _continued_recall_ops()


def test_a_cut_search_walked_to_its_parked_page_records_each_key_once(
    monkeypatch: pytest.MonkeyPatch, written: list[dict[str, Any]]
) -> None:
    """A reply budget's cut of a `memory.search` answer parks the hits it dropped, and the
    cut's `next` reads them as a page: the first call wrote a served row for every hit of
    its answer, so neither that page nor a page of its own cut writes one again. A page of
    the ranked tail, whose hits the first answer never held, records them."""
    from server.memory.api.models_search import MemorySearchInput
    from server.memory.app import search as h
    from server.memory.app import search_pages
    from server.memory.app.search import guidance
    from server.transport.reply_budget import PARKERS
    from tests.unit._memory_search_pkg import patch_handler_name
    from tests.unit._search_pages_fakes import (
        PageStore,
        callers_namespaces,
        cut_answer,
        search_hit,
    )

    async def heads(keys: list[Any]) -> dict[Any, dict[str, Any]]:
        return {key: {"version": 7, "status": "active"} for key in keys}

    store = PageStore()
    monkeypatch.setattr(search_pages, "get_client", lambda: store)
    patch_handler_name(monkeypatch, "get_client", lambda: store)
    monkeypatch.setattr(guidance, "guidance_heads", heads)
    monkeypatch.setattr(guidance, "judged_heads", heads)
    callers_namespaces(monkeypatch, ["n"])
    search = served_reads.records_served(served_reads.search_keys)
    first = cut_answer("a", "b", "c", "d")
    call = MemorySearchInput(org="o", namespace="n", agent="codex", query="q", top_k=4)

    async def answer(_input: Any) -> Any:
        return first

    def park(out: Any, call: Any, kept: int) -> MemorySearchInput:
        dropped = [hit.model_dump() for hit in out.results[kept:]]
        cut = asyncio.run(PARKERS["memory.search"](out, None, call)(dropped, kept))
        assert cut is not None
        return MemorySearchInput(**cut.arguments)

    _run(search(answer), call)
    second_call = park(first, call, 1)
    second = _run(search(h.handle_memory_search), second_call)
    third = _run(search(h.handle_memory_search), park(second, second_call, 1))
    assert [[hit.memory_key for hit in out.results] for out in (second, third)] == [
        ["b", "c", "d"],
        ["c", "d"],
    ]
    assert [w["ns_keys"] for w in written] == [{"n": ["a", "b", "c", "d"]}]

    written.clear()
    tail = search_pages.encode_page(
        query="q",
        top_k=4,
        candidates_total=2,
        tail=[search_hit("e", 0.5, ns="n")],
        namespaces_searched=["n"],
        namespaces_skipped=[],
    )
    key = search_pages.page_blob_key(tail)
    store.by_key[key] = tail
    page = {**call.model_dump(exclude_unset=True), "page": search_pages.make_handle(key, 0)}
    _run(search(h.handle_memory_search), MemorySearchInput(**page))
    assert [w["ns_keys"] for w in written] == [{"n": ["e"]}]


def _records_served(handler: Any) -> bool:
    """True when `records_served` is among the handler's wrappers (a wrapper keeps the
    handler's name, so it is told by the file its code is in)."""
    while handler is not None:
        # A handler that is a callable object has no code of its own.
        code = getattr(handler, "__code__", None)
        if code is not None and code.co_filename == served_reads.__file__:
            return True
        handler = getattr(handler, "__wrapped__", None)
    return False


def test_recall_ops_are_the_ops_whose_handler_records_a_served_day() -> None:
    """A count of recall reads over the read record names `RECALL_OPS`. Fails when an op
    whose handler records a served day is missing from it, so its reads would count for
    days and not for readers, or when it names an op that records none."""
    from server.operations.registry import OPERATIONS_BY_NAME

    wrapped = {name for name, op in OPERATIONS_BY_NAME.items() if _records_served(op.handler)}
    assert wrapped == set(served_reads.RECALL_OPS)
    assert len(served_reads.RECALL_OPS) == len(set(served_reads.RECALL_OPS)) == 7


def test_key_lookups_and_own_use_searches_record_nothing() -> None:
    """A key lookup is the agent naming a key it knows; decision.precedents and
    memory.apply search for their own use: `records_served` wraps none of them."""
    from server.operations.registry import OPERATIONS_BY_NAME

    assert _records_served(OPERATIONS_BY_NAME["memory.search"].handler)
    for name in (
        "memory.get",
        "memory.bulk_get",
        "memory.list",
        "decision.precedents",
        "memory.apply",
    ):
        assert not _records_served(OPERATIONS_BY_NAME[name].handler), name


def test_an_evaluation_ask_records_nothing() -> None:
    inp = SimpleNamespace(namespace="n", reinforce=False)
    assert served_reads.ask_keys(inp, SimpleNamespace(results=[_hit("a")])) == []


# ---------------------------------------------------------------- the real wire models


def _real_hit(key: str, ns: str = "", parent: str = "") -> Any:
    from server.memory.api.models_search import _MemorySearchHit

    return _MemorySearchHit(
        memory_key=key,
        memory_type="semantic",
        content_excerpt="x",
        distance=0.1,
        similarity=0.9,
        namespace=ns,
        parent_memory_key=parent,
    )


def test_each_extractor_reads_its_ops_real_models() -> None:
    """A renamed field would make `records_served` log and record nothing, with every
    stand-in test green; these run the extractors on the models the ops answer with."""
    from server.memory.api.models_ask import MemoryAskInput, MemoryAskOutput
    from server.memory.api.models_loom_search import SearchInput
    from server.memory.api.models_procedure import ProcedureMatchInput, ProcedureMatchOutput
    from server.memory.api.models_search import MemorySearchInput, MemorySearchOutput

    search_in = MemorySearchInput(org="o", namespace="n", query="q")
    # a chunk hit records its parent fact, the stored row
    chunk = _real_hit("chunk:s1:3", parent="long_fact")
    search_out = MemorySearchOutput(
        results=[_real_hit("a"), _real_hit("b", "m"), chunk], embedding_model="e"
    )
    assert served_reads.search_keys(search_in, search_out) == [
        ("n", "a"),
        ("m", "b"),
        ("n", "long_fact"),
    ]

    ask_in = MemoryAskInput(org="o", namespace="n", query="q")
    ask_out = MemoryAskOutput(answer="", results=[_real_hit("a")])
    assert served_reads.ask_keys(ask_in, ask_out) == [("n", "a")]

    match_in = ProcedureMatchInput(org="o", namespace="n", situation="s")
    match_out = ProcedureMatchOutput.model_validate(
        {
            "matches": [
                {
                    "name": "p",
                    "situation": "s",
                    "steps": [],
                    "similarity": 0.9,
                    "memory_key": "proc",
                    "namespace": "n",
                }
            ]
        }
    )
    assert served_reads.procedure_keys(match_in, match_out) == [("n", "proc")]

    from server.memory.api.models_lifecycle import MemoryStackInput, MemoryStackOutput

    stack_in = MemoryStackInput(org="o", namespace="n", agent="w")
    stack_out = MemoryStackOutput.model_validate(
        {
            "entries": [
                {"section": "pinned", "memory_key": "pin", "tokens": 1},
                {"section": "profile", "memory_key": "role", "tokens": 1},
            ],
            "tokens_used": 2,
            "tokens_budget": 10,
            "truncated": False,
            "section_counts": {},
        }
    )
    assert served_reads.stack_keys(stack_in, stack_out) == [("n", "pin")]

    query_in = SearchInput(org="o", namespace="n", query="q")
    query_out = _query_out(search_out)
    assert served_reads.search_query_keys(query_in, query_out) == [
        ("n", "a"),
        ("m", "b"),
        ("n", "long_fact"),
    ]


def test_a_narrowed_reader_records_under_its_own_scope(
    monkeypatch: pytest.MonkeyPatch, written: list[dict[str, Any]]
) -> None:
    """The funnel then picks the newest copy inside the reader's scope, the row it could
    have been served, never another user's."""
    from server.identity.domain.read_scope import ReadFilters

    own = ReadFilters(scope="own_user", user_id="u1", session_id=None)
    monkeypatch.setattr(served_reads, "request_scope", lambda: own)
    out = SimpleNamespace(results=[_hit("a")])
    _run(_wrapped(served_reads.ask_keys, out), _search_input())
    assert [w["scope"] for w in written] == [own]


def test_an_op_whose_input_names_no_agent_records_its_named_consumer(
    written: list[dict[str, Any]],
) -> None:
    """memory.for_file's input has no `agent`: the named consumer is who read, and with
    none named the read records nothing, as a sentinel agent with no consumer does."""
    out = SimpleNamespace(printed=[SimpleNamespace(namespace="n", memory_key="rule")])
    inp = SimpleNamespace(org="o", namespace="n")
    _run(_wrapped(served_reads.printed_rows, out), inp, consumer="claude-code")
    assert [(w["ns_keys"], w["agent"]) for w in written] == [({"n": ["rule"]}, "claude-code")]
    written.clear()
    _run(_wrapped(served_reads.printed_rows, out), inp, consumer="")
    assert written == []


def test_hit_row_reads_a_search_hit_and_a_wire_dict_alike() -> None:
    from server.memory.domain.search_types import hit_row

    chunk = {"memory_key": "chunk:s:1", "parent_memory_key": "fact", "namespace": ""}
    assert hit_row(chunk, "n") == ("n", "fact")
    assert hit_row(SimpleNamespace(memory_key="k", namespace="m"), "n") == ("m", "k")
