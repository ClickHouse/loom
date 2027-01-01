"""A package can expose a function under a shorter name."""

from __future__ import annotations

import ast
import json
import time
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

import pytest

from server.code.api.models_search import CodeSearchInput, CodeSearchOutput
from server.code.app.index import gitrepo
from server.code.app.search import handler
from server.code.app.search import public_import as lookup
from server.code.app.search.constructors import place_constructor
from server.code.app.search.public_import import imported_function
from server.code.app.search.serve import _serve_page
from server.code.app.search.state import CodeSearchResult, _SearchState
from server.code.app.search.window import _order_window
from server.code.domain.deadline import Budget
from server.code.domain.git_blob import blob_sha
from server.code.domain.index.repos import WHOLE_TREE
from server.code.domain.units import (
    CodeUnit,
    budget_units,
    estimate_json_tokens,
    estimate_unit_tokens,
)
from server.core import request_work
from server.core.read_envelope import ReplyBudget, bind_budget
from server.memory.app import read_receipts
from server.observability import degradations, invocation
from server.operations.registry import OPERATIONS_BY_NAME
from server.settings import settings
from server.transport import gates, mcp_call, mcp_outcome, post_rows
from server.transport.lean_results import mcp_op_result
from server.transport.mcp_call import _validated_input

INIT = "src/widget/__init__.py"
MODULE = "src/widget/_queue.py"
PUBLIC = "src/client/__init__.py"


def test_follow_only_explicit_package_bindings() -> None:
    imports = {INIT: "from ._queue import message as message\n"}
    assert imported_function(INIT, "message", imports, {MODULE}) == MODULE
    imports[PUBLIC] = "from widget import (\n    message,\n)\n"
    assert imported_function(PUBLIC, "message", imports, {MODULE}) == MODULE
    imports[PUBLIC] = "from ..widget import message\n"
    assert imported_function(PUBLIC, "message", imports, {MODULE}) is None
    same_name = "src/client/message.py"
    imports[PUBLIC] = "from .message import message\n"
    assert imported_function(PUBLIC, "message", imports, {same_name}) == same_name


def test_a_stored_instance_setter_and_a_module_fallback_keep_the_explicit_export() -> None:
    imports = {INIT: "from ._queue import message\n__getattr__ = other_exports\n"}
    assert imported_function(INIT, "message", imports, {MODULE}) == MODULE
    source = BODY + "set_field = object.__setattr__\n"
    assert lookup._definition(_page().results[1], source, "message")


@pytest.mark.parametrize(
    "source",
    [
        "from ._queue import *\n",
        "from ._queue import send as message\n",
        "from ._queue import message as send\n",
        "if enabled:\n    from ._queue import message\n",
        "from ._queue import message\nmessage = other\n",
        "from ._queue import message\nfrom .other import message\n",
        "from ._queue import message\nfrom .other import *\n",
        "from ._queue import message\ndel message\n",
        "from ._queue import message\nglobals()['message'] = len\n",
        "from ._queue import message\nvars().update(message=len)\n",
        "from ._queue import message\ndel locals()['message']\n",
        "from ._queue import message\nmodule.__dict__['message'] = len\n",
        "from ._queue import message\nimport builtins\nbuiltins.globals()['message'] = len\n",
        "from builtins import globals as names\nfrom ._queue import message\nnames()['message'] = len\n",
        "from ._queue import message\n[None for globals()['message'] in (len,)]\n",
        "from ._queue import message\nimport sys\nsys.modules[__name__].__setattr__('message', len)\n",
        "from ._queue import message\nimport sys\nsys.modules[__name__].__delattr__('message')\n",
        "from ._queue import message\nimport sys\nsys.modules[__name__] = other\n",
        "from ._queue import message\nfrom sys import modules as registry\ndel registry[__name__]\n",
        "def load():\n    from ._queue import message\n",
        "from ._queue import (\n    message,\n",
    ],
)
def test_an_import_must_bind_the_requested_name_unambiguously(source: str) -> None:
    assert imported_function(INIT, "message", {INIT: source}, {MODULE}) is None


HEAD = "a" * 40
QUERY = "How does client.message handle an empty request?"
BODY = "def message(request):\n    if not request:\n        return None\n    return request[0]\n"
OWNER = "src.widget._queue::message"


def _request(**options: Any) -> CodeSearchInput:
    args = {"query": QUERY, **options}
    request = _validated_input(1, OPERATIONS_BY_NAME["code.search"], args, "r")
    assert isinstance(request, CodeSearchInput)
    return request


def _page() -> CodeSearchOutput:
    impl = CodeUnit(path=MODULE, symbol=OWNER, kind="function", body=BODY, start_line=1, end_line=4)
    other = impl.model_copy(
        update={"path": "src/widget/_other.py", "symbol": "src.widget._other::message"}
    )
    notes = "# The empty request and its default message from this queue.\n" * 2
    more = [CodeUnit(path=f"other{i}.py", body=notes, start_line=1, end_line=2) for i in range(3)]
    return CodeSearchOutput(results=[other, impl, *more], route="hybrid", as_of={"commit": HEAD})


def test_the_imported_function_and_its_extent_use_one_syntax_tree() -> None:
    row = _page().results[1]
    source = BODY + "def other(message, name): setattr(message, name, True)\n"
    with patch.object(ast, "parse", wraps=ast.parse) as parse:
        assert lookup._definition(row, source, "message")
    assert parse.call_count == 1
    assert not lookup._definition(row, "\n" + source, "message")
    shifted = row.model_copy(update={"start_line": 2, "end_line": 5})
    assert lookup._definition(shifted, "\nasync " + source, "message")
    assert not lookup._definition(shifted, "@wrapper\n" + source, "message")


@pytest.mark.parametrize(
    "tail",
    [
        "from helpers import *",
        "from helpers import send as message",
        "del message",
        "class message: pass",
        "def reset():\n    global message\n    message = None",
        "import sys\nsys.modules[__name__].message = replacement",
        "import sys\nsetattr(sys.modules[__name__], 'message', replacement)",
        "import sys\ndel sys.modules[__name__].message",
        "class Hooks:\n    module.message = replacement",
        "globals()['message'] = len",
        "del globals()['message']",
        "vars(module)[name] = replacement",
        "module.__dict__.pop('message')",
        "import builtins\nbuiltins.globals()['message'] = len",
        "message.__globals__['message'] = len",
        "getattr(message, '__globals__')['message'] = len",
        "[None for globals()['message'] in (len,)]",
        "[None for module.message in (len,)]",
        "import sys\nsys.modules[__name__].__setattr__('message', len)",
        "import sys\nsys.modules[__name__].__delattr__('message')",
        "import sys\nwrite = setattr\nwrite(sys.modules[__name__], 'message', len)",
        "module.__getattribute__('__dict__')['message'] = len",
        "import sys\nsys.modules[__name__] = other",
        "import sys\ndel sys.modules[__name__]",
        "exec(source)",
        "def reset(x=(message := None)): pass",
        "match value:\n    case {'message': message}: pass",
        "def unfinished(",
        "def other(value, value): pass",
        "return 42",
        "if value:\n    return message",
    ],
)
def test_an_uncertain_module_definition_cannot_prove_the_import(tail: str) -> None:
    assert not lookup._definition(_page().results[1], BODY + tail + "\n", "message")


@pytest.mark.parametrize(
    "option",
    [
        {"token_budget": 0},
        {"explain": True},
        {"bodies": "auto"},
        {"bodies": "none"},
        {"cursor": "next"},
        {"namespaces": ["a", "b"]},
        {"repo_group": "group"},
        {"query": "Where is client.message defined?"},
        {"query": "How does Store.message handle an empty request?"},
        {"query": "How do one.message and two.message differ?"},
        {"query": "Given self.client.message(), what happens if request is empty?"},
        {"query": "What does client.Queue._private() return?"},
        {"query": "What does client.sub.message() return?"},
        {"query": "What does client.Queue.Part.message() return?"},
        {"query": "How do client.Queue.message and client.Other.message differ?"},
        {"query": "Which methods call client.Queue.message()?"},
        {"query": "My client sends a request. How does client::message() handle an empty request?"},
    ],
)
def test_only_one_public_behavior_on_a_compact_first_page(option: dict[str, Any]) -> None:
    assert _request(**option)._public_spelling is None


def test_a_method_input_is_not_another_import_spelling() -> None:
    req = _request(query='What does cache.load("config.json") return on a miss?')
    assert req._public_spelling == ("cache", "load")


def test_verified_import_changes_source_only() -> None:
    req = _request()
    out = _page()
    assert req._public_spelling == ("client", "message")
    proof = (OWNER, "client.message")
    out._public_import = proof
    assert "_public_spelling" not in req.model_dump()
    assert "_public_import" not in out.model_dump()

    def places(public: tuple[str, str] | None) -> list[dict[str, Any]]:
        reply = mcp_op_result(
            "code.search", out.model_dump(), {"query": QUERY}, None, public_import=public
        )
        return list(reply["results"])

    old, new = places(None), places(proof)
    assert all("body" not in item for item in old)
    assert new[1]["body"] == BODY and "body" not in new[0]
    assert [item["path"] for item in old] == [item["path"] for item in new]
    assert new[1]["symbol"] == OWNER
    assert estimate_json_tokens(new) <= estimate_json_tokens(old)


_METHOD_QUERY = "How does client.Queue.message handle an empty request?"
_METHOD = "    def message(self, request):\n        if not request:\n            return None\n        return request[0]\n"


def _method_sources(case: str, out: CodeSearchOutput) -> dict[str, bytes]:
    package = "client/channels"
    if case == "direct":
        package = "client"
    elif case == "cross_package":
        package = "widget"
    path = f"src/{package}/_queue.py"
    symbol = f"src.{package.replace('/', '.')}._queue::Queue::message"
    row = out.results[1].model_copy(
        update=dict(
            path=path,
            symbol=symbol,
            body=_METHOD,
            start_line=2,
            end_line=5,
        )
    )
    out.results[1] = row
    sources = {
        PUBLIC: b"from widget import Queue\n"
        if case == "cross_package"
        else b"from .channels import Queue\n",
        f"src/{package}/__init__.py": b"from ._queue import Queue as Queue\n",
        path: b"class Queue:\n" + _METHOD.encode(),
    }
    if case == "shadow":
        sources["src/client/channels.py"] = b"class Queue: pass\n"
    if case == "missing_init":
        del sources["src/client/channels/__init__.py"]
    if case == "leaf_conflict":
        sources["src/client/channels/Queue.py"] = b"value = 2\n"
    if case == "other_module":
        sources[PUBLIC] = b"from .other import Queue\n"
    if case == "import_replaces":
        sources[PUBLIC] += b"Queue.message = lambda self, request: None\n"
    if case == "initializer_deletes":
        sources["src/client/channels/__init__.py"] += b"delattr(Queue, 'message')\n"
    if case == "intermediate":
        sources[PUBLIC] = b"from .channels._queue import Queue\n"
        sources["src/client/channels/__init__.py"] += b"Queue.message = other\n"
    if case == "qualified":
        sources[PUBLIC] += b"from . import channels\nchannels.Queue.message = other\n"
    if case == "module_binding":
        sources[PUBLIC] = b"from . import channels\nchannels.Queue = Other\n" + sources[PUBLIC]
    if case == "alias":
        sources[PUBLIC] += b"Alias = Queue\nAlias.message = other\n"
    if case == "aliased_import":
        sources[PUBLIC] += b"from .channels import Queue as Q\nsetattr(Q, 'message', other)\n"
    if case == "wrong_owner":
        sources[path] = b"class Other:\n" + _METHOD.encode()
    if case == "wrong_extent":
        row.end_line -= 1
        row.body = _METHOD.rsplit("        return request[0]", 1)[0]
    if case == "wrong_text":
        row.body = _METHOD.replace("None", "True")
    if case == "same_module_twice":
        out.results[0] = row.model_copy()
    if case == "several_subpackages":
        out.results[0] = row.model_copy(
            update={
                "path": path.replace("channels", "other"),
                "symbol": symbol.replace("channels", "other"),
            }
        )
    return sources


@pytest.mark.parametrize(
    "case",
    [
        "direct",
        "via_subpackage",
        "cross_package",
        "shadow",
        "missing_init",
        "import_replaces",
        "initializer_deletes",
        "intermediate",
        "qualified",
        "module_binding",
        "alias",
        "aliased_import",
        "other_module",
        "wrong_owner",
        "wrong_extent",
        "wrong_text",
        "wrong_head",
        "same_module_twice",
        "leaf_conflict",
        "several_subpackages",
    ],
)
async def test_public_method_needs_a_matching_class_and_definition(
    monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    req = _request(query=_METHOD_QUERY)
    assert req._public_spelling == ("client", "Queue.message")
    out = _page()
    sources = _method_sources(case, out)
    symbol = out.results[1].symbol
    files = {
        p: dict(indexed_commit=HEAD, index_error="", blob_sha=blob_sha(data), loc=data.count(b"\n"))
        for p, data in sources.items()
    }
    monkeypatch.setattr(
        lookup, "repo_for_namespace", lambda *_: SimpleNamespace(path_prefixes=WHOLE_TREE)
    )
    monkeypatch.setattr(lookup, "present_dir", AsyncMock(return_value="checkout"))
    read = AsyncMock(side_effect=lambda commit, path, **kw: sources[path])
    monkeypatch.setattr(gitrepo.LocalBlobBatch, "read", read)
    index = SimpleNamespace(
        get_state=AsyncMock(return_value="b" * 40 if case == "wrong_head" else HEAD),
        file_rows_for_paths=AsyncMock(
            side_effect=lambda org, ns, paths: {p: files[p] for p in paths if p in files}
        ),
    )
    monkeypatch.setattr(lookup, "CodeRepo", lambda: index)
    monkeypatch.setattr(lookup, "_MAX_SECONDS", 10.0)
    proof = await lookup.check_public_import("o", "ns", req, out, time.monotonic())
    if case not in {"direct", "via_subpackage", "cross_package"}:
        assert proof is None
        return
    assert proof == (symbol, "client.Queue.message")
    assert read.await_count <= 3
    args = {"query": _METHOD_QUERY}
    ordinary = mcp_op_result("code.search", out.model_dump(), args, None)["results"]
    focused = mcp_op_result("code.search", out.model_dump(), args, None, public_import=proof)[
        "results"
    ]
    assert "body" not in ordinary[1]
    assert focused[1]["symbol"] == symbol and focused[1]["body"] == _METHOD
    assert estimate_json_tokens(focused) <= estimate_json_tokens(ordinary)


@pytest.mark.parametrize(
    "tail",
    [
        "    message = alias\n",
        "    del message\n",
        "    if enabled:\n        def message(self, request): pass\n",
        "    from .other import message\n",
        "Queue = build(Queue)\n",
        "class Queue: pass\n",
        "from .other import Queue\n",
        "Queue.message = replacement\n",
        "del Queue.message\n",
        "setattr(Queue, 'message', other)\n",
        "delattr(Queue, name)\n",
        "Alias = Queue\ndel Alias.message\n",
        "Alias = Queue\nsetattr(Alias, 'message', other)\n",
        "import builtins\nbuiltins.setattr(Queue, 'message', other)\n",
    ],
)
def test_a_rebound_class_or_method_cannot_prove_a_public_export(tail: str) -> None:
    out = _page()
    sources = _method_sources("direct", out)
    row = out.results[1]
    module = sources[row.path].decode()
    assert lookup._definition(row, module, "Queue", "message")
    assert not lookup._definition(row, module + tail, "Queue", "message")


@pytest.mark.parametrize("decorator", ["owner", "method"])
def test_the_export_must_be_an_undecorated_class_and_method(decorator: str) -> None:
    out = _page()
    sources = _method_sources("direct", out)
    row = out.results[1]
    row.start_line += 1
    row.end_line += 1
    module = sources[row.path].decode()
    if decorator == "owner":
        module = "@decorate\n" + module
    else:
        module = module.replace(_METHOD, "    @decorate\n" + _METHOD)
    assert not lookup._definition(row, module, "Queue", "message")


def _modules(case: str) -> tuple[dict[str, bytes], dict[str, dict[str, Any]]]:
    sources = {
        PUBLIC: b"from widget import message\n",
        INIT: b"from ._queue import message\n",
        MODULE: BODY.encode(),
        "src/widget/_other.py": BODY.encode(),
    }
    sources[MODULE] += {
        "competing_definition": b"def message(request): return 42\n",
        "reassigned": b"message = lambda request: 1\n",
        "deleted": b"del message\n",
        "imported": b"from ._other import message\n",
    }.get(case, b"")
    files = {
        path: {
            "indexed_commit": HEAD,
            "index_error": "",
            "blob_sha": blob_sha(data),
            "loc": data.count(b"\n"),
        }
        for path, data in sources.items()
    }
    if case == "package_conflict":
        files["client/__init__.py"] = files[PUBLIC]
    if case == "module_conflict":
        files["src/widget/_queue/__init__.py"] = files[MODULE]
    if case in ("public_submodule", "owner_subpackage"):
        public = case == "public_submodule"
        init = PUBLIC if public else INIT
        sources[init] += b"from .message import ERROR\n"
        files[init]["blob_sha"] = blob_sha(sources[init])
        files[init]["loc"] = 2
        path = "src/client/message.py" if public else "src/widget/message/__init__.py"
        files[path] = files[MODULE]
    if case == "bad_hash":
        sources[INIT] = b"from ._other import message\n"
    if case == "index_error":
        files[MODULE]["index_error"] = "skipped"
    return sources, files


@pytest.mark.parametrize(
    "case",
    [
        "match",
        "package_conflict",
        "module_conflict",
        "public_submodule",
        "owner_subpackage",
        "bad_hash",
        "different_body",
        "competing_definition",
        "reassigned",
        "deleted",
        "imported",
        "unit_filter",
        "fan_in_filter",
        "index_error",
        "different_head",
        "scoped",
        "prefix",
        "deadline",
        "budget_spent",
        "denied",
        "partial",
        "overload",
    ],
)
async def test_require_a_live_import_and_definition_in_scope(
    monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    req, out = _request(), _page()
    sources, files = _modules(case)
    if case == "unit_filter":
        req.exclude_unit_ids = ["other"]
    if case == "fan_in_filter":
        req.min_fan_in = 1
    if case == "different_body":
        out.results[1].body = "def message(): pass"
    if case == "prefix":
        req.path_prefix = "src/"
    if case == "partial":
        out.partial = True
    if case == "deadline":
        req.deadline_ms = 1
    if case == "budget_spent":
        monkeypatch.setattr(request_work, "age_s", lambda: 120.0)
    prefixes = ("src/widget/",) if case == "scoped" else WHOLE_TREE
    monkeypatch.setattr(
        lookup, "repo_for_namespace", lambda *_: SimpleNamespace(path_prefixes=prefixes)
    )
    monkeypatch.setattr(lookup, "present_dir", AsyncMock(return_value="checkout"))
    read = AsyncMock(side_effect=lambda commit, path, **kw: sources[path])
    monkeypatch.setattr(gitrepo.LocalBlobBatch, "read", read)
    head = "b" * 40 if case == "different_head" else HEAD
    index = SimpleNamespace(
        get_state=AsyncMock(return_value=head),
        file_rows_for_paths=AsyncMock(
            side_effect=lambda org, ns, paths: {p: files[p] for p in paths if p in files}
        ),
    )
    monkeypatch.setattr(lookup, "CodeRepo", lambda: index)
    monkeypatch.setattr(lookup, "_MAX_SECONDS", 10.0)
    if case == "denied":
        index.file_rows_for_paths.side_effect = PermissionError
        with pytest.raises(PermissionError):
            await lookup.check_public_import("o", "ns", req, out, time.monotonic())
        return
    if case == "overload":
        index.file_rows_for_paths.side_effect = TimeoutError
    actual = await lookup.check_public_import("o", "ns", req, out, time.monotonic())
    if case == "match":
        assert actual == (OWNER, "client.message")
        assert index.file_rows_for_paths.await_args.args[:2] == ("o", "ns")
        assert [call.args for call in read.await_args_list] == [
            (HEAD, p) for p in (PUBLIC, INIT, MODULE)
        ]
    else:
        assert actual is None
    if case in ("prefix", "scoped", "deadline", "budget_spent", "partial", "different_head"):
        index.file_rows_for_paths.assert_not_awaited()
        read.assert_not_awaited()


async def _check_import_page(
    index: Any, st: _SearchState, ranked: list[CodeUnit], query: str, *, caller: bool
) -> None:
    page = ranked[:3]
    cards, _ = budget_units(page, 0, bodies="none")
    cap = max(
        sum(map(estimate_unit_tokens, [*cards[:i], page[i], *cards[i + 1 :]])) for i in (0, 2)
    )
    await _serve_page(
        index,
        "o",
        "ns",
        st,
        ranked,
        top_k=3,
        token_budget=cap,
        bodies="auto",
        track_path="",
        embedder=None,
        question=query,
    )
    assert st.result.units[0].elided is not caller
    assert st.result.units[2].elided is caller
    assert st.result.tokens_returned <= cap


@pytest.mark.parametrize(
    "case",
    [
        "match",
        "wrapper",
        "wraps",
        "delegates",
        "sentence",
        "subject",
        "test_off_page",
        "two_calls",
        "roomy",
        "spent",
        "during_read",
        "replaced",
        "deleted_export",
        "skipped_initializer",
        "module_write",
        "namespace_write",
        "bad_hash",
        "package_conflict",
        "reassigned",
        "differs",
        "constrained",
        "other_owner",
        "spaced_owner",
        "spaced_arrow",
        "spaced_scope",
        "named_slot",
        "constructor",
        "numbered_slot",
        "reranked",
        "deadline",
        "fixed",
        "calls_method",
        "same_name",
        "filtered",
        "no_room",
    ],
)
async def test_the_public_call_gets_its_definition_in_an_unused_slot_from_the_same_file(
    monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    sources, files = _modules(case)
    if case == "namespace_write":
        sources[PUBLIC] += b"globals()['message'] = len\n"
        files[PUBLIC].update(blob_sha=blob_sha(sources[PUBLIC]), loc=2)
    if case == "module_write":
        sources[MODULE] += b"import sys\nsys.modules[__name__].message = replacement\n"
        files[MODULE].update(blob_sha=blob_sha(sources[MODULE]), loc=6)
    if case == "skipped_initializer":
        sources[PUBLIC] = b"from widget._queue import message\n"
        files[PUBLIC].update(blob_sha=blob_sha(sources[PUBLIC]))
    if case in ("replaced", "deleted_export", "skipped_initializer"):
        change = (
            b"del _queue.message" if case == "deleted_export" else b"_queue.message = replacement"
        )
        sources[INIT] = b"from . import _queue\n" + change + b"\n" + sources[INIT]
        files[INIT].update(blob_sha=blob_sha(sources[INIT]), loc=3)
    index = SimpleNamespace(
        get_state=AsyncMock(return_value=HEAD),
        file_rows_for_paths=AsyncMock(
            side_effect=lambda org, ns, paths: {p: files[p] for p in paths if p in files}
        ),
    )
    monkeypatch.setattr(
        lookup, "repo_for_namespace", lambda *_: SimpleNamespace(path_prefixes=WHOLE_TREE)
    )
    monkeypatch.setattr(lookup, "present_dir", AsyncMock(return_value="checkout"))
    read = AsyncMock(side_effect=lambda commit, path, **kw: sources[path])
    monkeypatch.setattr(gitrepo.LocalBlobBatch, "read", read)
    monkeypatch.setattr(lookup, "_RANK_SECONDS", 10.0)
    monkeypatch.setattr(settings, "code_search_file_saturation", 0.0)
    st = _SearchState(
        result=CodeSearchResult(),
        work={},
        model="m",
        scope=None,
        constrained=case == "constrained",
        shape="issue",
        legs_mode="hybrid",
        run_lexical=True,
        run_vector=True,
        fusion_signals=True,
    )
    if case == "reranked":
        st.reranked = frozenset({"top"})
    if case in ("roomy", "deadline"):
        st.result.budget = Budget(60000 if case == "roomy" else 1)
    if case == "during_read":
        st.result.budget = Budget(200)
        monkeypatch.setattr(lookup, "_remaining_seconds", lambda _: 1.0)
        timeout = Mock(wraps=lookup.ch.statement_timeout)
        monkeypatch.setattr(lookup.ch, "statement_timeout", timeout)
        index.file_rows_for_paths.side_effect = TimeoutError
    if case == "spent":
        monkeypatch.setattr(request_work, "age_s", lambda: 120.0)
    other, impl, *rest = _page().results
    slot = CodeUnit(
        path=MODULE,
        symbol="src.widget._queue::flush",
        kind="function",
        body="def flush(): pass\n",
        start_line=10,
        end_line=10,
    )
    if case == "differs":
        impl.body = "def message(): pass\n"
    if case == "no_room":
        slot.path = "src/widget/unused.py"
    rows = [rest[0], other, slot, *rest[1:], impl]
    if case == "test_off_page":
        rows[3].path = "tests/test_queue.py"
    preserve_first = case in (
        "wrapper",
        "wraps",
        "delegates",
        "subject",
        "spaced_owner",
        "spaced_arrow",
        "spaced_scope",
    )
    if case in ("match", "test_off_page") or preserve_first:
        rows[0] = CodeUnit(
            path="src/ops.py",
            symbol="src.ops::build",
            kind="function",
            body="def build(data):\n    return client.message(data) if data else None\n",
            start_line=1,
            end_line=2,
        )
    if case == "constructor":
        slot.kind = "class_skeleton"
        slot.symbol = "src.widget._queue::Queue"
        slot.body = "class Queue:\n    def __init__(self, data): ...\n"
        slot.end_line = 13
        rows.append(
            CodeUnit(
                path=MODULE,
                symbol=slot.symbol + "::__init__",
                kind="function",
                body="    def __init__(self, data):\n        self.items = data\n",
                start_line=11,
                end_line=12,
            )
        )
    if case == "numbered_slot":
        slot.symbol += "#2"
    if case == "fixed":
        rows[0], rows[2] = rows[2], rows[0]
    for i, row in enumerate(rows):
        row.score = 1 / (1 + i)
        row.unit_id = str(i)
        row.via = "both"
    query = {
        "other_owner": "What does self.client.message(data) return?",
        "spaced_owner": "What does self. client.message(data) return?",
        "spaced_arrow": "What does this-> client.message(data) return?",
        "spaced_scope": "What does obj:: client.message(data) return?",
        "wrapper": "Which functions wrap client.message(data)?",
        "wraps": "What wraps client.message(data)?",
        "delegates": "What delegates to client.message(data)?",
        "sentence": "The send failed. client.message(data) returned None. Why?",
        "subject": "How does build() handle an exception from client.message(data)?",
        "two_calls": "client.message(data) before client.options.clear(True) on a failed send",
        "named_slot": "What does client.message(data) return when flush() fails?",
        "numbered_slot": "What does client.message(data) return when flush() fails?",
        "constructor": "How does the Queue constructor call client.message(data)?",
        "calls_method": "How does Client.message(data) handle failures?",
        "same_name": "Compare client.message(data) with widget.message(data)",
    }.get(case, "What does client.message(data) return on a failed send?")
    if case == "constructor":
        rows = place_constructor(st, rows, query, 5)
        assert rows[2].symbol.endswith("::__init__")
    with degradations.scoped():
        ranked = await _order_window(
            index,
            "o",
            "ns",
            st,
            rows,
            query=query,
            top_k=3 if case == "test_off_page" else 5,
            path_prefix="",
            sort_by="score",
            min_fan_in=0,
            exclude_unit_ids=None,
            allow_forwarded=case != "filtered",
        )
        if case in ("spent", "deadline"):
            assert not degradations.keepable() or st.result.partial
        if case == "during_read":
            assert 0 < timeout.call_args.args[0] <= 0.1
            assert st.result.partial
            assert "public import cut at the deadline" in st.result.partial_reason
    assert [u.path for u in ranked] == [u.path for u in rows]
    assert [u.score for u in ranked] == [u.score for u in rows]
    expected = [str(i) for i in range(len(rows))]
    if case == "constructor":
        expected[2], expected[6] = expected[6], expected[2]
    if case in ("match", "two_calls", "roomy", "test_off_page", "sentence") or preserve_first:
        expected[2], expected[5] = expected[5], expected[2]
        assert ranked[2].symbol == OWNER and ranked[2].body == BODY
        if case in ("match", "test_off_page") or preserve_first:
            await _check_import_page(index, st, ranked, query, caller=preserve_first)
        assert st.result.score_explanation_extra == "public_import"
    elif case not in (
        "bad_hash",
        "package_conflict",
        "reassigned",
        "differs",
        "replaced",
        "deleted_export",
        "skipped_initializer",
        "module_write",
        "namespace_write",
        "during_read",
    ):
        index.file_rows_for_paths.assert_not_awaited()
    assert [u.unit_id for u in ranked] == expected
    assert [u.unit_id for u in st.result.pool] == expected


async def test_search_keeps_the_match_off_the_shared_page_and_sends_the_definition(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    arguments = {"org": "o", "namespace": "ns", "query": QUERY}
    req, shared = _request(**arguments), _page()
    op = OPERATIONS_BY_NAME["code.search"]
    target = gates.authz_target(op, org="o", namespace="ns", auth=None)
    call = mcp_call._AdmittedCall(
        1,
        op,
        req,
        arguments,
        None,
        "r",
        "",
        "ns",
        "o",
        target,
        toolset="coding",
        fenced_structured=True,
    )
    monkeypatch.setattr(handler, "require_code_intel", lambda: None)
    monkeypatch.setattr(handler, "_single_search", AsyncMock(return_value=shared))
    verify = AsyncMock(return_value=(OWNER, "client.message"))
    monkeypatch.setattr(lookup, "check_public_import", verify)
    monkeypatch.setattr(post_rows, "post_handler_rows", AsyncMock())
    monkeypatch.setattr(read_receipts, "flush_deferred", AsyncMock())
    with (
        request_work.bind(request_work.RequestWork()),
        bind_budget(ReplyBudget()),
        invocation.bind({"caller_type": "plugin"}),
    ):
        out = await handler._code_search(req)
        reply = await mcp_outcome._success_response(call, out, 0, (None, None), None)
    assert verify.await_args is not None and verify.await_args.args[:2] == ("o", "ns")
    assert shared._public_import is None
    sent = reply["result"]
    assert sent["structuredContent"] == json.loads(sent["content"][0]["text"])
    assert sent["structuredContent"]["results"][1]["body"] == BODY
    assert "_public_import" not in sent["content"][0]["text"]
