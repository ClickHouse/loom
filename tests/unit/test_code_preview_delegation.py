"""An implementation preview can replace a documented forwarding function."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from textwrap import indent
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from clickhouse_connect.driver.exceptions import DatabaseError

from server.code.app.search import pipeline, preview
from server.code.app.search.state import CodeSearchResult, _SearchState
from server.code.domain.extract.lang_python import parse_python
from server.code.domain.extract.py_decorated_chunks import python_chunks
from server.code.domain.index.question_kind import question_kind
from server.code.domain.units import CodeUnit
from server.core.errors import BACKEND_NOT_NOW

_QUERY = "how does queued message delivery work"
_DOC = (
    "Deliver a message to the selected queue and return a receipt for tracking its progress.\n"
    "Delivery waits for space before accepting a new message."
)
_FORWARD = """with Sender(channel) as sender:
    with sender.send(message) as receipt:
        yield receipt"""


def _function(path, source):
    parsed = parse_python("src/" + path + ".py", source.encode())
    single = next(c for c in python_chunks(parsed, max_chars=6000) if c.kind == "function")
    return CodeUnit(
        unit_id=path,
        path=single.path,
        symbol=single.scope,
        kind=single.kind,
        start_line=single.start_line,
        end_line=single.end_line,
        body=single.content,
        via="both",
        score=0.02,
    )


@pytest.fixture
def page(monkeypatch):
    send = f'''def send(self, message):
    """
{indent(_DOC, "    ")}
    """
    return self.channel.push(message)
'''
    wrapper = f'''@contextmanager
def send(channel, message):
    """
{indent(_DOC, "    ")}
    """
{indent(_FORWARD, "    ")}
'''
    units = [
        _function("sender", "class Sender:\n" + indent(send, "    ")),
        _function("public", wrapper),
        _function("queue", "def enqueue(message):\n    return write(message)\n"),
        _function("payload", "class Message:\n    def encode(self):\n        return self.data\n"),
    ]
    reads = []

    async def gather(repo, org, ns, state, *, query, **kwargs):
        state.work["question_kind"] = question_kind(query)

    async def verify(repo, org, ns, spans, extents, budget, reader):
        reads.append([r.path for r in spans])
        return False

    monkeypatch.setattr(preview, "_verify", verify)
    monkeypatch.setattr(
        preview, "repo_for_namespace", lambda *_: SimpleNamespace(path_prefixes=("src/",))
    )
    monkeypatch.setattr(pipeline, "_gather_legs", gather)
    monkeypatch.setattr(pipeline, "_fuse", lambda *_: (units, "rrf"))
    monkeypatch.setattr(pipeline, "_calibrate", lambda *_, **__: True)
    monkeypatch.setattr(pipeline, "_rank_units", AsyncMock(return_value=units))

    async def run(*, query=_QUERY, bodies="preview", **kwargs):
        result = await pipeline.search(None, "org", "ns", query=query, bodies=bodies, **kwargs)
        if bodies == "preview":
            assert reads.pop() == [u.path for u in result.units]
            assert not reads and len(result.units) <= 3
        return result

    return units, run


async def test_preview_keeps_the_method_and_shows_the_queried_owner(page):
    units, run = page
    result = await run(top_k=4)
    assert [u.unit_id for u in result.units] == ["sender", "queue", "payload"]
    assert [u.score for u in result.units] == [units[i].score for i in (0, 2, 3)]
    assert result.retrieval_work["preview_delegates"] == 1


@pytest.mark.parametrize(
    "case",
    [
        "name",
        "docs",
        "receiver",
        "target",
        "package",
        "short",
        "missing",
        "wrapped",
        "comment",
        "owner",
        "via",
        "outside",
        "test",
        "large",
    ],
)
async def test_preview_keeps_unproven_wrappers_and_rejects_unsafe_replacements(page, case):
    units, run = page
    wrapper, candidate = units[1], units[3]
    if case == "name":
        wrapper.symbol = "src.public::deliver"
    elif case == "docs":
        wrapper.body = wrapper.body.replace("progress", "status")
    elif case == "receiver":
        wrapper.body = wrapper.body.replace("sender.send", "other.send")
    elif case == "target":
        wrapper.body = wrapper.body.replace("Sender(channel)", "Source(channel)")
    elif case == "package":
        units[0].symbol = "other.sender::Sender::send"
    elif case == "short":
        for unit in units[:2]:
            for line in _DOC.splitlines():
                unit.body = unit.body.replace(line, "A brief description")
    elif case == "missing":
        candidate.body = ""
    elif case == "wrapped":
        wrapper.body = wrapper.body.replace("yield receipt", "yield transform(receipt)")
    elif case == "comment":
        wrapper.body = wrapper.body.replace("with sender.send", "# with sender.send")
    elif case == "owner":
        candidate.symbol = "src.payload::Header::encode"
    elif case == "via":
        candidate.via = "vector"
    elif case == "outside":
        candidate.path = "private/payload.py"
    elif case == "test":
        candidate.path = "src/tests/test_payload.py"
    else:
        wrapper.body = " " * 10_000 + wrapper.body
    result = await run()
    assert [u.unit_id for u in result.units] == ["sender", "public", "queue"]


@pytest.mark.parametrize(
    "args",
    [
        {"query": "where is the public API for queued message delivery"},
        {"query": "where is the send method for queued message delivery"},
        {"query": "verify queued message delivery"},
        {"query": "how does Sender.send() deliver a message"},
        {"query": "where are the tests for queued message delivery"},
        {"top_k": 3},
        {"path_prefix": "src/"},
        {"legs": "vector"},
        {"bodies": "none"},
        {"bodies": "paths"},
        {"query": "where is queued message delivery documented"},
        {"user_recent_dirs": ["src"]},
        {"exclude_unit_ids": ["other"]},
        {"bodies": "auto"},
    ],
)
async def test_preview_preserves_other_search_intents_and_the_page_boundary(page, args):
    _, run = page
    result = await run(**args)
    assert [u.unit_id for u in result.units[:3]] == ["sender", "public", "queue"]


async def test_preview_keeps_the_original_three_when_the_new_card_cannot_fit(page):
    units, run = page
    budget = (await run(top_k=3)).tokens_returned
    units[3].path = "src/" + "x" * 150 + ".py"
    result = await run(top_k=4, token_budget=budget)
    assert [u.unit_id for u in result.units] == ["sender", "public", "queue"]
    assert result.tokens_returned == budget


async def test_direct_return_can_free_the_last_slot_for_a_different_owner(page):
    units, run = page
    doc = "Open the requested record from the archive, using its stored key to look up the current version."
    units[0] = _function(
        "storage",
        f'''class Archive:
    def fetch(self, key):
        """{doc}"""
        return self.backend.lookup(key)
''',
    )
    units[1], units[2] = (
        units[2],
        _function(
            "access",
            f'''def fetch(path, key):
    """{doc}"""
    with Archive(path) as storage:
        return storage.fetch(key)
''',
        ),
    )
    units[3] = _function(
        "records", "class Record:\n    def decode(self):\n        return self.value\n"
    )
    result = await run(query="how does record decoding work", top_k=4)
    assert [u.unit_id for u in result.units] == ["storage", "queue", "records"]
    assert not result.preview_terms


@pytest.mark.parametrize("protected", ["reranked", "history", "votes", "definitions", "partial"])
async def test_preview_respects_protected_rankings(page, monkeypatch, protected):
    units, run = page

    async def rank(repo, org, ns, state, *args, **kwargs):
        if protected == "reranked":
            state.reranked = frozenset({"public"})
        elif protected == "history":
            state.history_units = [units[1]]
        elif protected == "votes":
            state.history_rows = [{"chunk_id": "public"}]
            state.history_stats = {"skipped": "", "prs": 1, "files": 1}
            state.use_history = True
        elif protected == "definitions":
            state.definition_rows = [{"chunk_id": "public"}]
        else:
            state.result.legs_timed_out = ["vector"]
        return units

    monkeypatch.setattr(pipeline, "_rank_units", rank)
    result = await run()
    if protected == "votes":
        assert result.route == "hybrid+history"
    assert [u.unit_id for u in result.units] == ["sender", "public", "queue"]


_QUEUE_QUESTION = "A job arrives while all workers are busy. Where is it put on the queue?"
_TWO_PLACES = (
    "Trace a queued job through the scheduler. "
    "Where does it enter the queue, and where is it dispatched?"
)


@pytest.fixture
def queue_page(page):
    units, run = page
    units[:] = [
        CodeUnit(
            unit_id=path,
            path=f"src/{path}",
            start_line=rank,
            end_line=rank + 2,
            via="both",
            score=1 / rank,
            kind="function",
        )
        for rank, path in enumerate(
            ("enqueue_test.go", "dispatch_test.go", "queue_test.go", "enqueue.go", "queue.go"),
            start=1,
        )
    ]
    return units, run


_FILES = "Which file handles dispatch and which file saves the receipt?"


@pytest.fixture
def dispatch_page(queue_page):
    units, run = queue_page
    for u, path, symbol in zip(
        units,
        ["dispatch.go", "jobs_test.go", "about.go", "save.go", "check.go"],
        ["jobs::Dispatch", "jobs::TestDispatch", "", "jobs::saveReceipt", "jobs::checkQueue"],
        strict=True,
    ):
        u.path, u.symbol = "src/" + path, symbol
    units[2].kind = "other"
    return units, run


@pytest.mark.parametrize(
    "query",
    [
        _FILES,
        "Trace the dispatch process. Which file schedules a job and which saves its receipt?",
        "Which file handles dispatch and which implements the save of its receipt?",
    ],
)
async def test_preview_can_use_a_duplicate_test_slot_for_the_second_file(dispatch_page, query):
    units, run = dispatch_page
    result = await run(query=query)
    assert [u.path for u in result.units] == [units[i].path for i in (0, 2, 3)]
    assert [u.score for u in result.units] == [units[i].score for i in (0, 2, 3)]
    assert result.preview_pair is None


@pytest.mark.parametrize(
    "query",
    [
        "Which file handles dispatch?",
        "Which file handles dispatch and which tests the receipt?",
        "Which file exercises dispatch with a fake queue and which file saves the receipt?",
        "Which file checks dispatch against expected output and which file saves the receipt?",
        "Which file exercises dispatch and which file saves the receipt?",
        "Which file checks dispatch and which file saves the receipt?",
        "Which file stubs dispatch and which file saves the receipt?",
        "Which file prevents dispatch and which file saves the receipt?",
        "Which file handles dispatch under load and which file saves the receipt?",
        "Which file handles dispatch and which documents the receipt?",
        "Which file handles dispatch or which saves the receipt?",
        "Which file handles dispatch and which saves the receipt instead of saving it?",
        "Which file handles dispatch and which file skips the receipt?",
        "Which file handles dispatch and which file omits the receipt?",
        "Which file handles dispatch and which file cannot save the receipt?",
        "Which file handles dispatch and which file deletes the receipt?",
        "Which file handles dispatch and which field contains the receipt?",
        "Which file handles dispatch and which file asserts the receipt was saved?",
        "Which file handles dispatch and which file asserts the receipt?",
        "Which file handles dispatch and which saves the invoice?",
        "Which file handles dispatch and which implements the save of its invoice?",
        "Which file handles dispatch and which implements the save?",
        "Which file handles dispatch and which implements the save of its receipt or invoice?",
        "Which file accepts the message and which saves the receipt?",
        "Which file handles dispatch and which saves the receipt and sends a message?",
        "Which file handles dispatch and which saves the receipt in src/save.go?",
        "Which file handles dispatch and which saves the receipt in jobs_test.go?",
    ],
)
async def test_a_test_keeps_its_slot_for_other_intents(dispatch_page, query):
    units, run = dispatch_page
    result = await run(query=query)
    assert [u.path for u in result.units] == [u.path for u in units[:3]]


@pytest.mark.parametrize(
    ("slot", "field", "value"),
    [
        (0, "via", "vector"),
        (0, "kind", "other"),
        (1, "symbol", "jobs::TestDispatchError"),
        (1, "via", "lexical"),
        (1, "path", "src/other/job_test.go"),
        (1, "kind", "other"),
        (2, "kind", "function"),
        (3, "symbol", "jobs::deleteReceipt"),
        (3, "symbol", "jobs::loadReceipt"),
        (3, "symbol", "jobs::receiptExists"),
        (3, "symbol", "jobs::canSaveReceipt"),
        (3, "symbol", "jobs::isSaveReceiptEnabled"),
        (3, "path", "src/nested/save.go"),
        (3, "path", "src/save_test.go"),
        (3, "path", "src/save.ts"),
        (3, "via", "vector"),
        (3, "kind", "class"),
        (4, "symbol", "jobs::Other::dispatch"),
    ],
)
async def test_a_mirror_requires_both_rankings_and_the_same_package(
    dispatch_page, slot, field, value
):
    units, run = dispatch_page
    setattr(units[slot], field, value)
    result = await run(query=_FILES)
    assert [u.path for u in result.units] == [u.path for u in units[:3]]


@pytest.mark.parametrize(
    ("symbol", "chosen"),
    [
        ("saveOrderAddr", True),
        ("saveAd", False),
        ("saveOrderTotal", False),
        ("loadOrderAddr", False),
    ],
)
async def test_a_compound_name_needs_the_action_and_object(dispatch_page, symbol, chosen):
    units, run = dispatch_page
    units[3].symbol = "jobs::" + symbol
    units[0].body = "func Dispatch(order Order) { saveOrderAddr(order.address) }"
    units[3].body = "func saveOrderAddr(addr Address) { store.Write(addr) }"
    result = await run(
        query="Which file handles dispatch and which implements the save of the order address?"
    )
    assert [u.path for u in result.units] == [
        units[i].path for i in ((0, 2, 3) if chosen else (0, 1, 2))
    ]


@pytest.mark.parametrize(
    ("symbol", "question"),
    [
        ("saveBillingAddress", "implements the save of the shipping address"),
        ("saveFile", "saves the filename"),
        ("saveOrderAddr", "implements the save of the order address"),
        ("saveOrderAddress", "implements the save of the order address, including contacts"),
    ],
)
async def test_a_compound_object_needs_evidence_beyond_a_prefix(dispatch_page, symbol, question):
    units, run = dispatch_page
    units[3].symbol = "jobs::" + symbol
    units[0].body = "func Dispatch(order Order) { saveOrderAddr(order.shipping) }"
    units[3].body = "func saveOrderAddr(addr Address) { store.Write(addr) }"
    result = await run(query="Which file handles dispatch and which " + question + "?")
    assert [u.path for u in result.units] == [u.path for u in units[:3]]


@pytest.mark.parametrize(
    "statement",
    [
        "// TODO: saveOrderAddr(order.address)\n send(order)",
        "/* saveOrderAddr(order.address) */ send(order)",
        'log("saveOrderAddr(order.address)")',
        "log(`example\nsaveOrderAddr(order.address)\n`)",
        "other.saveOrderAddr(order.address)",
        "other. saveOrderAddr(order.address)",
        "saveOrderAddr(order.address.postcode)",
        "saveOrderAddr(order.address.X)",
        "saveOrderAddr(order.address.Address)",
        "saveOrderAddr(order.billing) // address\n",
    ],
)
async def test_an_example_cannot_substitute_for_an_actual_call(dispatch_page, statement):
    units, run = dispatch_page
    units[3].symbol = "jobs::saveOrderAddr"
    units[0].body = f"func Dispatch(order Order) {{ {statement} }}"
    units[3].body = "func saveOrderAddr(addr Address) { store.Write(addr) }"
    result = await run(
        query="Which file handles dispatch and which implements the save of the order address?"
    )
    assert [u.path for u in result.units] == [u.path for u in units[:3]]


@pytest.mark.parametrize("kind", ["method", "parameter", "local", "package"])
async def test_the_call_must_reach_a_package_function(dispatch_page, kind):
    units, run = dispatch_page
    units[3].symbol = "jobs::saveOrderAddr"
    units[0].body = "func Dispatch(order Order) { saveOrderAddr(order.address) }"
    units[3].body = "func saveOrderAddr(addr Address) { store.Write(addr) }"
    if kind == "package":
        units[3].symbol = "main::saveOrderAddr"
    elif kind == "method":
        units[3].symbol = "jobs::Store::saveOrderAddr"
        units[3].body = "func (s Store) saveOrderAddr(addr Address) { s.write(addr) }"
    elif kind == "parameter":
        units[
            0
        ].body = "func Dispatch(order Order, saveOrderAddr func(Address)) { saveOrderAddr(order.address) }"
    else:
        units[
            0
        ].body = "func Dispatch(order Order) { saveOrderAddr := other.save; saveOrderAddr(order.address) }"
    result = await run(
        query="Which file handles dispatch and which implements the save of the order address?"
    )
    assert [u.path for u in result.units] == [u.path for u in units[:3]]


@pytest.mark.parametrize(
    ("argument", "chosen"),
    [("billingAddress", False), ("invoiceAddr", False), ("shippingAddress", True)],
)
async def test_the_qualifier_belongs_to_the_argument(dispatch_page, argument, chosen):
    units, run = dispatch_page
    units[0].symbol = "jobs::Order::Dispatch"
    units[
        0
    ].body = (
        f"func (o Order) Dispatch() {{ validate(o.shippingAddress); saveOrderAddr(o.{argument}) }}"
    )
    units[3].symbol = "jobs::saveOrderAddr"
    units[3].body = "func saveOrderAddr(addr Address) { store.Write(addr) }"
    result = await run(
        query="Which file handles dispatch and which implements the save of the shipping address?"
    )
    assert [u.path for u in result.units] == [
        units[i].path for i in ((0, 2, 3) if chosen else (0, 1, 2))
    ]


@pytest.mark.parametrize(
    ("note", "chosen"),
    [
        ("// Save the active order address.", True),
        ("// Check the active order address.", False),
        ("// Do not save the active order address.", False),
        ("// Save the archived address before setting the active flag.", False),
        ("// This skips the save of the active order address.", False),
        ("// Process the dispatch with a save of the active order's address.", True),
        ("// Save the archived order address.", False),
        ("// Save the active order address.\n    check(old)", False),
    ],
)
async def test_a_short_argument_needs_an_adjacent_explanation(dispatch_page, note, chosen):
    units, run = dispatch_page
    units[0].symbol = "jobs::Order::Dispatch"
    units[0].body = f"func (o Order) Dispatch() {{\n    {note}\n    saveOrderAddr(o.orderAddr)\n}}"
    units[0].end_line = units[0].start_line + units[0].body.count("\n")
    units[3].symbol = "jobs::saveOrderAddr"
    units[3].body = "func saveOrderAddr(addr Address) { store.Write(addr) }"
    result = await run(
        query="Which file handles dispatch and which implements the save of the active address?"
    )
    assert [u.path for u in result.units] == [
        units[i].path for i in ((0, 2, 3) if chosen else (0, 1, 2))
    ]


@pytest.mark.parametrize("valid", [True, False])
async def test_abbreviated_helper_rechecks_only_the_two_indexed_locations(dispatch_page, valid):
    from server.code.app.search.state import CodeSearchResult

    units, _ = dispatch_page
    units[3].symbol = "jobs::saveOrderAddr"
    rows = [_indexed(units[i]) for i in (0, 3)]
    rows[0]["content"] = "func Dispatch(order Order) { saveOrderAddr(order.address) }"
    rows[1]["content"] = "func saveOrderAddr(addr Address) { store.Write(addr) }"
    if not valid:
        rows[1]["start_line"] += 1
    lookup = AsyncMock(return_value=rows)
    repo = SimpleNamespace(chunks_by_keys=lookup)
    pair = preview._file_pair(
        "Which file handles dispatch and which implements the save of the order address?", "local"
    )
    assert pair
    result = CodeSearchResult(preview_pair=pair)
    await preview.serve_preview(repo, "org", "ns", result, units, 0, paths_only=False)
    lookup.assert_awaited_once_with(
        "org", "ns", "local", [(units[i].path, units[i].unit_id) for i in (0, 3)]
    )
    assert [u.path for u in result.units] == [
        units[i].path for i in ((0, 2, 3) if valid else (0, 1, 2))
    ]
    assert all(not u.body for u in units + result.units)


async def test_a_mirror_cannot_move_a_file_across_the_page_or_budget(dispatch_page):
    units, run = dispatch_page
    page = await run(query=_FILES, top_k=3)
    assert [u.path for u in page.units] == [u.path for u in units[:3]]
    units[3].path = "src/" + "x" * 250 + ".go"
    result = await run(query=_FILES, token_budget=page.tokens_returned)
    assert [u.path for u in result.units] == [u.path for u in units[:3]]


_TRACE = "A job needs a receipt. Trace QueueBatch from intake through dispatch to storage."


@pytest.fixture
def trace_page(queue_page, monkeypatch):
    units, run = queue_page
    for unit, (path, symbol) in zip(
        units,
        [
            ("queue.go", "jobs::Queue::QueueBatch"),
            ("queue_test.go", "jobs::TestQueueBatch"),
            ("worker.go", "jobs::Worker::Dispatch"),
            ("store.go", ""),
            ("store.go", "jobs::Storage::Write"),
        ],
        strict=True,
    ):
        unit.unit_id = str(unit.start_line)
        unit.path = "src/" + path
        unit.symbol = symbol
        unit.kind = "function" if symbol else "other"
    definitions = [
        {
            "chunk_id": units[0].unit_id,
            "path": units[0].path,
            "scope": units[0].symbol,
            "kind": units[0].kind,
            "start_line": units[0].start_line,
            "end_line": units[0].end_line,
        }
    ]

    async def rank(repo, org, ns, state, *args, **kwargs):
        state.definition_rows = definitions
        return units

    monkeypatch.setattr(pipeline, "_rank_units", rank)
    return units, run, definitions


@pytest.mark.parametrize(
    "query", [_TRACE, "Trace QueueBatch from intake through dispatch to output using storage."]
)
async def test_trace_keeps_the_named_function_and_the_next_distinct_implementation(
    trace_page, query
):
    units, run, _ = trace_page
    result = await run(query=query)
    assert [u.path for u in result.units] == [units[i].path for i in (0, 2, 4)]
    assert [u.pointer for u in result.units] == [units[i].pointer for i in (0, 2, 4)]
    assert [u.score for u in result.units] == [units[i].score for i in (0, 2, 4)]
    assert "preview_delegates" not in result.retrieval_work
    assert not result.preview_trace


@pytest.mark.parametrize(
    "query",
    [
        "Trace QueueBatch from intake through dispatch to output, leaving out storage.",
        "Trace QueueBatch from intake through dispatch to output leaving storage out.",
        "Trace QueueBatch from intake through dispatch to storage, and show where its checks live.",
        "Trace QueueBatch from intake through dispatch to storage, then explain why the queue stalls.",
        "Trace QueueBatch from intake through dispatch to storage then show failures.",
        "Trace QueueBatch from intake through dispatch to storage and explain retries.",
        "Show the retry loop. Trace QueueBatch from intake through dispatch to output.",
        "Where do the checks live? Trace QueueBatch from intake through dispatch to output.",
        "Do not include storage. Trace QueueBatch from intake through dispatch to output.",
        "Don't show storage. Trace QueueBatch from intake through dispatch to output.",
        "Trace QueueBatch from intake through dispatch to output, excluding storage.",
        "Trace QueueBatch from intake through dispatch to output, skipping storage.",
        "Trace QueueBatch from intake through dispatch to output but not storage.",
        "Trace QueueBatch from intake through dispatch to output without a write.",
        "Trace QueueBatch from intake through dispatch to output instead of storage.",
        "Trace QueueBatch from intake through dispatch to output rather than storage.",
    ],
)
async def test_trace_preserves_the_ranking_for_exclusions(trace_page, query):
    units, run, _ = trace_page
    result = await run(query=query)
    assert [u.path for u in result.units] == [u.path for u in units[:3]]


async def test_trace_accepts_a_direct_function_and_a_mirrored_test_in_the_last_slot(trace_page):
    units, run, definitions = trace_page
    units.pop(3)
    for u, (path, symbol) in zip(
        units,
        [
            ("reader", "read_entries"),
            ("test_reader", "test_read_entries"),
            ("sorter", "sort_entries"),
            ("writer", "write_entries"),
        ],
        strict=True,
    ):
        u.path = f"src/{path}.py"
        u.symbol = f"src.{path}::{symbol}"
    definitions[0].update(path=units[0].path, scope=units[0].symbol)
    units[1], units[2] = units[2], units[1]
    result = await run(query="Follow read_entries from parsing via sorting to output.")
    assert [u.unit_id for u in result.units] == [units[i].unit_id for i in (0, 1, 3)]


async def test_trace_respects_the_page_budget(trace_page):
    units, run, _ = trace_page
    original = await run(query="Where is QueueBatch?")
    units[-1].symbol = "jobs::Storage::" + "Write" * 50
    result = await run(query=_TRACE, token_budget=original.tokens_returned)
    assert result.units == original.units
    assert result.tokens_returned == original.tokens_returned


@pytest.mark.parametrize(
    "args",
    [
        {"query": "Where is QueueBatch?"},
        {"query": "Trace QueueBatch from intake to storage."},
        {"query": _TRACE + " Include tests."},
        {"query": _TRACE + " Show examples."},
        {"query": _TRACE + " Use queue_test.go."},
        {"query": _TRACE + " Compare QueueSingle."},
        {"query": _TRACE.replace("dispatch", "another QueueSingle")},
        {"query": _TRACE.replace("dispatch", "the example")},
        {"query": _TRACE.replace("dispatch", "the tests")},
        {"query": _TRACE.replace("dispatch", "the crash")},
        {"query": _TRACE.replace("QueueBatch", "QueueSingle")},
        {"query": _TRACE.replace("QueueBatch", "TestQueueBatch")},
        {"path_prefix": "src/"},
        {"top_k": 4},
        {"report": "The queue is failing."},
        {"legs": "lexical"},
        {"kind_prior": "structural"},
        {"connectivity": "support"},
        {"focus_paths": ["src/"]},
        {"page_offset": 1},
        {"allow_source_pick": True},
        {"rerank_endpoint": "builtin:pick"},
        {"bodies": "paths"},
    ],
)
async def test_trace_keeps_the_ranking_for_other_requests(trace_page, args):
    units, run, _ = trace_page
    result = await run(**{"query": _TRACE, **args})
    assert [u.path for u in result.units[:3]] == [u.path for u in units[:3]]


@pytest.mark.parametrize(
    ("index", "field", "value"),
    [
        (0, "via", "definition"),
        (1, "path", "src/nested/queue_test.go"),
        (1, "path", "src/worker_test.go"),
        (1, "symbol", "jobs::TestQueueBatchRetries"),
        (1, "via", "vector"),
        (2, "path", "src/worker_test.go"),
        (2, "via", "lexical"),
        (3, "via", "vector"),
        (3, "kind", "class_skeleton"),
        (3, "path", "src/other.go"),
        (4, "path", "src/another.go"),
        (4, "start_line", 0),
        (4, "via", "lexical"),
        (4, "symbol", "jobs::Other::QueueBatch"),
    ],
)
async def test_trace_needs_a_mirror_and_both_legs_for_each_source(trace_page, index, field, value):
    units, run, _ = trace_page
    setattr(units[index], field, value)
    result = await run(query=_TRACE)
    assert [u.path for u in result.units] == [u.path for u in units[:3]]


@pytest.mark.parametrize("case", ["missing", "ambiguous", "stale"])
async def test_trace_preserves_the_original_page_without_one_current_definition(trace_page, case):
    units, run, definitions = trace_page
    if case == "missing":
        definitions.clear()
    elif case == "ambiguous":
        definitions.append({"chunk_id": units[1].unit_id})
    else:
        definitions[0]["start_line"] += 1
    result = await run(query=_TRACE)
    assert [u.path for u in result.units] == [u.path for u in units[:3]]


@pytest.mark.parametrize("case", ["partial", "constrained", "reranked", "risk", "pick"])
async def test_trace_does_not_override_a_protected_ranking(trace_page, monkeypatch, case):
    units, run, definitions = trace_page

    async def rank(repo, org, ns, state, *args, **kwargs):
        state.definition_rows = definitions
        if case == "partial":
            state.result.legs_timed_out = ["vector"]
        elif case == "constrained":
            state.constrained = True
        elif case == "reranked":
            state.reranked = frozenset({units[1].unit_id})
        elif case == "risk":
            state.result.retrieval_risk = "medium"
        else:
            state.result.pick_confidence = "high"
        return units

    monkeypatch.setattr(pipeline, "_rank_units", rank)
    result = await run(query=_TRACE)
    assert [u.path for u in result.units] == [u.path for u in units[:3]]


@pytest.mark.parametrize("name", ["queue.c", "`queue.c`", "queue.h", "queue.m", "queue.jsx"])
async def test_preview_preserves_an_explicit_file_with_any_extension(queue_page, name):
    units, run = queue_page
    units[2].path = "src/tests/" + name.strip("`")
    result = await run(query=f"Where is {name}?")
    assert [u.path for u in result.units] == [u.path for u in units[:3]]


@pytest.mark.parametrize("other", [True, False])
async def test_preview_makes_room_for_functions_when_every_file_is_a_test(queue_page, other):
    units, run = queue_page
    if other:
        units[3].kind = "other"
    result = await run(query=_QUEUE_QUESTION)
    kept = (0, 1, 4) if other else (0, 3, 4)
    assert [u.unit_id for u in result.units] == [units[i].unit_id for i in kept]
    assert [u.score for u in result.units] == [units[i].score for i in kept]
    assert [u.pointer for u in result.units] == [units[i].pointer for i in kept]
    assert "preview_delegates" not in result.retrieval_work


async def test_preview_keeps_two_source_files_for_two_location_questions(queue_page):
    units, run = queue_page
    units[0].path = "src/queue.ts"
    units[1].path = "src/__tests__/jobs.js"
    units[2].path = "src/jobs.spec.ts"
    units[3].path = "src/dispatch.ts"
    result = await run(query=_TWO_PLACES)
    assert [u.path for u in result.units] == [units[i].path for i in (0, 1, 3)]
    single = await run(query=_QUEUE_QUESTION)
    assert [u.path for u in single.units] == [u.path for u in units[:3]]


_QueuedPage = tuple[list[CodeUnit], Callable[..., Awaitable[CodeSearchResult]]]
_TWO_ACTIONS = "Why do overdue jobs move first, and how do workers claim a job?"


@pytest.mark.parametrize(
    ("query", "low", "protected"),
    [
        ("Why do overdue jobs move first?", 0, 0),
        (_QUEUE_QUESTION, 1, 1),
        (_TWO_PLACES, 2, 2),
        (_TWO_ACTIONS, 2, 0),
        ("Where is the job enqueued and why is the receipt encrypted?", 2, 1),
        ("Why do jobs move first? How are workers chosen? Why does priority change?", 0, 0),
    ],
)
def test_preview_counts_only_the_explicit_questions(query: str, low: int, protected: int) -> None:
    assert preview._location_questions(query, allow_operations=True) == low
    assert preview._location_questions(query, allow_operations=False) == protected


@pytest.mark.parametrize(
    "query",
    [
        _TWO_ACTIONS,
        "Where is the job enqueued and why is the receipt encrypted?",
        "How are jobs accepted? Where is the receipt saved?",
        "Jobs run in batches and retain receipts. A retry only increases the delay. "
        "How are jobs recovered, and why does ownership change?",
    ],
)
async def test_two_operations_keep_the_leading_test_and_two_implementations(
    queue_page: _QueuedPage, query: str
) -> None:
    units, run = queue_page
    units[1].path = "src/receive.go"
    units[3].via = "vector"
    result = await run(query=query)
    assert [u.path for u in result.units] == [units[i].path for i in (0, 1, 4)]
    assert [u.score for u in result.units] == [units[i].score for i in (0, 1, 4)]
    assert "preview_delegates" not in result.retrieval_work


@pytest.mark.parametrize(
    "query",
    [
        "Why do overdue jobs move first?",
        "Some jobs arrive first but finish last. How does the queue produce these two orders?",
        "Why do jobs move first and how do jobs move first?",
        "Why do jobs move first and how do workers claim them and where is the receipt saved?",
        "Why do jobs move first? How are workers chosen? Why does priority change?",
        "Why do jobs move first or how do workers claim them?",
        "Why do jobs move first, and how do workers claim or reject them?",
        "Why do jobs move first, and how do workers claim them instead of rejecting them?",
        "Why do jobs move first, and how do workers claim them without a retry?",
        "Why do jobs move first, and where is the receipt not stored?",
        "Why do jobs move first, and how do workers claim them only in the scheduler?",
        "Only consider the scheduler. " + _TWO_ACTIONS,
        "I want only the scheduler. " + _TWO_ACTIONS,
        "I only want the scheduler. " + _TWO_ACTIONS,
        "I only need the scheduler. " + _TWO_ACTIONS,
        "I only care about the scheduler. " + _TWO_ACTIONS,
        "The scheduler only. " + _TWO_ACTIONS,
        "The scheduler is my only concern. " + _TWO_ACTIONS,
        "Please look only in the scheduler. " + _TWO_ACTIONS,
        "A worker hangs.  Only consider the scheduler. " + _TWO_ACTIONS,
        "Look   in the scheduler. " + _TWO_ACTIONS,
        "A worker hangs, only in the scheduler. " + _TWO_ACTIONS,
        "Why do jobs move first, and how is the queue stubbed?",
        "Why do jobs move first, and how is the order asserted?",
        "Why do jobs move first, and where are they mocked?",
        "Why do jobs move first, and how is the result verified?",
        "Show only the scheduler. " + _TWO_ACTIONS,
        "Focus on the scheduler. " + _TWO_ACTIONS,
        "Ignore dispatch. " + _TWO_ACTIONS,
        "Why do jobs move first, and how do workers claim them in one file?",
        "Why do jobs move first, and how do the tests cover that order?",
        "Why do jobs move first, and how is the order documented?",
        "Why do jobs move first, and how does the harness simulate them?",
        "Why do jobs move first, and how do we assert that order?",
        "Why do jobs move first, and how does src/queue claim them?",
        "Why do jobs move first, and how does queue.xyz claim them?",
        "Why do jobs move first, and how do workers check the receipt?",
        "Why do jobs move first?\nHow are workers chosen?",
        "Why do jobs move first, and how do workers claim them",
        "I sent " + "many " * 100 + "jobs. " + _TWO_ACTIONS,
    ],
)
async def test_two_operations_preserve_the_ranking_for_other_intents(
    queue_page: _QueuedPage, query: str
) -> None:
    units, run = queue_page
    units[0].path = "src/receive.go"
    result = await run(query=query)
    assert [u.path for u in result.units] == [u.path for u in units[:3]]


@pytest.mark.parametrize(
    "args",
    [
        {"report": "The job runs twice."},
        {"path_prefix": "src/"},
        {"kind_prior": "structural"},
        {"connectivity": "support"},
        {"focus_paths": ["src/"]},
        {"legs": "lexical"},
        {"page_offset": 1},
        {"bodies": "paths"},
    ],
)
async def test_two_operations_do_not_bypass_the_request_scope(
    queue_page: _QueuedPage, args: dict[str, object]
) -> None:
    units, run = queue_page
    units[0].path = "src/receive.go"
    result = await run(query=_TWO_ACTIONS, **args)
    assert [u.path for u in result.units[:3]] == [u.path for u in units[:3]]


async def test_two_operations_respect_the_page_budget_and_risk(
    queue_page: _QueuedPage, monkeypatch: pytest.MonkeyPatch
) -> None:
    units, run = queue_page
    units[0].path = "src/receive.go"
    original = [u.path for u in units[:3]]
    first = await run(query=_TWO_ACTIONS, top_k=3)
    assert [u.path for u in first.units] == original
    units[3].path = "src/" + "x" * 200 + ".go"
    limited = await run(query=_TWO_ACTIONS, top_k=4, token_budget=first.tokens_returned)
    assert [u.path for u in limited.units] == original
    assert limited.tokens_returned == first.tokens_returned

    async def rank(
        repo: object, org: str, ns: str, state: _SearchState, *args: object, **kwargs: object
    ) -> list[CodeUnit]:
        state.result.retrieval_risk = "high"
        return units

    monkeypatch.setattr(pipeline, "_rank_units", rank)
    risky = await run(query=_TWO_ACTIONS)
    assert [u.path for u in risky.units] == original


@pytest.mark.parametrize(
    "args",
    [
        {"query": "Where is queue behavior tested?"},
        {"query": "Where are the queue specs?"},
        {"query": "Where are the Jest cases for queue dispatch?"},
        {"query": "Where does Jest exercise queue dispatch?"},
        {"query": "Where does Cypress exercise queue dispatch?"},
        {"query": "Where are the e2e checks for the queue?"},
        {"query": "Where is end-to-end queue behavior verified?"},
        {"query": "Where does Playwright run the queue workflow?"},
        {"query": "Where are the queue dispatch assertions?"},
        {"query": "Where are the queue guides?"},
        {"query": "Where are the queue tutorials?"},
        {"query": "Where are the queue manuals?"},
        {"query": "Where is queue behavior documented?"},
        {"query": "Where is queue_test.go?"},
        {"query": "Where does TestQueue put a job?"},
        {"query": "queued jobs"},
        {"query": "Where is the job queued?\nSteps to reproduce the issue follow."},
        {"query": "Where is the job queued? Where is it sent? Where is it received?"},
        {"query": "Where is the queue or where is the stack?"},
        {"report": "The setup uses a test queue."},
        {"path_prefix": "src/"},
        {"top_k": 3},
        {"legs": "lexical"},
        {"kind_prior": "structural"},
        {"connectivity": "support"},
        {"focus_paths": ["src/"]},
        {"bodies": "paths"},
    ],
)
async def test_preview_keeps_rank_for_other_requests(queue_page, args):
    units, run = queue_page
    result = await run(**{"query": _QUEUE_QUESTION, **args})
    assert [u.path for u in result.units[:3]] == [u.path for u in units[:3]]


async def test_preview_keeps_an_explicit_path_in_a_test_directory(queue_page):
    units, run = queue_page
    files = ("__tests__/enqueue", "__tests__/dispatch", "__tests__/queue", "enqueue", "queue")
    for unit, name in zip(units, files, strict=True):
        unit.path = f"src/{name}.jsx"
    result = await run(query="Where does src/__tests__/queue.jsx mount the component?")
    assert [u.path for u in result.units] == [u.path for u in units[:3]]
    plain = await run(query="Where does the queue mount the component?")
    assert [u.path for u in plain.units] == [units[i].path for i in (0, 3, 4)]


async def test_preview_needs_distinct_scoped_functions_in_the_page_and_budget(queue_page):
    units, run = queue_page
    units[3].path = "private/queue.go"
    units[4].via = "vector"
    original = [u.path for u in units[:3]]
    result = await run(query=_QUEUE_QUESTION)
    assert [u.path for u in result.units] == original
    units[3].path = units[4].path = "src/" + "x" * 200 + ".go"
    units[4].via = "both"
    same = await run(query=_QUEUE_QUESTION, token_budget=result.tokens_returned)
    assert [u.path for u in same.units] == original
    assert same.tokens_returned == result.tokens_returned
    distinct = await run(query=_QUEUE_QUESTION)
    assert [u.unit_id for u in distinct.units] == [units[i].unit_id for i in (0, 1, 3)]


@pytest.mark.parametrize(
    "path",
    [
        "vendor/job.go",
        "generated/job.go",
        "examples/job.go",
        "queue.pb.go",
        "queue.pyi",
        "queue.d.ts",
        "queue.d.mts",
        "queue.md",
        "jobs.spec.ts",
        "jobs/__mocks__/run.ts",
        "conftest.py",
        "e2e/submit.ts",
        "e2e/submit.mts",
        "cypress/submit.cts",
        "queue/tests.py",
        "queue_tests.py",
        "queue/test.py",
        "tests.py",
        "integration_tests/queue.py",
        "queue_test.rs",
        "TestQueue.java",
        "queue_unittest.cc",
        "jobs.spec.mts",
        "jobs.test.cts",
        "fixtures/job.go",
        "testdata/job.go",
    ],
)
async def test_preview_only_considers_source_functions_in_the_next_two_files(queue_page, path):
    units, run = queue_page
    units[3].path = f"src/{path}"
    units[4].kind = "file_header"
    units.append(
        units[3].model_copy(update={"unit_id": "last", "path": "src/send.go", "score": 0.1})
    )
    result = await run(query=_QUEUE_QUESTION, top_k=6)
    assert [u.path for u in result.units] == [u.path for u in units[:3]]


@pytest.mark.parametrize("path", ["conftest.py", "jobs.spec.mts", "testdata/job.go"])
async def test_preview_needs_an_implementation_beside_two_tests(queue_page, path):
    units, run = queue_page
    units[0].path = f"src/{path}"
    result = await run(query=_TWO_PLACES)
    assert [u.path for u in result.units] == [u.path for u in units[:3]]


async def test_preview_keeps_the_first_replacement_when_only_one_fits(queue_page):
    units, run = queue_page
    budget = (await run(query=_QUEUE_QUESTION, top_k=3)).tokens_returned
    first = await run(query=_QUEUE_QUESTION, top_k=4)
    units[4].path = "src/" + "x" * 150 + ".go"
    result = await run(query=_QUEUE_QUESTION, token_budget=budget)
    assert [u.path for u in result.units] == [units[i].path for i in (0, 1, 3)]
    assert result.tokens_returned == first.tokens_returned <= budget


def _indexed(unit):
    return {
        "chunk_id": unit.unit_id,
        "path": unit.path,
        "scope": unit.symbol,
        "kind": unit.kind,
        "start_line": unit.start_line,
        "end_line": unit.end_line,
        "content": unit.body,
    }


async def _projected(units, lookup, *, budget=0):
    from server.code.app.search.state import CodeSearchResult

    repo = SimpleNamespace(chunks_by_keys=lookup)
    projected = [u.model_copy(update={"body": ""}) for u in units]
    result = CodeSearchResult(preview_terms=frozenset({"message"}))
    result.preview_model = "local"
    await preview.serve_preview(repo, "org", "ns", result, projected, budget, paths_only=False)
    assert all(not u.body for u in projected + result.units)
    return result


async def test_projected_wrapper_checks_only_the_matching_pair_and_owner(page):
    units, _ = page
    needed = [units[i] for i in (0, 1, 3)]
    lookup = AsyncMock(return_value=[_indexed(u) for u in reversed(needed)])
    result = await _projected(units, lookup)
    assert [u.unit_id for u in result.units] == ["sender", "queue", "payload"]
    assert result.retrieval_work["preview_delegates"] == 1
    lookup.assert_awaited_once()
    org, ns, model, keys = lookup.await_args.args
    assert (org, ns, model) == ("org", "ns", "local")
    assert sorted(keys) == sorted((u.path, u.unit_id) for u in needed)


@pytest.mark.parametrize("case", ["no_pair", "package", "owner", "vector", "tests", "budget"])
async def test_no_lookup_without_a_viable_wrapper_and_another_owner(page, case):
    units, _ = page
    if case == "no_pair":
        units[1].symbol = "src.public::receive"
    elif case == "package":
        units[1].symbol = "external.client::send"
    elif case == "owner":
        units[3].symbol = "src.other::Unrelated::run"
    elif case == "vector":
        units[0].via = "vector"
    elif case == "tests":
        units[1].path = "src/tests/client.py"
    lookup = AsyncMock(return_value=[])
    result = await _projected(units, lookup, budget=1 if case == "budget" else 0)
    assert [u.unit_id for u in result.units] == (
        [] if case == "budget" else ["sender", "public", "queue"]
    )
    lookup.assert_not_awaited()


@pytest.mark.parametrize(
    "change",
    [
        {"chunk_id": "old"},
        {"path": "other.py"},
        {"scope": "moved::send"},
        {"kind": "other"},
        {"start_line": 9},
        {"end_line": 91},
        {"content": ""},
        {"content": "def send(): pass"},
        "missing",
        "duplicate",
        "no_owner",
    ],
)
async def test_changed_indexed_evidence_cannot_move_a_wrapper(page, change):
    units, _ = page
    rows = [_indexed(units[i]) for i in (0, 1, 3)]
    if change == "missing":
        del rows[1]
    elif change == "duplicate":
        rows.append(dict(rows[0]))
    elif change == "no_owner":
        del rows[2]
    else:
        rows[1].update(change)
    lookup = AsyncMock(return_value=rows)
    result = await _projected(units, lookup)
    lookup.assert_awaited_once()
    assert [u.unit_id for u in result.units] == ["sender", "public", "queue"]
    assert "preview_delegates" not in result.retrieval_work


async def test_loaded_chunk_ids_are_compared_as_the_same_strings_used_for_ranking(page):
    from uuid import UUID

    units, _ = page
    for i, unit in enumerate(units):
        unit.unit_id = str(UUID(int=i + 1))
    rows = [_indexed(units[i]) for i in (0, 1, 3)]
    for row in rows:
        row["chunk_id"] = UUID(row["chunk_id"])
    lookup = AsyncMock(return_value=rows)
    result = await _projected(units, lookup)
    assert [u.unit_id for u in result.units] == [units[i].unit_id for i in (0, 2, 3)]
    assert result.retrieval_work["preview_delegates"] == 1


async def test_indexed_wrapper_lookup_cannot_hide_a_refusal(page):
    units, _ = page
    lookup = AsyncMock(side_effect=PermissionError("missing grant"))
    with pytest.raises(PermissionError, match="missing grant"):
        await _projected(units, lookup)


@pytest.mark.parametrize(
    "error",
    [
        TimeoutError("transient read failure"),
        ConnectionError("no answer"),
        *(kind("busy") for kind in BACKEND_NOT_NOW),
        DatabaseError("Code: 202. DB::Exception: Too many simultaneous queries."),
    ],
)
async def test_a_failed_optional_read_keeps_the_ranking(page, error, monkeypatch):
    from unittest.mock import Mock

    from server.code.app.search import preview_delegation

    units, _ = page
    partial = Mock()
    monkeypatch.setattr(preview_delegation.degradations, "partial", partial)
    result = await _projected(units, AsyncMock(side_effect=error))
    assert [u.unit_id for u in result.units] == ["sender", "public", "queue"]
    assert "preview_delegates" not in result.retrieval_work
    partial.assert_called_once_with("code_index", "preview_delegation_unavailable", error)


@pytest.mark.parametrize("code", [62, 497])
async def test_a_refused_statement_is_not_an_unavailable_backend(page, code):
    units, _ = page
    error = DatabaseError(f"Code: {code}. DB::Exception: Refused.")
    with pytest.raises(DatabaseError, match="Refused"):
        await _projected(units, AsyncMock(side_effect=error))
