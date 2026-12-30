"""A file picker can return one index definition without a model selection."""

from __future__ import annotations

from dataclasses import replace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest
from loom.code import CodeClient

from tests.unit.test_sdk_file_linked_preview import (
    _FILES,
    _HEAD,
    _ORIGIN,
    _QUERY,
    _TARGET,
    _catalog,
    _row,
)

pytestmark = pytest.mark.asyncio


def _definition(**changes: Any) -> dict[str, Any]:
    row = dict(
        path="pkg/reader.py",
        symbol="pkg.reader::Reader",
        start_line=6,
        end_line=15,
        tier="treesitter",
        kind="symbol",
    )
    row.update(changes)
    return row


def _answer(**changes: Any) -> dict[str, Any]:
    return {"definitions": [_definition()], "ambiguous": False, "trace_run_id": "symbol", **changes}


def _agent(*answers: dict[str, Any]) -> Any:
    agent = Mock(org="docs")
    agent.transport.post = AsyncMock(side_effect=answers)
    return agent


@pytest.mark.parametrize(
    "query", ["Reader", "HTTP2Reader", "file_reader", "pkg.reader.Reader", "reader::Reader"]
)
async def test_one_exact_name_finishes_before_search(query: str) -> None:
    name = query if query.isidentifier() else "Reader"
    result = _answer(definitions=[_definition(symbol="pkg.reader::" + name)])
    agent = _agent(result)
    decision = await CodeClient(agent).file_selection(query, namespace="code-lib")
    assert decision.path == "pkg/reader.py"
    assert decision.shortlist == ("pkg/reader.py",)
    assert decision.definition is result
    assert decision.preview is None
    agent.transport.post.assert_awaited_once_with(
        "/v1/code.symbol",
        {
            "org": "docs",
            "namespace": "code-lib",
            "name": query,
            "include_body": False,
            "include_relationships": False,
            "include_examples": False,
            "include_lessons": False,
            "include_history": False,
            "lead": False,
        },
    )


async def test_server_ignoring_relationship_option_keeps_the_complete_reply() -> None:
    reply = _answer(ignored_args=["include_relationships"], documented_in=[{"path": "guide.md"}])
    agent = _agent(reply)
    decision = await CodeClient(agent).file_selection("Reader", namespace="code-lib")
    assert decision.path == "pkg/reader.py"
    assert decision.definition is reply
    agent.transport.post.assert_awaited_once()


@pytest.mark.parametrize(
    "query", ["where is the reader?", "reader", "1 + 2", "dir/module.py", "reader.py:9"]
)
async def test_no_extra_definition_request_on_prose(query: str) -> None:
    result = {"results": [], "abstain": True, "note": "index is incomplete"}
    agent = _agent(result)
    decision = await CodeClient(agent).file_selection(query, namespace="code-lib")
    assert decision.definition is None
    assert decision.preview is result
    assert decision.path is None
    agent.transport.post.assert_awaited_once_with(
        "/v1/code.search",
        {
            "org": "docs",
            "namespace": "code-lib",
            "query": query,
            "bodies": "preview",
            "top_k": 8,
            "annotate": False,
            "include_lessons": False,
            "llm_legs": "none",
            "rerank": "none",
        },
    )


@pytest.mark.parametrize(
    "reply",
    [
        _answer(ambiguous=True),
        _answer(ambiguous=None),
        _answer(definitions=[]),
        _answer(definitions=[_definition(), _definition(path="other.py")]),
        _answer(definitions=[_definition(symbol="pkg.reader::reader")]),
        _answer(definitions=[_definition(symbol="pkg.other::Reader")]),
        _answer(definitions=[_definition(path="tests/test_reader.py")]),
        _answer(resolved_by="registration"),
        _answer(candidates=[{}]),
        _answer(partial=True),
        _answer(epistemic="partial"),
        _answer(coverage={"complete": False}),
        _answer(as_of={"stale": True}),
        _answer(as_of={"status": "fresh", "failing_tiers": [{"tier": "scip"}]}),
        _answer(fanout=True),
        _answer(definitions=[_definition(namespace="code-other")]),
        _answer(definitions=[_definition(path="../other.py")]),
        _answer(definitions=[_definition(path="pkg/reader.py\nnext")]),
        _answer(definitions=[_definition(start_line=0)]),
        _answer(definitions=[None]),
    ],
)
async def test_uncertain_definitions_leave_the_full_preview_to_the_caller(
    reply: dict[str, Any],
) -> None:
    preview = {"abstain": False, "results": [{"path": "lib/a.py"}], "trace_run_id": "preview"}
    agent = _agent(reply, preview)
    decision = await CodeClient(agent).file_selection("reader::Reader", namespace="code-lib")
    assert decision.path is None
    assert decision.definition is reply and decision.preview is preview
    calls = agent.transport.post.await_args_list
    assert [c.args[0] for c in calls] == ["/v1/code.symbol", "/v1/code.search"]
    for c in calls:
        assert c.args[1]["org"] == "docs" and c.args[1]["namespace"] == "code-lib"


def _scope_reply(*paths: str, **changes: Any) -> dict[str, Any]:
    return {
        "results": [
            _row(p) if p in (_ORIGIN, _TARGET) else dict(_row(_ORIGIN), path=p, kind="other")
            for p in paths
        ],
        "as_of": {"status": "fresh", "commit": _HEAD},
        "retrieval_risk": "low",
        **changes,
    }


@pytest.mark.parametrize("defer", [False, True])
@pytest.mark.parametrize(
    "query",
    [
        _QUERY,
        "How does checkout find the file path?",
        "How does the parser normalize a filename?",
        "When does checkout reject an empty path?",
        "How does the file parser validate the header.",
        "Where is the output path calculated?",
        "How is the   input file normalized.",
        "Where is the parcel weight added?",
        "Where does checkout calculate the output path?",
        "Where does the resolver normalize a filename?",
        "Where is the input path validated?",
        "How does checkout store the source file?",
        "How does this code normalize a path?",
        "How is the source file saved?",
        "How does the path resolver normalize a directory?",
        "A receipt shows two totals. How does checkout normalize a directory? Which rates qualify?",
        "How does checkout implement the rounding rule?",
        "How does checkout define the minimum amount?",
        "When did checkout round the amount?",
        "When was the final amount calculated?",
        "When were the package weights added?",
        "How is the file path stored?",
        _QUERY.replace(", and how", " and how"),
        "A receipt shows two totals. When did checkout add the charge? Which rates qualify?",
        "Missing input causes a warning. How does checkout add tax? Which rates qualify?",
        "My handler runs on a read-only value. How does checkout add tax? Which rates qualify?",
        "After submission I see two totals. How does checkout add tax? Which rates qualify?",
        "Leaving the field blank prints a warning, yet entering zero works. "
        "How does checkout add tax? Which rates qualify?",
        "A report appears on the console but not in the archive. "
        "When does the output writer switch destinations? Which channels qualify?",
    ],
)
async def test_only_a_blocked_preview_retries_and_keeps_both_traces(
    defer: bool, query: str
) -> None:
    sources = _catalog()
    catalog = replace(sources.catalog, extension=".py")
    reader = Mock(return_value=_FILES)
    index = (
        catalog.defer_sources(reader, expected_commit=catalog.commit)
        if defer
        else replace(sources, catalog=catalog)
    )
    assert index
    first = _scope_reply("src/messages.json", _ORIGIN, trace_run_id="first")
    retry = _scope_reply(_ORIGIN, _TARGET, trace_run_id="second")
    agent = _agent(first, retry)
    agent.org = catalog.org
    choice = await CodeClient(agent).file_selection(
        query, namespace=catalog.namespace, sources=index
    )
    one, two = agent.transport.post.await_args_list
    assert one.args[1]["query"] == query and "path_globs" not in one.args[1]
    assert two.args == ("/v1/code.search", {**one.args[1], "path_globs": ["**/*.py"]})
    assert choice.preview is retry
    assert choice.previews == (first, retry)
    assert reader.call_count <= 1


async def test_a_supported_choice_does_not_retry_for_an_unrelated_hit() -> None:
    sources = _catalog()
    catalog = replace(sources.catalog, extension=".py")
    first = _scope_reply(_ORIGIN, "src/messages.json")
    first["results"][0]["symbol"] = "src.submit::submit"
    agent = _agent(first)
    agent.org = catalog.org
    choice = await CodeClient(agent).file_selection(
        "Where is submit?", namespace=catalog.namespace, sources=replace(sources, catalog=catalog)
    )
    agent.transport.post.assert_awaited_once()
    assert choice.shortlist == (_ORIGIN,) and choice.preview is first


@pytest.mark.parametrize(
    "bad",
    [
        _scope_reply(_ORIGIN, partial=True),
        _scope_reply(_ORIGIN, retrieval_risk="high"),
        _scope_reply(_ORIGIN, namespace="another"),
        _scope_reply(_ORIGIN, as_of={"status": "fresh", "commit": "f" * 40}),
        _scope_reply("src/unlisted.py"),
        _scope_reply("src/plain.json"),
        _scope_reply(_ORIGIN, ignored_args=["path_globs"]),
        _scope_reply(abstain=True),
        {"results": [None]},
    ],
)
async def test_invalid_retry_retains_the_initial_preview_without_reading_source(
    bad: dict[str, Any],
) -> None:
    sources = _catalog()
    catalog = replace(sources.catalog, extension=".py")
    reader = Mock()
    deferred = catalog.defer_sources(reader, expected_commit=catalog.commit)
    assert deferred
    first = _scope_reply("src/messages.json")
    agent = _agent(first, bad)
    agent.org = catalog.org
    choice = await CodeClient(agent).file_selection(
        _QUERY, namespace=catalog.namespace, sources=deferred
    )
    assert choice.preview is first and choice.previews == (first, bad)
    assert not choice.shortlist
    assert agent.transport.post.await_args.args[1]["path_globs"] == ["**/*.py"]
    reader.assert_not_called()


@pytest.mark.parametrize(
    "first",
    [
        _scope_reply(_ORIGIN, _TARGET),
        _scope_reply("src/messages.json", partial=True),
        _scope_reply("src/messages.json", ambiguous=True),
        _scope_reply("src/messages.json", route="symbol_miss_hybrid"),
        _scope_reply("src/messages.json", set_changed=True),
        _scope_reply("src/messages.json", namespaces_unread_count=1),
        _scope_reply("src/messages.json", not_covered=True),
        _scope_reply("src/messages.json", org="elsewhere"),
        _scope_reply("src/messages.json", retrieval_risk="high"),
        _scope_reply("src/messages.json", as_of={"status": "fresh", "commit": "f" * 40}),
        _scope_reply("src/messages.json", as_of={"status": "stale", "commit": _HEAD}),
        _scope_reply("src/messages.json", "src/absent.py"),
        _scope_reply("docs/guide.md", _ORIGIN),
        _scope_reply(results=[dict(_row(_ORIGIN), path="src/a.json", tier="overlay")]),
        _scope_reply(results=[dict(_row(_ORIGIN), path="src/a.json", body="invalid")]),
    ],
)
async def test_preview_does_not_retry_an_invalid_or_inspectable_response(
    first: dict[str, Any],
) -> None:
    sources = _catalog()
    catalog = replace(sources.catalog, extension=".py")
    agent = _agent(first)
    agent.org = catalog.org
    choice = await CodeClient(agent).file_selection(
        _QUERY, namespace=catalog.namespace, sources=replace(sources, catalog=catalog)
    )
    agent.transport.post.assert_awaited_once()
    assert choice.preview is first and choice.previews == (first,)


@pytest.mark.parametrize(
    ("query", "changes"),
    [
        ("Where is the parcel weight added?", {"org": "different"}),
        ("Where is the parcel weight added?", {"namespace": "different"}),
        ("Where is the parcel weight added?", {"path_prefix": "src/"}),
        ("Where is the parcel weight added?", {"extension": ""}),
        ("Where do the tests cover the tariff?", {}),
        ("How do the docs explain the tariff?", {}),
        ("Where does the README explain the tariff?", {}),
        ("How does pytest check the tariff?", {}),
        ("Where is the tariff implemented and documented?", {}),
        ("Where is Reader defined?", {}),
        ("Where is the Reader class?", {}),
        ("Please locate Reader.", {}),
        ("Where can I find Reader?", {}),
        ("Where is  Reader?", {}),
        ("Where is the Reader class located?", {}),
        ("Where does the reader live?", {}),
        ("Where does the source file for checkout live?", {}),
        ("Where does the source file for checkout live relative to the repository root?", {}),
        ("Where does the checkout write handler live relative to the root?", {}),
        ("What does the full repository path to the invoice service look like?", {}),
        ("What does the full repository path to the read service look like?", {}),
        (
            "A receipt shows two totals. How does checkout add the charge? Which directory contains checkout?",
            {},
        ),
        (
            "A receipt shows two totals. Which folder contains checkout? How does checkout add the charge?",
            {},
        ),
        (
            "A receipt shows two totals. How does checkout add the charge? What is the module path?",
            {},
        ),
        ("Where does the invoice service reside relative to the root?", {}),
        ("How does the full path to the invoice service look?", {}),
        ("Where does the implementation of the invoice service go?", {}),
        ("Where is the source file for checkout stored?", {}),
        *(
            (f"Where does the project {verb} the source file for checkout?", {})
            for verb in ("store", "save", "place", "write", "create", "generate", "find", "load")
        ),
        *(
            (f"Where is the source file for checkout {verb}?", {})
            for verb in ("saved", "placed", "written", "generated", "read")
        ),
        ("Where does the build save the checkout handler?", {}),
        ("Where does the project store the checkout service?", {}),
        ("Where does the build find the checkout handler?", {}),
        ("Where does the build put the checkout module?", {}),
        ("Where does the project keep the checkout source?", {}),
        ("Where does checkout write the receipt?", {}),
        ("Where is the receipt written?", {}),
        ("Where do we find the checkout source file?", {}),
        ("Where does the process set the repository directory?", {}),
        (
            "A receipt shows two totals. How does checkout add tax? "
            "Where does the project store the checkout module?",
            {},
        ),
        ("Where does the invoice service live?", {}),
        ("Where does the invoice service reside?", {}),
        ("Where does checkout apply the tariff and show me the file path?", {}),
        *(
            (f"{preface}. How does checkout add tax? Which rates qualify?", {})
            for preface in (
                "I need the source path",
                "Review the invoice service",
                "Fix the invoice service",
                "The checkout tax calculation",
                "I would like the service location",
                "Please fix the invoice service",
                "After submission fix the invoice service",
                "I see two totals and need their source",
                "A receipt shows two totals, fix the invoice service",
                "A receipt shows two totals and correct the calculation",
                "A receipt shows two totals could you fix the invoice",
                "The directory contains two source files",
                "The service has a bug that needs fixing",
            )
        ),
        *(
            (f"A receipt shows two totals. {questions}", {})
            for questions in (
                "Find the source path, how does checkout add tax? Which rates qualify?",
                "Fix the invoice service, how does checkout add tax? Which rates qualify?",
                "How does checkout add tax? Review the service, which rates qualify?",
                "How does checkout add tax? Which rates qualify and who owns the source?",
                "How does checkout add tax? What do I need to fix this?",
                "Which rates qualify? How does checkout add tax plus update the service?",
                "Which source owns it? How does checkout add tax?",
                "How does checkout add tax? What is the exact line?",
                "How does checkout add tax? Which handler should be updated?",
                "How does checkout add tax? Which rates qualify with the relevant source included?",
                "How does checkout add tax? What can i change to fix this?",
            )
        ),
        ("How does checkout apply tax and can you locate the source file?", {}),
        ("How does checkout apply tax with the full file path?", {}),
        ("How does checkout apply tax including the source line?", {}),
        ("How does checkout apply tax before showing the source file?", {}),
        ("How does checkout apply tax provide the file path?", {}),
        ("How does checkout apply tax and could you please locate the source file?", {}),
        ("How does checkout apply tax and can you find the source file?", {}),
        ("How does checkout apply tax plus would you name the enclosing directory?", {}),
        ("How does checkout apply tax followed by a list of the source files?", {}),
        ("How does checkout apply tax could you point me to the source?", {}),
        ("How does checkout validate the input and return the result?", {}),
        ("How does checkout round the amount then calculate the tax?", {}),
        (
            "A receipt shows two totals. How does checkout add the charge? "
            "Which rates qualify and can you name the owner?",
            {},
        ),
        ("How does checkout apply the tariff then list the source files?", {}),
        ("Why does checkout round the amount and locate the source file?", {}),
        ("Where does the service define the invoice class?", {}),
        ("A report shows a failure. How does checkout add the charge? Where is Reader?", {}),
        ("The response is unexpectedly empty. Where is Reader? Please locate Parser.", {}),
        ("Where is the Reader class defined?", {}),
        ("Which file contains the definition of Reader?", {}),
        ("Show me the declaration for the Reader class.", {}),
        ("Where is the invoice service implemented?", {}),
        ("Which path contains the invoice service?", {}),
        ("Where is the path to the invoice service?", {}),
        ("Where is the file that handles invoices?", {}),
        ("Where can I find the file that handles invoices?", {}),
        ("What is the repository path for the invoice service?", {}),
        ("How do I find the invoice service filename?", {}),
        ("Give the exact source location for the invoice service.", {}),
        ("Which directory holds the invoice service?", {}),
        ("How does checkout find the file path, and where is that file?", {}),
        ("Which two files hold the invoice service?", {}),
        ("Show the source paths for the invoice service.", {}),
        ("Where is Reader?", {}),
        ("Where is `submit`?", {}),
        ("Where is invoice::Reader implemented?", {}),
        ("How is the parcelWeight rounded?", {}),
        ("Where does the calculate_tariff helper return?", {}),
        ("How does submit.py differ from submit.ts?", {}),
        ("Where is the reference to src/submit?", {}),
        ("tariff", {}),
        ("parcel::Reader", {}),
    ],
)
async def test_only_matching_prose_searches_use_the_catalog_extension(
    query: str, changes: dict[str, str]
) -> None:
    sources = _catalog()
    catalog = replace(sources.catalog, **({"extension": ".py"} | changes))
    agent = _agent(_scope_reply("src/messages.json"), _scope_reply("src/messages.json"))
    agent.org = sources.catalog.org
    await CodeClient(agent).file_selection(
        query, namespace=sources.catalog.namespace, sources=replace(sources, catalog=catalog)
    )
    op, request = agent.transport.post.await_args.args
    assert op == "/v1/code.search" and "path_globs" not in request
    assert sum(c.args[0] == op for c in agent.transport.post.await_args_list) == 1


async def test_permission_error_is_not_a_miss() -> None:
    agent = _agent()
    agent.transport.post.side_effect = PermissionError
    with pytest.raises(PermissionError):
        await CodeClient(agent).file_selection("Reader", namespace="code-lib")
    assert agent.transport.post.await_count == 1


@pytest.mark.parametrize("namespace", ["", "-", "  ", " code-lib "])
async def test_repository_is_required(namespace: str) -> None:
    agent = _agent()
    with pytest.raises(ValueError, match="namespace"):
        await CodeClient(agent).file_selection("Reader", namespace=namespace)
    agent.transport.post.assert_not_called()


def _preview(*rows: tuple[str, str], **changes: Any) -> dict[str, Any]:
    return {
        "as_of": {"status": "fresh", "stale": False, "commit": "a" * 40},
        "retrieval_risk": "low",
        "results": [
            {
                "path": path,
                "symbol": symbol,
                "via": "both",
                "start_line": 1,
                "end_line": 4,
                "body": "1\tclass Service:\n",
                "granularity": "preview",
                "elided": False,
                "next": "code.read expected_commit=" + "a" * 40,
            }
            for path, symbol in rows
        ],
        **changes,
    }


def _package(name: str, **changes: Any) -> dict[str, Any]:
    result = _preview(("reader.go", name), route="symbol_exact")
    result["results"][0].update(kind="symbol", via="symbol", body="1\tfunc Read() {}\n")
    result.update(changes)
    return result


def _rate_limit_preview(opening: str, extension: str) -> dict[str, Any]:
    preview = _preview(
        ("src/limits." + extension, "src.limits::RateLimits"),
        ("src/backend.ts", "src.backend::enforceRateLimits"),
        ("src/clock.ts", "src.clock::now"),
    )
    limits, backend, clock = preview["results"]
    limits.update(kind="class_skeleton", body=f"1\t{opening}\n2\t  capacity: number;\n3\t}}\n")
    backend.update(
        kind="function",
        end_line=3,
        body=(
            "1\texport function enforceRateLimits(amount: number, capacity: number) {\n"
            "2\t  return amount <= capacity;\n3\t}\n"
        ),
    )
    clock.update(
        kind="function",
        end_line=3,
        body="1\texport function now() {\n2\t  return Date.now();\n3\t}\n",
    )
    return preview


@pytest.mark.parametrize(
    ("opening", "extension"),
    [
        ("export interface RateLimits {", "ts"),
        ("export type RateLimits = {", "tsx"),
        ("export default interface RateLimits<T> {", "mts"),
        ("declare type RateLimits = {", "cts"),
    ],
)
@pytest.mark.parametrize("report", ["", "Requests always succeed after a burst. "])
async def test_a_type_opening_cannot_settle_a_behavior_question_by_filename(
    opening, extension, report
):
    from loom.file_selection import tool_files

    preview = _rate_limit_preview(opening, extension)
    agent = _agent(preview)
    query = report + "Where does the token bucket enforce rate limits?"
    answer = await CodeClient(agent).file_selection(query, namespace="code-lib")
    assert answer.preview is preview
    agent.transport.post.assert_awaited_once()
    # The preview shows an alternative, but its name alone cannot prove the action.
    assert not answer.shortlist
    assert tool_files(query, "code-lib", preview) == (None, ())

    preview["results"].pop(1)
    answer = await CodeClient(_agent(preview)).file_selection(query, namespace="code-lib")
    assert not answer.shortlist
    assert tool_files(query, "code-lib", preview) == (None, ())


@pytest.mark.parametrize(
    ("opening", "query"),
    [
        ("export interface RateLimits {", "Where is the rate limits interface declared?"),
        (
            "export interface RateLimits {",
            "Show the rate limits interface that I need to implement",
        ),
        (
            "export interface RateLimits {",
            "Where is the rate limits interface implemented by the gateway declared?",
        ),
        (
            "export interface RateLimits {",
            "Show the declaration of the rate limits interface I implemented.",
        ),
        (
            "export interface RateLimits {",
            "Show the definition of the rate limits interface used by this implementation.",
        ),
        ("export interface RateLimits {", "Show the rate limits interface I implemented."),
        ("export interface RateLimits {", "Where is the rate limits interface I implemented?"),
        (
            "export interface RateLimits {",
            "Where is the rate limits interface that the gateway implemented?",
        ),
        ("export type RateLimits = {", "Where is the rate limits type defined?"),
        ("export interface RateLimits {", "rate limits"),
        ("export class RateLimits {", "Where does the token bucket enforce rate limits?"),
    ],
)
async def test_a_type_question_or_a_concrete_class_can_keep_the_filename(opening, query):
    from loom.file_selection import tool_files

    preview = _rate_limit_preview(opening, "ts")
    answer = await CodeClient(_agent(preview)).file_selection(query, namespace="code-lib")
    assert answer.shortlist == ("src/limits.ts",)
    assert tool_files(query, "code-lib", preview) == (None, answer.shortlist)


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("Where is RateLimits implemented?", ()),
        ("Where is RateLimits declared?", ("src/limits.ts",)),
        ("Where is RateLimits?", ("src/limits.ts",)),
        ("Which file implements the rate limits interface?", ()),
        ("Which class implements RateLimits?", ()),
        ("Where is the rate limits interface implemented?", ()),
        ("Where is the rate limits interface I implemented?", ("src/limits.ts",)),
        (
            "Where is the rate limits interface that the gateway implemented?",
            ("src/limits.ts",),
        ),
        ("Show the declaration of the rate limits interface I implemented.", ("src/limits.ts",)),
        (
            "Show the definition of the rate limits interface used by this implementation.",
            ("src/limits.ts",),
        ),
    ],
)
async def test_a_single_type_preview_still_needs_the_right_declaration(query, expected):
    from loom.file_selection import tool_files

    preview = _rate_limit_preview("export interface RateLimits {", "ts")
    preview["results"] = preview["results"][:1]
    answer = await CodeClient(_agent(preview)).file_selection(query, namespace="code-lib")
    assert answer.shortlist == expected
    first = expected[0] if expected else None
    assert tool_files(query, "code-lib", preview) == (first, expected)


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("Where is Decoder?", ("src/decoder.ts",)),
        ("Where is `Decoder`?", ("src/decoder.ts",)),
        ("Where is Decoder implemented?", ()),
        ("Where does Decoder live?", ("src/decoder.ts",)),
    ],
)
async def test_a_simple_type_name_is_a_location_request(query, expected):
    from loom.file_selection import tool_files

    preview = _rate_limit_preview("export interface Decoder {", "ts")
    row = preview["results"][0]
    row.update(path="src/decoder.ts", symbol="src.decoder::Decoder")
    preview["results"] = [row]
    answer = await CodeClient(_agent(preview)).file_selection(query, namespace="code-lib")
    assert answer.shortlist == expected
    first = expected[0] if expected else None
    assert tool_files(query, "code-lib", preview) == (first, expected)


@pytest.mark.parametrize("name", ["implementation.RateLimits", "src.implementation::RateLimits"])
async def test_implementation_in_the_package_name_is_not_a_request(name):
    from loom.file_selection import tool_files

    preview = _rate_limit_preview("export interface RateLimits {", "ts")
    row = preview["results"][0]
    row.update(path="src/implementation.ts", symbol="src.implementation::RateLimits")
    preview["results"] = [row]
    query = f"Where is {name} declared?"
    answer = await CodeClient(_agent(preview)).file_selection(query, namespace="code-lib")
    assert answer.shortlist == ("src/implementation.ts",)
    assert tool_files(query, "code-lib", preview) == ("src/implementation.ts", answer.shortlist)


@pytest.mark.parametrize(
    ("query", "name"),
    [
        ("Where does the token bucket enforce limits?", "formatTokenBucket"),
        ("Where does the token bucket enforce rate limits?", "formatRateLimits"),
    ],
)
async def test_rejecting_a_type_cannot_promote_a_different_operation(query, name):
    from loom.file_selection import tool_files

    preview = _rate_limit_preview("export interface RateLimits {", "ts")
    preview["results"][1].update(
        symbol=f"src.backend::{name}",
        body=f"1\texport function {name}(n: number) {{\n2\t  return n.toString();\n3\t}}\n",
    )
    answer = await CodeClient(_agent(preview)).file_selection(query, namespace="code-lib")
    assert not answer.shortlist
    assert tool_files(query, "code-lib", preview) == (None, ())


@pytest.mark.parametrize(("verb", "expected"), [("format", ()), ("enforce", ("src/backend.ts",))])
async def test_a_concrete_function_needs_more_than_the_words_in_the_type(verb, expected):
    from loom.file_selection import tool_files

    preview = _rate_limit_preview("export interface BudgetLimits {", "ts")
    preview["results"][0].update(symbol="src.limits::BudgetLimits")
    function = verb + "BudgetLimits"
    preview["results"][1].update(
        symbol="src.backend::" + function,
        body=f"1\texport function {function}(n: number) {{\n2\t  return n <= 3;\n3\t}}\n",
    )
    query = "Where does the token bucket enforce budget limits?"
    answer = await CodeClient(_agent(preview)).file_selection(query, namespace="code-lib")
    assert not answer.shortlist
    assert tool_files(query, "code-lib", preview) == (None, ())
    # An explicit request for the function still needs a matching declaration.
    preview["results"] = preview["results"][1:2]
    answer = await CodeClient(_agent(preview)).file_selection(
        "Where is enforceBudgetLimits declared?", namespace="code-lib"
    )
    assert answer.shortlist == expected


@pytest.mark.parametrize(
    ("question", "expected"),
    [
        ("Where is the Implementation interface declared?", ("src/implementation.ts",)),
        ("Show the interface Implementation.", ("src/implementation.ts",)),
        ("Where is the `Implementation` type defined?", ("src/implementation.ts",)),
        ("Show me the Implementation implementation.", ()),
    ],
)
async def test_an_implementation_type_keeps_its_own_name(question, expected):
    from loom.file_selection import tool_files

    preview = _rate_limit_preview("export interface Implementation {", "ts")
    row = preview["results"][0]
    row.update(path="src/implementation.ts", symbol="src.implementation::Implementation")
    preview["results"] = [row]
    answer = await CodeClient(_agent(preview)).file_selection(question, namespace="code-lib")
    assert answer.shortlist == expected
    first = expected[0] if expected else None
    assert tool_files(question, "code-lib", preview) == (first, expected)


@pytest.mark.parametrize(
    ("name", "query"),
    [
        ("batchLimits", "Where does the batch importer enforce rate limits?"),
        ("batchRateLimits", "Where does the batch importer enforce rate limits?"),
        ("batchRateLimits", "Where does the importer enforce batch rate limits?"),
        ("defaultRateLimits", "Where does the gateway enforce default rate limits?"),
    ],
)
async def test_an_incidental_noun_cannot_promote_another_function(name, query):
    from loom.file_selection import tool_files

    preview = _rate_limit_preview("export interface RateLimits {", "ts")
    preview["results"][1].update(
        symbol=f"src.backend::{name}",
        body=f"1\texport function {name}() {{\n2\t  return {{ maxBatchSize: 100 }};\n3\t}}\n",
    )
    answer = await CodeClient(_agent(preview)).file_selection(query, namespace="code-lib")
    assert not answer.shortlist
    assert tool_files(query, "code-lib", preview) == (None, ())


@pytest.mark.parametrize("name", ["/.stream::Read", "src.io-core::Reader.Read"])
async def test_exact_package_preview_can_suggest_a_file_without_another_read(name: str):
    answer = _package(name)
    agent = _agent(answer)
    result = await CodeClient(agent).file_selection(name, namespace="code-lib")
    assert result.shortlist == ("reader.go",)
    assert result.definition is None and result.path is None
    assert result.preview is answer
    agent.transport.post.assert_awaited_once()
    assert agent.transport.post.await_args.args[0] == "/v1/code.search"


@pytest.mark.parametrize(
    "changes",
    [
        {"route": "hybrid"},
        {"next_cursor": "more"},
        {"note": 'Preview omits results. Use bodies="auto" to page the ranking.'},
        {"retrieval_work": {"preview_omitted": 1}},
        {"coverage": {"audience": "partial"}},
        {"as_of": {"status": "behind", "commit": "a" * 40}},
        {"namespace": "code-b"},
        {"partial": True},
    ],
)
async def test_incomplete_package_preview_needs_review(changes: dict[str, Any]):
    name = "/.stream::Read"
    agent = _agent(_package(name, **changes))
    result = await CodeClient(agent).file_selection(name, namespace="code-lib")
    assert not result.shortlist
    agent.transport.post.assert_awaited_once()


@pytest.mark.parametrize(
    "changes",
    [
        {"via": "both"},
        {"kind": "chunk"},
        {"next": "code.read expected_commit=" + "b" * 40},
        {"symbol": "src.io-core::Reader::Read"},
        {"symbol": "other.src.io-core::Reader.Read"},
        {"path": "tests/reader.go"},
    ],
)
async def test_package_suggestion_requires_the_verified_declaration(changes: dict[str, Any]):
    name = "src.io-core::Reader.Read"
    answer = _package(name)
    answer["results"][0].update(changes)
    result = await CodeClient(_agent(answer)).file_selection(name, namespace="code-lib")
    assert not result.shortlist


async def test_hybrid_package_hit_keeps_the_agreement_between_search_legs():
    name = "/.stream::Reader::Read"
    answer = _package(name, route="hybrid")
    answer["results"][0].update(via="both", kind="function")
    result = await CodeClient(_agent(answer)).file_selection(name, namespace="code-lib")
    assert result.shortlist == ("reader.go",)


async def test_second_package_owner_keeps_the_preview_open():
    name = "/.stream::Read"
    answer = _package(name)
    answer["results"].append(dict(answer["results"][0], path="other.go"))
    result = await CodeClient(_agent(answer)).file_selection(name, namespace="code-lib")
    assert not result.shortlist


@pytest.mark.parametrize(
    ("query", "rows", "expected"),
    [
        (
            "message dispatch",
            [("lib/messages.py", ""), ("lib/client.py", "")],
            ("lib/messages.py",),
        ),
        ("authentication flow", [("pkg/_auth.py", ""), ("pkg/misc.py", "")], ("pkg/_auth.py",)),
        ("data mapping", [("pkg/data.py", ""), ("src/data.py", "")], ()),
        ("media export helpers", [("pkg/helpers.py", ""), ("src/media/export.py", "")], ()),
        ("data handling", [("pkg/io.py", ""), ("pkg/data.py", "")], ()),
        ("why do retries work", [("pkg/retry.py", "")], ()),
        ("read options", [("tests/options.py", ""), ("src/options.py", "")], ("src/options.py",)),
        (
            "follow Buffer.push to write_page",
            [
                ("lib/mem.py", "lib.mem::Buffer::push"),
                ("lib/io.py", "lib.io::write_page"),
                ("lib/noise.py", ""),
            ],
            ("lib/mem.py", "lib/io.py"),
        ),
        (
            "follow Buffer.push to write_page",
            [
                ("lib/mem.py", "lib.mem::Buffer::push"),
                ("lib/io.py", "lib.io::write_page"),
                ("lib/other.py", "lib.other::write_page"),
            ],
            (),
        ),
        ("trace save_file to MissingTarget", [("src/save.py", "src.save::save_file")], ()),
    ],
)
async def test_shortlist_keeps_the_original_evidence(
    query: str, rows: list[tuple[str, str]], expected: tuple[str, ...]
) -> None:
    preview = _preview(*rows)
    agent = _agent(preview)
    result = await CodeClient(agent).file_selection(query, namespace="code-lib")
    assert result.shortlist == expected
    assert result.path is None and result.preview is preview
    agent.transport.post.assert_awaited_once()


@pytest.mark.parametrize(
    "change",
    [
        {"retrieval_risk": "medium"},
        {"partial": True},
        {"as_of": {"stale": True}},
        {"as_of": {}},
        {"abstain": True},
        {"coverage": {"complete": False}},
        {"fanout": True},
        {"legs_timed_out": ["lexical"]},
        {"epistemic": "partial"},
        {"results": [None]},
    ],
)
async def test_unreliable_preview_does_not_suggest_files(change: dict[str, Any]) -> None:
    preview = _preview(("src/reader.py", ""), **change)
    result = await CodeClient(_agent(preview)).file_selection(
        "reader configuration", namespace="code-lib"
    )
    assert not result.shortlist and result.preview is preview


@pytest.mark.parametrize(
    "warning",
    [
        {"memo_stale": True, "memo_commit": "b" * 40},
        {"page_stale": True},
        {"page_fallback": "expired"},
        {"failing_tiers": [{"tier": "scip"}]},
    ],
)
async def test_a_fresh_head_does_not_override_a_preview_warning(warning: dict[str, Any]) -> None:
    preview = _preview(("src/reader.py", ""))
    preview["as_of"].update(warning)
    result = await CodeClient(_agent(preview)).file_selection(
        "reader configuration", namespace="code-lib"
    )
    assert not result.shortlist and result.preview is preview


@pytest.mark.parametrize(
    "change",
    [
        {"via": "vector"},
        {"path": "../reader.py"},
        {"namespace": "code-other"},
        {"next": ""},
        {"granularity": "card"},
        {"elided": True},
        {"body": "5\tdef invalid():\n"},
        {"start_line": False},
        {"symbol": 42},
        {"body": ""},
    ],
)
async def test_invalid_location_is_not_evidence(change: dict[str, Any]) -> None:
    preview = _preview(("src/reader.py", ""))
    preview["results"][0].update(change)
    result = await CodeClient(_agent(preview)).file_selection(
        "reader configuration", namespace="code-lib"
    )
    assert not result.shortlist and result.preview is preview


@pytest.mark.parametrize("suffix", [".pyi", ".d.ts", ".d.mts", ".d.cts", ".D.TS"])
async def test_a_type_stub_can_explain_a_result_but_cannot_supply_an_implementation(
    suffix: str,
) -> None:
    path = f"src/reader{suffix}"
    symbol = _answer(definitions=[_definition(path=path)])
    preview = _preview((path, "pkg.reader::Reader"))
    agent = _agent(symbol, preview)
    result = await CodeClient(agent).file_selection("Reader", namespace="code-lib")
    assert not result.path and not result.shortlist
    assert result.definition is symbol and result.preview is preview
    scan = await CodeClient(_agent(preview)).file_selection("reader options", namespace="code-lib")
    assert not scan.shortlist and scan.preview is preview


@pytest.mark.parametrize("weak", [False, True])
async def test_bare_function_name_keeps_each_matching_owner(weak: bool) -> None:
    preview = _preview(
        ("pkg/store.py", "pkg.store::Store::put"),
        ("pkg/model.py", "pkg.model::put::validate"),
        ("pkg/api.py", "pkg.api::put"),
    )
    for row in preview["results"]:
        row["kind"] = "function"
    if weak:
        preview["results"][-1]["via"] = "vector"
    agent = _agent(preview)
    result = await CodeClient(agent).file_selection("put", namespace="code-lib")
    assert result.shortlist == (() if weak else ("pkg/store.py", "pkg/api.py"))
    assert result.path is None and result.preview is preview
    agent.transport.post.assert_awaited_once()


@pytest.mark.parametrize(
    ("query", "kind", "expected"),
    [
        ("where does ItemBuffer fill", "class_skeleton", ("src/io.py",)),
        ("explain Buffer", "class_skeleton", ()),
        ("where does πItemBuffer fill", "class_skeleton", ()),
        ("where does a\u0301ItemBuffer fill", "class_skeleton", ()),
        ("where does 9ItemBuffer fill", "class_skeleton", ()),
        ("how does ItemBuffer call open_file", "class_skeleton", ()),
        ("where does ItemBuffer fill", "other", ()),
    ],
)
async def test_one_named_declaration_in_a_single_preview(
    query: str, kind: str, expected: tuple[str, ...]
) -> None:
    preview = _preview(("src/io.py", "src.io::ItemBuffer"))
    preview["results"][0]["kind"] = kind
    result = await CodeClient(_agent(preview)).file_selection(query, namespace="code-lib")
    assert result.shortlist == expected
    assert result.path is None and result.preview is preview


async def test_a_named_declaration_preserves_unicode_components() -> None:
    preview = _preview(("src/io.py", "src.io::πBuffer"))
    preview["results"][0]["kind"] = "class"
    result = await CodeClient(_agent(preview)).file_selection(
        "explain `io::πBuffer`.", namespace="code-lib"
    )
    assert result.shortlist == ("src/io.py",)


@pytest.mark.parametrize("other", ["pkg.api::Put", "pkg.api::put_more", "pkg.api::put::x"])
async def test_a_topic_and_a_near_match_do_not_identify_two_functions(other: str) -> None:
    preview = _preview(("lib/app.py", "lib.app::put"), ("lib/api.py", other))
    for row in preview["results"]:
        row["kind"] = "function"
    result = await CodeClient(_agent(preview)).file_selection("put", namespace="code-lib")
    assert not result.shortlist


def _python_preview(*definitions: tuple[str, str, str], **changes: Any) -> dict[str, Any]:
    preview = _preview(*[(path, symbol) for path, symbol, _ in definitions], **changes)
    for row, (_, _, opening) in zip(preview["results"], definitions, strict=True):
        row["body"] = "".join(f"{i}\t{line}\n" for i, line in enumerate(opening.splitlines(), 1))
        row["kind"] = "class_skeleton" if opening.startswith("class ") else "function"
    return preview


async def test_file_selection_prefers_one_module_function_over_a_method() -> None:
    preview = _python_preview(
        ("pkg/cache.py", "pkg.cache::Cache::read", "    def read(self):"),
        ("pkg/io.py", "pkg.io::read", "async def read(stream):"),
    )
    result = await CodeClient(_agent(preview)).file_selection("read", namespace="code-lib")
    assert result.shortlist == ("pkg/io.py",)
    assert result.preview is preview and result.path is None
    assert preview["results"][0]["path"] == "pkg/cache.py"


@pytest.mark.parametrize(
    ("subject", "other", "expected"),
    [
        ("dispatch", "group_parcels", ()),
        ("dispatch", "groupGroup", ("pkg/dispatch.py",)),
        ("dispatch", "group_with", ("pkg/dispatch.py",)),
        ("dispatch", "group_dispatch", ("pkg/dispatch.py",)),
        ("dispatch_routes", "group_parcels", ("pkg/dispatch.py",)),
    ],
)
async def test_one_rival_declaration_can_explain_the_action(subject, other, expected) -> None:
    from loom.file_selection import tool_files

    preview = _python_preview(
        ("pkg/dispatch.py", f"pkg.dispatch::{subject}", f"def {subject}():"),
        ("pkg/worker.py", f"pkg.worker::{other}", f"def {other}():"),
    )
    query = "How does dispatch group parcels with matching routes?"
    result = await CodeClient(_agent(preview)).file_selection(query, namespace="code-lib")
    assert result.shortlist == expected
    assert result.preview is preview and result.path is None
    assert tool_files(query, "code-lib", preview) == (None, expected)


@pytest.mark.parametrize(
    ("path", "symbol", "opening", "supported"),
    [
        (
            "pkg/dispatch.py",
            "pkg.dispatch::DeliveryRoutes::dispatch",
            "    def dispatch(self):",
            True,
        ),
        ("pkg/dispatch.py", "pkg.dispatch::DeliveryRoutes::dispatch", "def dispatch():", False),
        ("routes/dispatch.py", "routes.dispatch::dispatch", "def dispatch():", False),
        ("pkg/dispatch.go", "pkg.routes::Dispatch", "func Dispatch() {", False),
        (
            "pkg/dispatch.go",
            "pkg.app::DeliveryRoutes::Dispatch",
            "func (r *DeliveryRoutes) Dispatch() {",
            True,
        ),
    ],
)
async def test_a_method_owner_can_support_the_subject_but_a_package_cannot(
    path: str, symbol: str, opening: str, supported: bool
) -> None:
    preview = _preview((path, symbol), ("pkg/worker.py", "pkg.worker::group_parcels"))
    first, other = preview["results"]
    first.update(kind="function", body=f"1\t{opening}\n")
    other.update(kind="function", body="1\tdef group_parcels():\n")
    query = "How does dispatch group parcels with matching routes?"
    result = await CodeClient(_agent(preview)).file_selection(query, namespace="code-lib")
    assert result.shortlist == ((path,) if supported else ())


@pytest.mark.parametrize(
    ("query", "path", "symbol", "opening"),
    [
        ("frame parsers", "lib/io.py", "lib.io::frameparser", "def frameparser(data):"),
        ("frame decoding", "lib/frames.py", "lib.frames::decode", "def decode(data):"),
        ("asset storage", "lib/io.py", "lib.io::Assets::load_assets", "    def load_assets(self):"),
        (
            "XML field helpers",
            "lib/io.py",
            "lib.io::XMLReader::read_field",
            "    def read_field(self):",
        ),
    ],
)
async def test_python_preview_corroborates_a_topic(
    query: str, path: str, symbol: str, opening: str
) -> None:
    preview = _python_preview(
        ("pkg/api.py", "pkg.api::process", "def process():"),
        (path, symbol, opening),
    )
    result = await CodeClient(_agent(preview)).file_selection(query, namespace="code-lib")
    assert result.shortlist == (path,)
    assert result.path is None and result.preview is preview


async def test_specific_module_name_needs_the_same_phrase_in_its_opening() -> None:
    preview = _python_preview(
        ("pkg/frames.py", "pkg.frames::Frame", "class Frame:"),
        ("pkg/frameparse.py", "", '"""Frame parsing and encoding."""'),
    )
    preview["results"][1].update(kind="other", lexical_rank=1)
    for expected in ("pkg/frameparse.py", "pkg/frames.py"):
        result = await CodeClient(_agent(preview)).file_selection(
            "frame parsing and encoding", namespace="code-lib"
        )
        assert result.shortlist == (expected,)
        preview["results"][1]["body"] = "1\timport sys\n"


async def test_python_preview_keeps_independent_owners_for_two_questions() -> None:
    preview = _python_preview(
        ("pkg/io.py", "pkg.io::read_frame", "def read_frame(stream):"),
        ("pkg/core.py", "pkg.core::FrameDecoder", "class FrameDecoder:"),
    )
    result = await CodeClient(_agent(preview)).file_selection(
        "Where does read_frame get data and where is the frame decoder?", namespace="code-lib"
    )
    assert result.shortlist == ("pkg/io.py", "pkg/core.py")
    assert result.preview is preview and result.path is None


@pytest.mark.parametrize(
    "change",
    [
        {"via": "vector"},
        {"namespace": "code-other"},
        {"path": "src/test_parser.py"},
        {"path": "src/io.js"},
        {"next": "code.read expected_commit=" + "b" * 40},
        {"kind": "other"},
        {"body": "1\t# def frameparser():\n"},
        {"body": "1\tdef frameparser_extra():\n"},
    ],
)
async def test_unverified_declaration_cannot_win_a_topic(change: dict[str, Any]) -> None:
    preview = _python_preview(("pkg/io.py", "pkg.io::frameparser", "def frameparser():"))
    preview["results"][0].update(change)
    result = await CodeClient(_agent(preview)).file_selection("frame parsers", namespace="code-lib")
    assert not result.shortlist


@pytest.mark.parametrize(
    ("path", "symbol", "opening"),
    [
        ("pkg/io.py", "pkg.io::frameparser", "def frameparser(data):"),
        (
            "plugins/foo-bar/src/io.py",
            "plugins.foo-bar.src.io::frameparser",
            "def frameparser(data):",
        ),
        (
            "pkg/io.py",
            "pkg.io::frameparser",
            'def frameparser(data):\n    """Decode a frame: pass a buffer of bytes."""\n    return parse(data)',
        ),
        (
            "pkg/io.py",
            "pkg.io::frameparser",
            "def frameparser(data):\n    if data is None: pass\n    return parse(data)",
        ),
    ],
)
async def test_two_matching_declarations_leave_the_choice_open(
    path: str, symbol: str, opening: str
) -> None:
    preview = _python_preview(
        (path, symbol, opening),
        ("pkg/api.py", "pkg.api::frameparser", "def frameparser(*args):"),
    )
    result = await CodeClient(_agent(preview)).file_selection("frame parsers", namespace="code-lib")
    assert not result.shortlist


@pytest.mark.parametrize(
    ("symbol", "body"),
    [
        # The preview can omit a long decorator or end before the return.
        ("pkg.io::frameparser", "2\tdef frameparser(data):\n3\t    return parse(data)\n"),
        (
            "pkg.io::frameparser",
            '1\tdef frameparser(data):\n2\t    """Parse a frame."""\n3\t    pass\n',
        ),
        ("pkg.io::frameparser", "1\t@overload\n2\tdef frameparser(data):\n3\t    ...\n"),
        ("other.io::frameparser", "1\tdef frameparser(data):\n"),
    ],
)
async def test_a_partial_python_opening_cannot_make_a_rival_unique(symbol: str, body: str) -> None:
    preview = _python_preview(
        ("pkg/io.py", symbol, "def frameparser(data):"),
        ("pkg/api.py", "pkg.api::frameparser", "def frameparser(*args):"),
    )
    preview["results"][0]["body"] = body
    result = await CodeClient(_agent(preview)).file_selection("frame parsers", namespace="code-lib")
    assert not result.shortlist and result.preview is preview


@pytest.mark.parametrize(
    "warning", [{"degraded": {"index": "partial"}}, {"note": "Incomplete index"}]
)
async def test_file_selection_preserves_warnings_without_a_shortlist(
    warning: dict[str, Any],
) -> None:
    preview = _python_preview(("pkg/io.py", "pkg.io::read", "def read():"), **warning)
    result = await CodeClient(_agent(preview)).file_selection("read", namespace="code-lib")
    assert not result.shortlist and result.preview is preview


async def test_python_preview_distinguishes_a_named_owner_from_a_noun() -> None:
    preview = _python_preview(
        ("pkg/core.py", "pkg.core::Registry::load", "    def load(self):"),
        ("pkg/view.py", "pkg.view::View::as_view", "    def as_view(self):"),
    )
    result = await CodeClient(_agent(preview)).file_selection(
        "how does Registry create a view", namespace="code-lib"
    )
    assert result.shortlist == ("pkg/core.py",)
    other = await CodeClient(_agent(preview)).file_selection(
        "how do Registry and View interact", namespace="code-lib"
    )
    assert not other.shortlist


async def test_python_preview_requires_evidence_beyond_a_repeated_identifier() -> None:
    preview = _python_preview(
        ("pkg/io.py", "pkg.io::read_frame", "def read_frame(stream):"),
        ("pkg/core.py", "pkg.core::ReadFrame", "class ReadFrame:"),
    )
    for query in ("Where is read_frame?", "Trace read_frame to MissingClass"):
        result = await CodeClient(_agent(preview)).file_selection(query, namespace="code-lib")
        assert not result.shortlist


@pytest.mark.parametrize("via", ["lexical", "vector"])
async def test_python_module_and_method_need_both_legs(via: str) -> None:
    preview = _python_preview(
        ("pkg/cache.py", "pkg.cache::Cache::read", "    def read(self):"),
        ("pkg/io.py", "pkg.io::read", "def read(stream):"),
    )
    preview["results"][0]["via"] = via
    result = await CodeClient(_agent(preview)).file_selection("read", namespace="code-lib")
    assert not result.shortlist


async def test_python_declarations_at_module_scope_keep_each_owner() -> None:
    preview = _python_preview(
        ("pkg/one.py", "pkg.one::read", "@cached\ndef read(stream):"),
        ("pkg/two.py", "pkg.two::read", "def read(stream):"),
    )
    result = await CodeClient(_agent(preview)).file_selection("read", namespace="code-lib")
    assert result.shortlist == ("pkg/one.py", "pkg/two.py")


@pytest.mark.parametrize(
    ("path", "symbol", "opening"),
    [
        ("pkg/io.go", "pkg.stream::ReadFrame", "func ReadFrame(data []byte) error {"),
        ("io.go", "/.stream::ReadFrame", "func ReadFrame() {"),
        ("src/io.mts", "src.io::readFrame", "export function readFrame(): Promise<Frame> {"),
        ("src/io.cts", "src.io::readFrame", "function readFrame() {"),
        ("src/io.ts", "src.io::readFrame", "function readFrame(): readonlyFrame {"),
        ("src/io.ts", "src.io::readFrame", "export async function readFrame(stream: Source) {"),
        ("io.tsx", "io::readFrame", "export default function readFrame(): Frame {"),
    ],
)
async def test_topic_matches_an_indexed_top_level_function(
    path: str, symbol: str, opening: str
) -> None:
    preview = _preview(("lib/codec.ts", "lib.codec::process"), (path, symbol))
    preview["results"][0].update(kind="function", body="1\tfunction process() {\n")
    preview["results"][1].update(kind="function", start_line=3, body=f"3\t{opening}\n")
    agent = _agent(preview)
    result = await CodeClient(agent).file_selection("read frame", namespace="code-lib")
    assert result.shortlist == (path,)
    assert result.path is None and result.preview is preview
    assert result.preview["results"][0]["path"] == "lib/codec.ts"
    agent.transport.post.assert_awaited_once()


async def test_topic_can_match_two_words_in_a_longer_question() -> None:
    preview = _preview(("src/codec.ts", "src.codec::decodeHeaders"))
    preview["results"][0].update(kind="function", body="1\texport function decodeHeaders() {\n")
    result = await CodeClient(_agent(preview)).file_selection(
        "where does the client decode response headers?", namespace="code-lib"
    )
    assert result.shortlist == ("src/codec.ts",)


@pytest.mark.parametrize(
    ("opening", "closing"),
    [
        ("keyof {", '} { return "field" }'),
        ("readonly{", "}[] { return [] }"),
    ],
)
async def test_typescript_return_type_braces_do_not_open_a_function(
    opening: str, closing: str
) -> None:
    preview = _preview(("src/io.ts", "src.io::readFrame"))
    preview["results"][0].update(
        kind="function",
        end_line=3,
        body=f"1\texport function readFrame(): {opening}\n2\t  field: number\n3\t{closing}\n",
    )
    result = await CodeClient(_agent(preview)).file_selection("read frame", namespace="code-lib")
    assert not result.shortlist and result.preview is preview


@pytest.mark.parametrize(
    ("path", "symbol", "opening"),
    [
        ("pkg/io.go", "pkg.stream::ReadFrame", "func ReadFrame(data []byte) error"),
        ("pkg/io.go", "pkg.stream::ReadFrame", "func ReadFrame() interface {"),
        ("pkg/io.go", "pkg.stream::ReadFrame", "func ReadFrame() []struct {"),
        ("pkg/io.go", "pkg.stream::ReadFrame", "func (s *Stream) ReadFrame() {"),
        ("pkg/io.go", "pkg.stream::Reader::ReadFrame", "func ReadFrame() {"),
        ("pkg/io.go", "other.stream::ReadFrame", "func ReadFrame() {"),
        ("pkg/io_test.go", "pkg.stream::ReadFrame", "func ReadFrame() {"),
        ("src/io.ts", "src.io::readFrame", "export function readFrame(): void;"),
        ("src/io.ts", "src.io::readFrame", "export function readFrame(): Promise<{"),
        ("src/io.ts", "src.io::readFrame", "export const readFrame = () => {"),
        ("src/io.ts", "src.io::readFrame", "export function readFrameExtra() {"),
        ("src/io.ts", "src.io::readFrame", "export function ReadFrame() {"),
        ("src/io.ts", "src.io::readFrame", "// function readFrame() {"),
        ("src/io.ts", "src.io::readFrame", "  function readFrame() {"),
        ("src/io.ts", "src.other::readFrame", "function readFrame() {"),
        ("src/io.d.ts", "src.io.d::readFrame", "function readFrame() {"),
        ("src/io.js", "src.io::readFrame", "function readFrame() {"),
    ],
)
async def test_topic_needs_the_function_body_and_matching_scope(
    path: str, symbol: str, opening: str
) -> None:
    preview = _preview((path, symbol))
    preview["results"][0].update(kind="function", body=f"1\t{opening}\n")
    result = await CodeClient(_agent(preview)).file_selection("read frame", namespace="code-lib")
    assert not result.shortlist


@pytest.mark.parametrize(
    "change",
    [
        {"via": "lexical"},
        {"via": "vector"},
        {"kind": "other"},
        {"body": "2\tfunc ReadFrame() {\n"},
        {"next": "code.read expected_commit=" + "b" * 40},
    ],
)
async def test_topic_requires_a_verified_opening_on_the_indexed_line(
    change: dict[str, Any],
) -> None:
    preview = _preview(("io.go", "/.stream::ReadFrame"))
    preview["results"][0].update(kind="function", body="1\tfunc ReadFrame() {\n")
    preview["results"][0].update(change)
    result = await CodeClient(_agent(preview)).file_selection("read frame", namespace="code-lib")
    assert not result.shortlist


async def test_two_function_implementations_leave_the_topic_open() -> None:
    preview = _preview(("io.go", "/.stream::ReadFrame"), ("io.ts", "io::readFrame"))
    preview["results"][0].update(kind="function", body="1\tfunc ReadFrame() {\n")
    preview["results"][1].update(kind="function", body="1\texport function readFrame() {\n")
    result = await CodeClient(_agent(preview)).file_selection("read frame", namespace="code-lib")
    assert not result.shortlist


async def test_topic_needs_two_distinct_words_in_the_function_name() -> None:
    preview = _preview(
        ("pkg/api.go", "pkg.stream::Connect"), ("pkg/frames.go", "pkg.stream::ReadFrame")
    )
    preview["results"][0].update(kind="function", body="1\tfunc Connect() {\n")
    preview["results"][1].update(kind="function", body="1\tfunc ReadFrame() {\n")
    for query in ("discard frames", "frame failures", "frame frame"):
        result = await CodeClient(_agent(preview)).file_selection(query, namespace="code-lib")
        assert not result.shortlist


def _preview_with_tests(path: str = "pkg/io.go") -> dict[str, Any]:
    if path.endswith(".py"):
        return _python_preview(
            (
                "tests/test_io.py",
                "tests.test_io::test_partial_record",
                "def test_partial_record():",
            ),
            (path, "pkg.io::read_record", "def read_record(stream):"),
            ("tests/test_service.py", "tests.test_service::test_stream", "def test_stream():"),
        )
    if path.endswith(".ts"):
        preview = _preview(
            ("__tests__/records.js", "tests.records::runTests"),
            (path, "pkg.io::record"),
            ("__tests__/queue.js", "tests.queue::runTests"),
        )
        for row in preview["results"]:
            row.update(kind="function", body="1\tfunction runTests() {\n")
        return preview
    preview = _preview(
        ("pkg/io_test.go", "pkg.codec::TestPartialRecord"),
        ("pkg/io.go", "pkg.codec::RecordEncoder::Encode"),
        ("pkg/service_test.go", "pkg.codec::TestStream"),
    )
    check, source, other = preview["results"]
    check.update(kind="function", body="1\tfunc TestPartialRecord(t *testing.T) {\n")
    source.update(kind="function", body="1\tfunc (e *RecordEncoder) Encode(data []byte) error {\n")
    other.update(kind="function", body="1\tfunc TestStream(t *testing.T) {\n")
    return preview


@pytest.mark.parametrize(
    "query", ["Where are partial records skipped?", "Where can I skip partial records?"]
)
async def test_a_function_and_a_test_support_the_same_topic(query: str) -> None:
    preview = _preview_with_tests()
    agent = _agent(preview)
    result = await CodeClient(agent).file_selection(query, namespace="code-lib")
    assert result.shortlist == ("pkg/io.go",)
    assert result.path is None and result.preview is preview
    agent.transport.post.assert_awaited_once()


@pytest.mark.parametrize(
    "query",
    [
        "Where are partial records skipped?",
        "When are partial records skipped?",
        "Which rows contain partial records?",
        "What skips partial records?",
    ],
)
async def test_a_question_word_cannot_identify_the_implementation(query: str) -> None:
    name = query.split()[0].lower()
    preview = _python_preview(
        ("lib/tasks.py", f"lib.tasks::{name}", f"def {name}(field):\n    return Filter(field)"),
        (f"tests/test_{name}.py", f"tests.test_{name}::test_{name}", f"def test_{name}():"),
        (
            "tests/test_skipping.py",
            "tests.test_skipping::test_skipping_records",
            "def test_skipping_records():",
        ),
    )
    result = await CodeClient(_agent(preview)).file_selection(query, namespace="code-lib")
    assert not result.shortlist and result.preview is preview


async def test_a_test_filename_can_back_a_typescript_function() -> None:
    preview = _preview(
        ("src/buffer.ts", "src.buffer::maybeFlushPacket"),
        ("__tests__/packets.js", "tests.packets::runTests"),
        ("__tests__/queue.js", "tests.queue::runTests"),
    )
    for row in preview["results"]:
        row.update(kind="function", body="1\tfunction runTests() {\n")
    preview["results"][0]["body"] = "1\texport function maybeFlushPacket(size: number) {\n"
    result = await CodeClient(_agent(preview)).file_selection(
        "Which function drops incomplete packets?", namespace="code-lib"
    )
    assert result.shortlist == ("src/buffer.ts",)
    assert result.path is None and result.preview is preview


@pytest.mark.parametrize(
    "query",
    [
        "Which tests cover partial records?",
        "Where does Decode() skip partial records?",
        "Where does `Decoder` skip partial records?",
        "Where does Decoder skip partial records?",
        "Where are records tested?",
        "Where is the testcase for dropped records?",
        "Where to document records?",
        "Where are records described in docstrings?",
        "Find the guide on partial records",
        "Trace a partial record through the caller",
        "Where does a partial record go from encoder to writer?",
        "Which function skips records? Which function retries them?",
        "Where are partial records skipped and where is the count logged?",
        "Where does Parser.process skip partial records?",
        "Where are partial records passed to parse_line?",
        "Where are partial streams skipped?",
    ],
)
async def test_test_hits_do_not_settle_other_questions(query: str) -> None:
    preview = _preview_with_tests()
    result = await CodeClient(_agent(preview)).file_selection(query, namespace="code-lib")
    assert not result.shortlist and result.preview is preview


@pytest.mark.parametrize(
    "noun", ["guides", "tutorials", "manuals", "pytests", "suites", "harnesses"]
)
async def test_requests_for_docs_or_tests_do_not_suggest_an_implementation(noun: str) -> None:
    preview = _preview_with_tests("pkg/io.py")
    result = await CodeClient(_agent(preview)).file_selection(
        f"Find the {noun} on partial records", namespace="code-lib"
    )
    assert not result.shortlist and result.preview is preview


@pytest.mark.parametrize(
    ("index", "change"),
    [
        (2, {"path": "pkg/codec.go", "symbol": "pkg.codec::Read", "body": "1\tfunc Read() {\n"}),
        (0, {"path": "docs/codec.md"}),
        (0, {"path": "tests/records.md"}),
        (0, {"path": "tests/records.ts"}),
        (0, {"via": "lexical"}),
        (0, {"symbol": "pkg.codec::TestStream"}),
        (0, {"body": "1\tfunc TestQueue(t *testing.T) {\n"}),
        (1, {"via": "vector"}),
        (1, {"kind": "other"}),
        (1, {"symbol": "pkg.codec::Encode"}),
        (1, {"body": "1\tfunc Encode(data []byte) error {\n"}),
        (2, {"next": "code.read expected_commit=" + "b" * 40}),
    ],
)
async def test_an_isolated_hit_needs_corroborating_test_evidence(
    index: int, change: dict[str, Any]
) -> None:
    preview = _preview_with_tests()
    preview["results"][index].update(change)
    result = await CodeClient(_agent(preview)).file_selection(
        "Where are partial records skipped?", namespace="code-lib"
    )
    assert not result.shortlist and result.preview is preview


@pytest.mark.parametrize(
    ("path", "symbol", "opening"),
    [
        ("pkg/io.go", "pkg.codec::ReadRecord", "func ReadRecord(stream *Reader) error"),
        ("pkg/io.go", "pkg.codec::Reader::ReadRecord", "func (r *Reader) ReadRecord() error"),
        ("pkg/io.go", "pkg.codec::Reader::ReadRecord", "func (r *Writer) ReadRecord() {"),
        ("pkg/io.go", "other.codec::Reader::ReadRecord", "func (r *Reader) ReadRecord() {"),
        ("pkg/io.go", "pkg.codec::Reader::ReadRecord", "func (r *Reader) ReadRecord() struct {"),
        ("pkg/io.py", "pkg.io::record", "def send(record):"),
        ("pkg/io.py", "pkg.io::record", "# def record():"),
        ("pkg/io.ts", "pkg.io::record", "export function record(): string;"),
        ("pkg/io.ts", "other.io::record", "export function record() {"),
    ],
)
async def test_a_test_name_cannot_replace_a_function_opening(
    path: str, symbol: str, opening: str
) -> None:
    preview = _preview_with_tests(path)
    preview["results"][1].update(path=path, symbol=symbol, body=f"1\t{opening}\n", end_line=1)
    result = await CodeClient(_agent(preview)).file_selection("read record", namespace="code-lib")
    assert not result.shortlist and result.preview is preview


@pytest.mark.parametrize(
    ("path", "symbol", "opening"),
    [
        ("pkg/io.py", "pkg.io::read_record", "def read_record(stream):"),
        ("pkg/io.py", "pkg.io::read_record", "def read_record(items: tuple[int, ...]):"),
        (
            "pkg/io.py",
            "pkg.io::read_record",
            "def read_record(stream):\n    if not stream: raise NotImplementedError()\n    return stream.read()",
        ),
        ("pkg/io.py", "pkg.io::Reader::record", "    def record(self):"),
        ("pkg/io.py", "pkg.io::Reader::record", "    @property\n    def record(self):"),
        (
            "pkg/io.py",
            "pkg.io::Reader::record",
            "    @classmethod\n    @override\n    def record(cls):",
        ),
        ("pkg/io.go", "pkg.codec::Reader::Record", "func (r *Reader) Record() ([]byte, error) {"),
    ],
)
async def test_a_test_name_can_back_a_function_or_method(
    path: str, symbol: str, opening: str
) -> None:
    preview = _preview_with_tests(path)
    body = "".join(f"{i}\t{line}\n" for i, line in enumerate(opening.splitlines(), 1))
    preview["results"][1].update(path=path, symbol=symbol, body=body)
    result = await CodeClient(_agent(preview)).file_selection(
        "Where are partial records skipped?", namespace="code-lib"
    )
    assert result.shortlist == (path,)
    assert result.path is None and result.preview is preview


@pytest.mark.parametrize(
    ("symbol", "opening"),
    [
        ("other.mod::read_record", "1\tdef read_record(self):"),
        ("read_record", "1\tdef read_record(self):"),
        ("pkg.io::bad owner::read_record", "1\t    def read_record(self):"),
        ("pkg.io::class::read_record", "1\t    def read_record(self):"),
        ("pkg.io::read_record", "2\tdef read_record(self):"),
        ("pkg.io::read_record", "1\tdef read_record(self): ..."),
        ("pkg.io::read_record", "1\tdef read_record(self):\n2\t    ..."),
        ("pkg.io::read_record", "1\tdef read_record(self):\n2\t    pass"),
        ("pkg.io::read_record", '1\tdef read_record(self):\n2\t    """Read it."""\n3\t    ...'),
        ("pkg.io::read_record", "1\t@overload\n2\tdef read_record(self):"),
        ("pkg.io::read_record", "1\t@typing.overload\n2\tdef read_record(self):"),
        ("pkg.io::Reader::read_record", "1\t    @abstractmethod\n2\t    def read_record(self):"),
        (
            "pkg.io::Reader::read_record",
            "1\t    @abc.abstractproperty\n2\t    def read_record(self):",
        ),
        (
            "pkg.io::Reader::read_record",
            "1\t    @abc.abstractmethod\n2\t    def read_record(self):\n3\t        raise NotImplementedError()",
        ),
        ("pkg.io::read_record", "1\tdef read_record(stream):\n2\t    raise NotImplementedError"),
        (
            "pkg.io::read_record",
            '1\tdef read_record(stream):\n2\t    raise NotImplementedError("read")',
        ),
        (
            "pkg.io::read_record",
            "1\tdef read_record(stream):\n2\t    raise builtins.NotImplementedError",
        ),
        (
            "pkg.io::read_record",
            '1\tdef read_record(stream):\n2\t    """Read it."""\n3\t    raise builtins.NotImplementedError()',
        ),
        ("pkg.io::read_record", "1\t@cached\n2\tdef read_record(self) {"),
        ("pkg.io::read_record", "1\tfunction read_record(self) {"),
        ("pkg.io::read_record", "1\tdef read_record(self) {"),
    ],
)
async def test_a_test_cannot_back_an_unverified_python_opening(symbol: str, opening: str) -> None:
    preview = _preview_with_tests("pkg/io.py")
    preview["results"][1].update(symbol=symbol, body=opening + "\n")
    result = await CodeClient(_agent(preview)).file_selection(
        "Where are partial records skipped?", namespace="code-lib"
    )
    assert not result.shortlist and result.preview is preview


@pytest.mark.parametrize(("end", "expected"), [(2, ()), (4, ("pkg/io.py",))])
async def test_a_docstring_alone_rules_out_only_a_complete_body(
    end: int, expected: tuple[str, ...]
) -> None:
    preview = _preview_with_tests("pkg/io.py")
    preview["results"][1].update(
        end_line=end, body='1\tdef read_record(stream):\n2\t    """Read it."""\n'
    )
    result = await CodeClient(_agent(preview)).file_selection(
        "Where are partial records skipped?", namespace="code-lib"
    )
    assert result.shortlist == expected


async def test_a_mixed_preview_keeps_the_python_suggestion() -> None:
    preview = _preview(("io.py", "io::readFrame"), ("io.ts", "io::readFrame"))
    preview["results"][0].update(kind="function", body="1\tdef readFrame():\n")
    preview["results"][1].update(kind="function", body="1\texport function readFrame() {\n")
    result = await CodeClient(_agent(preview)).file_selection("read frame", namespace="code-lib")
    assert result.shortlist == ("io.py",)


@pytest.mark.parametrize(
    "query",
    [
        "Where are frames parsed and where does the decoder handle errors?",
        "Where is read_frame called?\nWhere is the buffer released?",
    ],
)
async def test_one_owner_does_not_settle_two_location_questions(query: str) -> None:
    from loom.file_selection import tool_files

    preview = _python_preview(
        ("pkg/frames.py", "pkg.frames::read_frame", "def read_frame(stream):"),
        ("pkg/utils.py", "pkg.utils::compress", "def compress(data):"),
    )
    result = await CodeClient(_agent(preview)).file_selection(query, namespace="code-lib")
    assert result.preview is preview
    assert not result.shortlist
    assert tool_files(query, "code-lib", preview) == (None, ())


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("What normalizes a record and stores it in the current ledger?", ()),
        ("Find the reconciliation process that checks each ledger for duplicates.", ()),
        ("Locate the high-priority dispatch which sends records to a ledger.", ()),
        ("Find the ledger formatter that accepts a payment.", ("pkg/ledger.py",)),
        ("What normalizes a record and updates the ledger?", ("pkg/ledger.py",)),
        ("How does a ledger record values and link them to the ledger?", ("pkg/ledger.py",)),
    ],
)
async def test_only_the_destination_matches_a_filename(
    query: str, expected: tuple[str, ...]
) -> None:
    from loom.file_selection import tool_files

    preview = _python_preview(
        ("pkg/ledger.py", "pkg.ledger::apply", "def apply(entry):"),
        ("pkg/storage.py", "pkg.storage::flush", "def flush(stream):"),
    )
    result = await CodeClient(_agent(preview)).file_selection(query, namespace="code-lib")
    assert result.preview is preview
    assert result.shortlist == expected
    assert tool_files(query, "code-lib", preview) == (None, expected)


@pytest.mark.parametrize(
    "query",
    [
        "Decode a frame and save it in the ledger",
        "Find the frame decoder that saves its output in the ledger.",
    ],
)
@pytest.mark.parametrize(
    ("name", "opening", "expected"),
    [
        ("Ledger", "class Ledger:", ()),
        ("get_ledger", "def get_ledger():", ()),
        ("decode_frame", "def decode_frame(data):", ("pkg/ledger.py",)),
    ],
)
async def test_a_declaration_must_add_evidence_to_an_incidental_module(
    query: str, name: str, opening: str, expected: tuple[str, ...]
) -> None:
    preview = _python_preview(
        ("pkg/ledger.py", f"pkg.ledger::{name}", opening),
        ("pkg/storage.py", "pkg.storage::flush", "def flush(stream):"),
    )
    result = await CodeClient(_agent(preview)).file_selection(query, namespace="code-lib")
    assert result.shortlist == expected
    assert result.preview is preview


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("Which two files implement read_frame and send_frame?", ("pkg/frames.py", "pkg/utils.py")),
        ("Find the 3 files behind read_frame and send_frame", ()),
        ("List both files for frames", ()),
        ("Where does frames list both files in the output?", ("pkg/frames.py",)),
        ("Which frames helper can find two files to merge?", ("pkg/frames.py",)),
        ("What are the two files behind frames?", ()),
        ("Please list the two files behind frames", ()),
        ("Consider frames. Find both files for that feature", ()),
        ("Which single file defines read_frame and send_frame?", ()),
        (
            "Which one file defines read_frame and which one file defines send_frame?",
            ("pkg/frames.py", "pkg/utils.py"),
        ),
        ("Show me one path for read_frame and send_frame", ()),
        ("Which two files handle frames?", ()),
        ("Where are two files compared in frames?", ("pkg/frames.py",)),
        ("Where are both paths normalized in frames?", ("pkg/frames.py",)),
        ("Where are both files for frames?", ()),
        ("Show me exactly 2 source files that handle frames", ()),
        ("Name 12 files that handle frames", ()),
        ("Follow frames to the writer. Where are those two methods defined?", ()),
        ("Where are frames read from two files?", ("pkg/frames.py",)),
        ("Which frames reader merges three files?", ("pkg/frames.py",)),
    ],
)
async def test_an_explicit_file_count_applies_to_the_answer_only(
    query: str, expected: tuple[str, ...]
) -> None:
    from loom.file_selection import tool_files

    preview = _python_preview(
        ("pkg/frames.py", "pkg.frames::read_frame", "def read_frame(stream):"),
        ("pkg/utils.py", "pkg.utils::send_frame", "def send_frame(data):"),
    )
    result = await CodeClient(_agent(preview)).file_selection(query, namespace="code-lib")
    assert result.preview is preview
    assert result.shortlist == expected
    assert tool_files(query, "code-lib", preview) == (None, expected)


async def test_distinct_named_owners_can_settle_two_location_questions() -> None:
    from loom.file_selection import tool_files

    preview = _python_preview(
        ("pkg/frames.py", "pkg.frames::read_frame", "def read_frame(stream):"),
        ("pkg/utils.py", "pkg.utils::send_frame", "def send_frame(data):"),
    )
    query = "Where is read_frame defined and where is send_frame defined?"
    result = await CodeClient(_agent(preview)).file_selection(query, namespace="code-lib")
    assert result.shortlist == ("pkg/frames.py", "pkg/utils.py")
    assert tool_files(query, "code-lib", preview) == (None, result.shortlist)


@pytest.mark.parametrize("name", ["Query.where", "Query::where"])
async def test_a_member_named_where_is_not_a_second_request(name: str) -> None:
    match = ("pkg/filters.py", "pkg.filters::Query::where", "    def where(self, condition):")
    other = ("pkg/formatting.py", "pkg.formatting::display", "def display(data):")
    for preview, expected in (
        (_python_preview(match), ("pkg/filters.py",)),
        (_python_preview(match, other), ()),
    ):
        result = await CodeClient(_agent(preview)).file_selection(
            f"Where is {name} defined?", namespace="code-lib"
        )
        assert result.shortlist == expected


async def test_a_sql_keyword_does_not_request_a_second_file() -> None:
    preview = _python_preview(
        ("pkg/filters.py", "pkg.filters::compile_filter", "def compile_filter(sequence):"),
    )
    result = await CodeClient(_agent(preview)).file_selection(
        "Where is the `WHERE` clause assembled in compile_filter?", namespace="code-lib"
    )
    assert result.shortlist == ("pkg/filters.py",)


@pytest.mark.parametrize(
    "question",
    [
        "Which module preserves pending updates instead of the writer?",
        "Which module preserves pending updates rather  than the writer?",
        "How does the writer work when the queue is blocked?",
        "How does the writer work if the queue is blocked?",
        "Which writer submits an update while the queue is blocked?",
        "Where is a writer invoked and how do pending updates stay ordered?",
        "Where is the writer documented?",
        "Where are the tests for the writer?",
    ],
)
async def test_a_preview_cannot_settle_a_condition_from_the_file_name(question: str) -> None:
    from loom.file_selection import tool_files

    page = _python_preview(
        ("lib/writer.py", "lib.writer::submit", "def submit(update):"),
        ("lib/schedule.py", "lib.schedule::enqueue", "def enqueue(update):"),
    )
    result = await CodeClient(_agent(page)).file_selection(question, namespace="code-lib")
    assert result.shortlist == ()
    assert result.preview is page
    assert tool_files(question, "code-lib", page) == (None, ())
    assert tool_files("How does the writer work?", "code-lib", page)[1] == ("lib/writer.py",)


async def test_a_matching_function_cannot_backfill_the_excluded_file() -> None:
    page = _python_preview(
        ("pkg/jobs.py", "pkg.jobs::preserve_updates", "def preserve_updates():"),
        ("pkg/queue.py", "pkg.queue::schedule", "def schedule():"),
    )
    question = "Which module can schedule a job instead of using preserve updates?"
    result = await CodeClient(_agent(page)).file_selection(question, namespace="code-lib")
    assert result.shortlist == ()
    assert result.preview is page


@pytest.mark.parametrize(
    "text, allowed",
    [
        ("def submit(item):\n    if queue.blocked: return", True),
        ("def submit(item):\n    dispatch(item)", False),
        ("def update(item):\n    if queue.blocked: return", False),
    ],
)
async def test_a_conditional_topic_needs_support_on_both_sides(text, allowed):
    path = "lib/writer.py"
    query = "Where does the writer submit requests when the queue is blocked?"
    page = _python_preview(
        (path, "lib.writer::" + text.split("(")[0][4:], text),
        ("lib/schedule.py", "lib.schedule::enqueue", "def enqueue(update):"),
    )
    result = await CodeClient(_agent(page)).file_selection(query, namespace="code-lib")
    assert result.shortlist == ((path,) if allowed else ())


async def test_testing_can_name_the_component_itself():
    page = _preview(("pkg/testing.py", ""), ("pkg/app.py", "pkg.app::make"))
    result = await CodeClient(_agent(page)).file_selection("testing client", namespace="code-lib")
    assert result.shortlist == ("pkg/testing.py",)


@pytest.mark.parametrize(
    "query",
    [
        "Where does the writer run when the writer is busy?",
        "Where does the writer submit requests when it should wait?",
        "Where does the writer submit when the queue is blocked but another job is running?",
        "Where are tests for the writer when the queue is blocked?",
        "Which code handles a blocked queue instead of the writer?",
    ],
)
async def test_shared_or_unrelated_words_cannot_corroborate_the_condition(query: str) -> None:
    page = _python_preview(
        (
            "lib/writer.py",
            "lib.writer::submit",
            "def submit(writer, queue):\n    # This should stop",
        ),
        ("lib/schedule.py", "lib.schedule::enqueue", "def enqueue(update):"),
    )
    result = await CodeClient(_agent(page)).file_selection(query, namespace="code-lib")
    assert result.shortlist == ()


async def test_a_qualifier_does_not_hide_two_requested_owners() -> None:
    page = _preview(("lib/a.py", "lib.a::write_now"), ("lib/b.py", "lib.b::drain_queue"))
    query = "Where is write_now and where is drain_queue?"
    result = await CodeClient(_agent(page)).file_selection(query, namespace="code-lib")
    assert result.shortlist == ("lib/a.py", "lib/b.py")


@pytest.mark.parametrize(
    "query",
    [
        "Where is read_frame defined? How are errors handled?",
        "Where is read_frame defined. Which module releases buffers?",
        "Where is read_frame defined for retries?",
        "Which file defines read_frame for client requests?",
        "Which file declares read_frame in the worker?",
        "Where is read_frame defined with retries?",
    ],
)
async def test_a_declaration_cannot_settle_a_followup_or_constraint(query: str) -> None:
    from loom.file_selection import tool_files

    page = _python_preview(("pkg/reader.py", "pkg.reader::read_frame", "def read_frame(stream):"))
    result = await CodeClient(_agent(page)).file_selection(query, namespace="code-lib")
    assert not result.shortlist
    assert tool_files(query, "code-lib", page) == (None, ())


@pytest.mark.parametrize("member", ["when", "docs", "tests", "without"])
@pytest.mark.parametrize("query", ["Where is Query.{} defined?", "Which file defines Query::{}?"])
async def test_member_spelling_is_not_a_separate_request(member: str, query: str) -> None:
    page = _python_preview(
        ("pkg/filters.py", f"pkg.filters::Query::{member}", f"    def {member}(self, value):")
    )
    result = await CodeClient(_agent(page)).file_selection(
        query.format(member), namespace="code-lib"
    )
    assert result.shortlist == ("pkg/filters.py",)


async def test_a_repeated_subject_does_not_establish_its_state() -> None:
    page = _python_preview(("lib/writer.py", "lib.writer::submit", "def submit(writer):"))
    result = await CodeClient(_agent(page)).file_selection(
        "Where does the writer submit when the writer is busy?", namespace="code-lib"
    )
    assert not result.shortlist


@pytest.mark.parametrize("clause", ["instead of", "rather than", "without", "but not", ", not"])
async def test_an_excluded_owner_is_not_a_second_target(clause: str) -> None:
    from loom.file_selection import tool_files

    page = _preview(("lib/a.py", "lib.a::write_now"), ("lib/b.py", "lib.b::drain_queue"))
    query = f"Where is write_now used {clause} drain_queue?"
    result = await CodeClient(_agent(page)).file_selection(query, namespace="code-lib")
    assert not result.shortlist
    assert tool_files(query, "code-lib", page) == (None, ())


@pytest.mark.parametrize(
    "query",
    [
        "Locate the writer method that submits jobs and the helper that releases the buffer.",
        "After a timeout, find the writer code scheduling work and the loop draining the queue.",
        "Show me the writer and its retry logic which reopens the stream.",
        "Find the writer and the helper that closes it. This happens after a timeout.",
        "Find the writer and the helper that closes it.\nThis happens after a timeout.",
        "Point me to the writer and the helper that closes it.",
        "Find the writer method that sends both headers and frames and the helper that releases the buffer.",
        "Find the writer method that takes both data and a callback that checks it and the code that closes it.",
    ],
)
async def test_one_filename_cannot_locate_a_second_requested_operation(query: str) -> None:
    from loom.file_selection import tool_files

    page = _python_preview(
        ("lib/writer.py", "lib.writer::submit", "def submit(job):"),
        ("lib/jobs.py", "lib.jobs::run", "def run(job):"),
    )
    result = await CodeClient(_agent(page)).file_selection(query, namespace="code-lib")
    assert result.preview is page
    assert not result.shortlist
    assert tool_files(query, "code-lib", page) == (None, ())


@pytest.mark.parametrize(
    "query",
    [
        "Where does the writer find the job and the callback that processes it?",
        "Find the writer function that takes both a job and a callback that handles completion.",
        "Find the writer code that can submit work when both the queue and the callback that drains it are ready.",
    ],
)
async def test_finding_two_inputs_can_be_the_action_of_one_method(query: str) -> None:
    from loom.file_selection import tool_files

    page = _python_preview(
        (
            "lib/writer.py",
            "lib.writer::submit",
            "def submit(job, callback):\n    if queue.ready and callback.registered: dispatch(job)",
        ),
        ("lib/other.py", "lib.other::submit", "def submit(job):"),
    )
    result = await CodeClient(_agent(page)).file_selection(query, namespace="code-lib")
    assert result.shortlist == ("lib/writer.py",)
    assert tool_files(query, "code-lib", page) == (None, result.shortlist)


@pytest.mark.parametrize(
    ("query", "chosen"),
    [
        ("Two messages share a field. Where are duplicate keys detected?", ()),
        (
            "Several messages arrived. Show me the code that determines their order.",
            ("lib/messages.py",),
        ),
        ("Two messages share a field. Find the helper that detects duplicate keys.", ()),
        ("Two messages share a field. Which module checks for duplicate keys?", ()),
        ("Given two messages, where are duplicate keys detected?", ()),
        ("Given two messages, which module checks for duplicate keys?", ()),
        ("Given two messages, which helper detects duplicate keys?", ()),
        ("Given two messages, find the helper that detects duplicate keys.", ()),
        (
            "Two messages share a field. Find the helper that detects duplicate keys. This happens during import.",
            (),
        ),
        (
            "Two messages share a field. Where does the messages module check keys?",
            ("lib/messages.py",),
        ),
        (
            "Find the messages handler that validates keys and the data that arrives.",
            ("lib/messages.py",),
        ),
        (
            "I cannot find the sender and the helper that checks keys. Find the messages handler.",
            ("lib/messages.py",),
        ),
    ],
)
async def test_a_filename_can_name_the_reported_input_without_naming_the_owner(
    query: str, chosen: tuple[str, ...]
) -> None:
    page = _preview(("lib/messages.py", ""), ("lib/schema.py", "lib.schema::build"))
    result = await CodeClient(_agent(page)).file_selection(query, namespace="code-lib")
    assert result.preview is page
    assert result.shortlist == chosen


async def test_rejecting_a_context_match_does_not_promote_a_different_operation() -> None:
    from loom.file_selection import tool_files

    page = _python_preview(
        ("lib/messages.py", "", "class Service:"),
        (
            "lib/schema.py",
            "lib.schema::format_duplicate_headers",
            "def format_duplicate_headers(headers):\n    return str(headers)",
        ),
    )
    query = "Two messages share a field. Where are duplicate headers detected?"
    result = await CodeClient(_agent(page)).file_selection(query, namespace="code-lib")
    assert result.preview is page
    assert not result.shortlist
    assert tool_files(query, "code-lib", page) == (None, ())


async def test_a_context_sentence_can_precede_a_single_request() -> None:
    page = _python_preview(("lib/writer.py", "lib.writer::submit", "def submit(writer):"))
    result = await CodeClient(_agent(page)).file_selection(
        "The queue has a size limit. Where does the writer handle backpressure?",
        namespace="code-lib",
    )
    assert result.shortlist == ("lib/writer.py",)


@pytest.mark.parametrize(
    "query",
    [
        "Which file implements message dispatch?",
        "Which files implement message dispatch?",
        "Show the implementation of message dispatch.",
        "Which file implements the message dispatch?",
    ],
)
async def test_multiple_topic_words_are_not_a_definition_with_a_condition(query: str) -> None:
    page = _python_preview(
        ("pkg/jobs.py", "pkg.jobs::dispatch_message", "def dispatch_message(item):"),
        ("pkg/utility.py", "pkg.utility::submit", "def submit(item):"),
    )
    result = await CodeClient(_agent(page)).file_selection(query, namespace="code-lib")
    assert result.shortlist == ("pkg/jobs.py",)


def _member():
    answer = _package("src.reader::factory::readFrame")
    answer["results"][0].update(
        tier="treesitter",
        path="src/reader.ts",
        body="1\t  function readFrame() {\n",
    )
    return answer


@pytest.mark.parametrize(
    "question",
    [
        "Where is factory.readFrame implemented?",
        "Which file implements `factory::readFrame()`?",
        "Find the definition of factory.readFrame.",
        "What file declares src.reader::factory::readFrame?",
        "Where is the declaration of factory.readFrame?",
    ],
)
async def test_qualified_question_can_use_one_complete_symbol_preview(question):
    answer = _member()
    agent = _agent(answer)
    result = await CodeClient(agent).file_selection(question, namespace="code-lib")
    assert result.shortlist == ("src/reader.ts",)
    assert result.preview is answer and result.path is None and result.definition is None
    agent.transport.post.assert_awaited_once()
    assert agent.transport.post.await_args.args[0] == "/v1/code.search"
    assert agent.transport.post.await_args.args[1]["query"] == question


@pytest.mark.parametrize(
    "question",
    [
        "Where is readFrame implemented?",
        "Where is Factory.readFrame defined?",
        "Which file declares other.readFrame?",
        "What file implements readFrame?",
        "Where is factory.readFrame implemented for queued jobs?",
        "Where is factory.readFrame defined and who calls it?",
        "Which file declares factory.readFrame or factory.writeFrame?",
        "Where is factory.readFrame implemented? Which tests cover it?",
        "Why does factory.readFrame drop frames?",
    ],
)
async def test_exact_preview_cannot_answer_a_different_question(question):
    result = await CodeClient(_agent(_member())).file_selection(question, namespace="code-lib")
    assert not result.shortlist


@pytest.mark.parametrize(
    "updates",
    [
        {"note": "cut"},
        {"coverage": {"complete": True}},
        {"retrieval_work": {"preview_omitted": 1}},
        {"next_cursor": "more"},
        {"has_more": True},
        {"route": "hybrid"},
        {"retrieval_risk": "high"},
        {"namespace": "elsewhere"},
        {"partial": True},
        {"not_covered": True},
        {"set_changed": True},
        {"ignored_args": ["path_prefix"]},
        {"degraded": True},
    ],
)
async def test_qualified_question_needs_a_complete_exact_response(updates):
    answer = _member()
    answer.update(updates)
    result = await CodeClient(_agent(answer)).file_selection(
        "Which file defines factory.readFrame?", namespace="code-lib"
    )
    assert not result.shortlist


@pytest.mark.parametrize(
    "updates",
    [
        {"via": "vector"},
        {"kind": "function"},
        {"symbol": "factory::readFrames"},
        {"symbol": "notfactory::readFrame"},
        {"symbol": "src::factory.readFrame"},
        {"path": "src/reader.test.ts"},
        {"path": "src/reader.d.ts"},
        {"path": "src/other.ts"},
        {"body": "1\t  function readFrame = fallback\n"},
        {"body": "1\t  function readFrame(): number;\n", "end_line": 1},
        {"body": "1\t  function readFrame(): number\n", "end_line": 1},
        {"next": "code.read expected_commit=" + "b" * 40},
        {"elided": True},
        {"body": "1\t  readFrame(): number\n"},
        {"body": "1\t  function readFrames() {}\n"},
        {"body": "1\t// function readFrame() {}\n"},
        {"body": "2\t  function readFrame() {\n"},
        {"path": "src/reader.py"},
        {"tier": "scip"},
    ],
)
async def test_implementation_preview_must_identify_the_scoped_script_function(updates):
    answer = _member()
    answer["results"][0].update(updates)
    result = await CodeClient(_agent(answer)).file_selection(
        "Where is factory.readFrame implemented?", namespace="code-lib"
    )
    assert not result.shortlist


async def test_competing_qualified_implementations_keep_the_preview_open():
    answer = _member()
    answer["results"].append({**answer["results"][0], "path": "other.ts"})
    result = await CodeClient(_agent(answer)).file_selection(
        "Where is factory.readFrame implemented?", namespace="code-lib"
    )
    assert not result.shortlist


@pytest.mark.parametrize(
    "opening",
    [
        "function* readFrame() {",
        "async function readFrame<T>() {",
        "async function *readFrame() {",
    ],
)
async def test_generator_and_async_openings_keep_the_same_member(opening: str):
    answer = _member()
    answer["results"][0].update(
        path="src/Reader.vue", symbol="src.Reader::factory::readFrame", body=f"1\t{opening}\n"
    )
    result = await CodeClient(_agent(answer)).file_selection(
        "Which file implements factory.readFrame?", namespace="code-lib"
    )
    assert result.shortlist == ("src/Reader.vue",)


async def test_interface_member_answers_a_declaration_question_only():
    answer = _member()
    answer["results"][0].update(body="1\t  readFrame(): number;\n")
    agent = CodeClient(_agent(answer, answer))
    declared = await agent.file_selection(
        "Where is factory.readFrame declared?", namespace="code-lib"
    )
    implemented = await agent.file_selection(
        "Where is factory.readFrame implemented?", namespace="code-lib"
    )
    assert declared.shortlist == ("src/reader.ts",)
    assert not implemented.shortlist


@pytest.mark.parametrize(
    ("question", "expected"),
    [
        ("Which layer writes events for account updates?", False),
        ("Where is the conversion from a legacy event to an event handled?", False),
        ("Which layer writes daily events for account updates?", True),
        ("Where are daily event objects made?", True),
        ("daily events", True),
    ],
)
async def test_a_repeated_module_word_cannot_overrule_the_first_hit(question, expected):
    second = "pkg/events.py"
    preview = _python_preview(
        ("pkg/api.py", "pkg.api::send", "def send(event):"),
        (second, "pkg.events::daily_events", "def daily_events():"),
    )
    result = await CodeClient(_agent(preview)).file_selection(question, namespace="code-lib")
    assert result.preview is preview and result.path is None
    assert result.shortlist == ((second,) if expected else ())


@pytest.mark.parametrize(
    ("question", "expected"),
    [
        ("Where is the boundary between input and output records?", False),
        ("The record is short. Find the boundary in the header.", False),
        ("Which line reads the boundary of a record?", False),
        ("Which line reads the boundary? Records start at a separator.", False),
        ("Where do records cross the boundary?", False),
        ("Find the boundary record", True),
        ("How does a boundary-record work?", True),
        ("Where are boundary records read?", True),
        ("Where does the decoder handle a record?", True),
    ],
)
async def test_a_scattered_class_name_cannot_overrule_the_first_hit(question, expected):
    second = "pkg/decoder.py"
    preview = _python_preview(
        ("pkg/api.py", "pkg.api::read", "def read(data):"),
        (second, "pkg.decoder::BoundaryRecord", "class BoundaryRecord:"),
    )
    result = await CodeClient(_agent(preview)).file_selection(question, namespace="code-lib")
    assert result.preview is preview and result.path is None
    assert result.shortlist == ((second,) if expected else ())


@pytest.mark.parametrize(
    ("symbol", "query"),
    [
        ("BoundaryOfRecord", "Which line reads the boundary of a temporary record?"),
        ("TypeOfBoundaryRecord", "Which type of iterator visits a record near the boundary?"),
        ("RecordAndBoundary", "Where is the record and its upper boundary checked?"),
    ],
)
async def test_a_connective_cannot_corroborate_two_distant_words(symbol, query):
    preview = _python_preview(
        ("pkg/api.py", "pkg.api::read", "def read(data):"),
        ("pkg/table.py", "pkg.table::" + symbol, f"class {symbol}:"),
    )
    result = await CodeClient(_agent(preview)).file_selection(query, namespace="code-lib")
    assert not result.shortlist


async def test_rejecting_a_lower_class_does_not_leave_an_uncontested_function():
    preview = _python_preview(
        ("pkg/api.py", "pkg.api::read_record_boundary", "def read_record_boundary(data):"),
        ("pkg/table.py", "pkg.table::BoundaryRecord", "class BoundaryRecord:"),
    )
    result = await CodeClient(_agent(preview)).file_selection(
        "Which line will read a boundary of the record?", namespace="code-lib"
    )
    assert not result.shortlist


async def test_the_complete_name_can_include_a_connective():
    label = "BoundaryOfRecord"
    preview = _python_preview(
        ("pkg/api.py", "pkg.api::read", "def read(data):"),
        ("pkg/table.py", "pkg.table::" + label, f"class {label}:"),
    )
    result = await CodeClient(_agent(preview)).file_selection(
        "Find the boundary of record", namespace="code-lib"
    )
    assert result.shortlist == ("pkg/table.py",)


@pytest.mark.parametrize(
    ("leaf", "query", "ok"),
    [
        ("Lockfile", "lock file", True),
        ("Frameparser", "frame parsers", True),
        ("Websocket", "web sockets", True),
        ("Lockfile", "lock-file", True),
        ("Lockfile", "lock\nfile", True),
        ("BoundaryRecord", "Where are boundary\nrecords read?", True),
        ("Lockfile", "lock. File", False),
        ("Lockfile", "lock & file", False),
        ("Lockfile", "lock or file", False),
        ("Lockfile", "lock in file", False),
        ("Websocket", "web, sockets", False),
    ],
)
async def test_an_unsplit_class_name_can_match_adjacent_words(leaf, query, ok):
    second = "pkg/types.py"
    preview = _python_preview(
        ("pkg/api.py", "pkg.api::read", "def read(data):"),
        (second, "pkg.types::" + leaf, f"class {leaf}:"),
    )
    result = await CodeClient(_agent(preview)).file_selection(query, namespace="code-lib")
    assert result.shortlist == ((second,) if ok else ())


@pytest.mark.parametrize(
    "path,leaf,signature,query",
    [
        ("lock", "Lockfile", "class Lockfile:", "lock file"),
        ("frames", "frameparser", "def frameparser(data):", "frame parsers"),
        ("web", "Websocket", "class Websocket:", "web sockets"),
    ],
)
async def test_the_module_may_repeat_the_first_word_of_a_joined_name(path, leaf, signature, query):
    target = f"pkg/{path}.py"
    preview = _python_preview(
        ("pkg/api.py", "pkg.api::read", "def read(data):"),
        (target, f"pkg.{path}::{leaf}", signature),
    )
    result = await CodeClient(_agent(preview)).file_selection(query, namespace="code-lib")
    assert result.shortlist == (target,)


@pytest.mark.parametrize(
    "question",
    [
        "Find tests for read_frame and send_frame.",
        "Who calls read_frame and send_frame?",
        "Where are read_frame and send_frame used?",
        "Find callers of read_frame and send_frame.",
        "Locate the documentation for read_frame and send_frame.",
    ],
)
async def test_the_implementation_pair_is_not_the_requested_artifact(question: str) -> None:
    preview = _python_preview(
        ("pkg/frames.py", "pkg.frames::read_frame", "def read_frame(stream):"),
        ("pkg/utils.py", "pkg.utils::send_frame", "def send_frame(data):"),
    )
    result = await CodeClient(_agent(preview)).file_selection(question, namespace="code-lib")
    assert result.preview is preview
    assert not result.shortlist


@pytest.mark.parametrize(
    "question",
    [
        "The documentation is outdated. Where are read_frame and send_frame implemented?",
        "Where are read_frame and send_frame defined? I saw them used together.",
    ],
)
async def test_a_report_does_not_replace_the_two_requested_definitions(question: str) -> None:
    preview = _python_preview(
        ("pkg/frames.py", "pkg.frames::read_frame", "def read_frame(stream):"),
        ("pkg/utils.py", "pkg.utils::send_frame", "def send_frame(data):"),
    )
    result = await CodeClient(_agent(preview)).file_selection(question, namespace="code-lib")
    assert result.preview is preview
    assert result.shortlist == ("pkg/frames.py", "pkg/utils.py")


@pytest.mark.parametrize(
    "query,wants_files",
    [
        (
            "The tests call read_frame and send_frame. Where are read_frame and send_frame implemented?",
            True,
        ),
        ("I saw read_frame and send_frame. Where are their tests?", False),
    ],
)
async def test_request_roles_in_a_report_also_apply_to_the_preview(
    query: str, wants_files: bool
) -> None:
    preview = _python_preview(
        ("pkg/frames.py", "pkg.frames::read_frame", "def read_frame(stream):"),
        ("pkg/utils.py", "pkg.utils::send_frame", "def send_frame(data):"),
    )
    result = await CodeClient(_agent(preview)).file_selection(query, namespace="code-lib")
    assert result.preview is preview
    expected = ("pkg/frames.py", "pkg/utils.py") if wants_files else ()
    assert result.shortlist == expected


async def test_a_named_preview_must_support_both_reported_actions() -> None:
    query = "I submit a refund with update_balance. Who checks the signature and updates the available balance?"
    preview = _python_preview(
        ("src/payments.py", "src.payments::update_balance", "def update_balance(order, refund):")
    )
    result = await CodeClient(_agent(preview)).file_selection(query, namespace="code-lib")
    assert result.preview is preview and not result.shortlist
