"""A `code.search` reply over MCP lists places: where each result is, what it
defines, why it ranked and its matching lines. Source comes with `bodies: "auto"`."""

from __future__ import annotations

from typing import Any

import pytest

import server.transport.lean_results as lr
from server.code.api.models_search import CodeSearchInput
from server.code.app.search.shared import page_plan
from server.code.domain.extract.lang_reference import REFERENCE_HEAD_CHARS, reference_chunk
from server.code.domain.units import CodeUnit, budget_units, estimate_json_tokens
from server.core import request_work
from server.operations.registry import OPERATIONS_BY_NAME
from server.settings import settings
from server.transport import code_place_source
from server.transport.code_lean import lean_code
from server.transport.mcp_call import _validated_input
from server.transport.mcp_outcome import _answer_kept

FRESH = {
    "branch": "main",
    "commit": "c15ee82f1020ed8261a2add694a46519457e2d2a",
    "indexed_at": "2026-09-24T23:19:56",
    "lag_commits": 0,
    "stale": False,
    "status": "fresh",
}
SAVE = (
    "def save(self):\n"
    "    for field in self.fields:\n"
    "        # the relationship's key changed: clear the cached relationship\n"
    "        field.delete_cached_value(self)\n"
    "    self.save_base()\n"
)


def _unit(path: str, body: str, start: int = 10, **fields: Any) -> dict[str, Any]:
    return {
        "unit_id": f"id-{path}",
        "path": path,
        "start_line": start,
        "end_line": start + len(body.splitlines()) - 1,
        "symbol": f"pkg.{path.removesuffix('.py')}::f",
        "kind": "function",
        "body": body,
        "elided": False,
        "tier": "treesitter",
        "score": 0.03,
        **fields,
    }


def _reply(results: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "results": results,
        "route": "hybrid",
        "next_cursor": "c" * 274,
        "has_more": True,
        "abstain": False,
        "retrieval_risk": "low",
        "retrieval_confidence": 0.91,
        "matched_files": 0,
        "as_of": FRESH,
        "trace_run_id": "t",
    }


def _two() -> list[dict[str, Any]]:
    return [
        _unit(
            "base.py",
            SAVE,
            via="both",
            lexical_rank=2,
            vector_rank=62,
            amp=20,
            fan_in=15,
            callees=[{"name": "pkg.base::save_base", "path": "base.py", "line": 14}],
        ),
        _unit("state.py", "def clear(self):\n    self.cache = {}\n", via="vector", vector_rank=5),
    ]


def test_the_default_reply_is_places_without_paging_or_index_bookkeeping() -> None:
    query = {"query": "clear the cached relationship when the key changed"}
    out = lr.mcp_op_result("code.search", _reply(_two()), query, None)
    first, second = out["results"]
    assert first == {
        "path": "base.py",
        "start_line": 10,
        "end_line": 14,
        "symbol": "pkg.base::f",
        "kind": "function",
        "reason": "words #2, meaning #62",
        "lines": [
            "12: # the relationship's key changed: clear the cached relationship",
            "13: field.delete_cached_value(self)",
        ],
    }
    assert second["reason"] == "meaning #5" and second["lines"] == ["10: def clear(self):"]
    assert set(out) == {
        "results",
        "has_more",
        "retrieval_risk",
        "retrieval_confidence",
        "as_of",
        "trace_run_id",
    }
    assert out["as_of"] == {"commit": "c15ee82f1"} and out["trace_run_id"] == "t"


def test_source_comes_with_bodies_auto_and_cards_stay_places() -> None:
    query = {"query": "clear the cached relationship"}
    asked = lr.mcp_op_result("code.search", _reply(_two()), {**query, "bodies": "auto"}, None)
    assert [row["body"] for row in asked["results"]] == [row["body"] for row in _two()]
    assert asked["results"][0]["callees"] == ["pkg.base::save_base"]
    assert asked["next_cursor"] == "c" * 274 and asked["as_of"]["branch"] == "main"
    cards = [
        {**row, "body": "", "elided": True, "granularity": "card", "next": "code.symbol name=f"}
        for row in _two()
    ]
    none = lr.mcp_op_result("code.search", _reply(cards), {**query, "bodies": "none"}, None)
    assert [set(row) for row in none["results"]] == [
        {"path", "start_line", "end_line", "symbol", "kind", "reason"}
    ] * 2
    assert "next_cursor" not in none
    full = lr.mcp_op_result("code.search", _reply(_two()), {**query, "explain": True}, None)
    assert full["results"][0]["unit_id"] and full["route"] == "hybrid"


def test_matching_lines_are_few_short_and_in_source_order() -> None:
    body = "".join(f"    quota_{i} = usage_limit({i})  # {'x' * 200}\n" for i in range(6))
    whole = _unit("quota.py", "def quota():\n" + body, start=100)
    query = {"query": "where is the quota usage_limit set"}
    lines = lean_code("code.search", _reply([whole, _unit("b.py", "x = 1\n")]), query)["results"][
        0
    ]["lines"]
    assert len(lines) == code_place_source.PLACE_MATCHING_LINES
    assert [line.split(":")[0] for line in lines] == ["101", "102"]
    assert all(len(line) <= code_place_source.PLACE_LINE_CHARS + len("101: ") for line in lines)
    skeleton = _unit(
        "cls.py",
        "class Quota:\n    def usage_limit(self):\n    # … body elided (indexed as its own chunk) …\n",
        kind="class_skeleton",
    )
    skeleton["end_line"] = 400
    out = lean_code(
        "code.search", _reply([skeleton, whole]), {"query": "quota usage_limit elided chunk"}
    )
    assert out["results"][0]["lines"] == ["class Quota:", "def usage_limit(self):"]
    assert "lines" not in lean_code("code.search", _reply(_two()), {"query": "zz"})["results"][0]


def test_a_skeleton_can_have_as_many_lines_as_the_class() -> None:
    # A prepended doc comment can offset the missing method body.
    row = _unit(
        "quota.py",
        "Quota checks\nclass Quota:\n    def check(self):\n    # … body elided …\n",
        kind="class_skeleton",
    )
    place = lean_code("code.search", _reply([row]), {"query": "quota"})["results"][0]
    assert "body" not in place
    assert place["lines"] == ["Quota checks", "class Quota:"]


def test_a_reference_head_can_have_as_many_lines_as_the_fixture() -> None:
    path = "tests/queries/0/0100.reference"
    text = "filename\u2028".ljust(REFERENCE_HEAD_CHARS, "x") + "\noriginal second line\n"
    chunk = reference_chunk(path, text.encode())
    row = _unit(path, chunk.content, start=1, end_line=chunk.end_line, kind=chunk.kind)
    for budget in (0, 300):
        args = {"query": "reference filename", "token_budget": budget}
        place = lean_code("code.search", _reply([row]), args)["results"][0]
        assert "body" not in place
        assert place["lines"] == [text[: code_place_source.PLACE_LINE_CHARS]]


def test_only_source_after_a_function_preface_gets_line_numbers() -> None:
    row = _unit(
        "quota.go",
        "Quota counts requests.\nOne per call.\nfunc Quota() int {\r\n    return count\r\n}\r\n",
        start=1,
        end_line=3,
    )
    place = lean_code("code.search", _reply([row]), {"query": "quota"})["results"][0]
    assert "body" not in place
    assert place["lines"] == ["Quota counts requests.", "1: func Quota() int {"]


def test_matching_lines_follow_physical_line_breaks_in_a_continuation() -> None:
    row = _unit(
        "quota.py",
        '# … continued from def check():\n    label = "a\u2028b"\n    return quota(label)\n',
        start=51,
        end_line=52,
    )
    place = lean_code("code.search", _reply([row]), {"query": "label quota"})["results"][0]
    assert place["lines"] == ['51: label = "a\u2028b"', "52: return quota(label)"]


@pytest.mark.parametrize(
    "body",
    ["x = quota  # … line continues\n", "quota\r", "quota\n… continued at line 11\n"],
)
def test_an_incomplete_line_or_window_is_never_a_whole_definition(body: str) -> None:
    row = _unit("quota.py", body, end_line=10, kind="other")
    place = lean_code("code.search", _reply([row]), {"query": "quota"})["results"][0]
    assert "body" not in place
    assert place["lines"] == [body.split("\n")[0].strip()]


@pytest.mark.parametrize(
    "marker",
    [
        "// … continued from UInt64 Quota::usageLimit(const Account & account)\n",
        "/* … continued from .quota-usage-limit {\n",
        "    /* … body elided (indexed as its own chunk) … */\n",
        "    // … body elided (indexed as its own chunk) …\n",
        "… continued at line 61\n",
    ],
)
def test_a_line_the_chunker_wrote_is_no_matching_line_in_any_language(marker: str) -> None:
    source = "    return account.quota().usageLimit();\n"
    piece = _unit("Quota.cpp", marker + source + "    // the limit\n")
    query = {"query": "quota usage limit continued body elided chunk"}
    lines = lean_code("code.search", _reply([piece, _unit("b.py", "x = 1\n")]), query)["results"][
        0
    ]["lines"]
    if marker.startswith("… continued at line"):
        assert lines == [source.strip(), "// the limit"]
    else:
        assert lines == [f"11: {source.strip()}", "12: // the limit"]


def test_places_fit_the_budget_and_a_call_can_set_its_own() -> None:
    line = "    quota_usage = quota_usage_limit(account, period)  # the quota a period allows\n"
    rows = [
        _unit(f"dir/module_{i}.py", "def quota_usage():\n" + line * 3, lexical_rank=i + 1)
        for i in range(25)
    ]
    query = {"query": "quota usage limit of an account", "top_k": 25}
    out = lean_code("code.search", {**_reply(rows), "has_more": False}, query)
    places = out["results"]
    assert estimate_json_tokens(places) <= settings.code_search_places_token_budget
    assert 1 < len(places) < 25 and out["has_more"] is True
    assert [row["path"] for row in places] == [row["path"] for row in rows[: len(places)]]
    assert not any("lines" in row for row in places), "lines leave before places do"
    fewer = lean_code("code.search", _reply(rows[:8]), query)["results"]
    assert len(fewer) == 8 and "lines" in fewer[0] and "lines" not in fewer[-1]
    unlimited = lean_code("code.search", _reply(rows), {**query, "token_budget": 0})["results"]
    assert len(unlimited) == 25 and all(len(row["lines"]) == 2 for row in unlimited)
    asked = lean_code("code.search", _reply(rows), {**query, "token_budget": "300"})["results"]
    assert estimate_json_tokens(asked) <= 300 < estimate_json_tokens(places)


def _served(arguments: dict[str, Any], rows: list[dict[str, Any]]) -> Any:
    """The MCP reply to `arguments` when the index holds `rows`: the op's own budgeting
    of the validated call, then the reply shaping."""
    call = _validated_input(1, OPERATIONS_BY_NAME["code.search"], arguments, "r")
    plan = page_plan(call)
    units, _ = budget_units(
        [CodeUnit.model_validate(row) for row in rows], plan.token_budget, bodies=plan.bodies
    )
    served = [unit.model_dump(mode="json") for unit in units]
    return lr.mcp_op_result("code.search", _reply(served), arguments, None)


@pytest.mark.parametrize(
    ("options", "annotate"),
    [
        ({}, False),
        ({"bodies": "none"}, False),
        ({"cursor": "page"}, False),
        ({"namespaces": ["a", "b"]}, False),
        ({"annotate": True}, True),
        ({"annotate": False}, False),
        ({"bodies": "auto"}, True),
        ({"bodies": "auto", "annotate": False}, False),
        ({"bodies": "paths"}, True),
        ({"bodies": "preview"}, True),
        ({"explain": True}, True),
        ({"explain": True, "annotate": False}, False),
    ],
)
def test_only_places_skip_implicit_risk_annotation(options: dict[str, Any], annotate: bool) -> None:
    args = {"query": "where do we retry uploads", **options}
    call = _validated_input(1, OPERATIONS_BY_NAME["code.search"], args, "r")
    assert isinstance(call, CodeSearchInput)
    assert call.annotate is annotate
    # A next call from a reply cut carries annotate only if the caller set it.
    sent = call.model_dump(mode="json", exclude_unset=True)
    assert sent.get("annotate") == options.get("annotate")
    assert CodeSearchInput.model_validate(args).annotate is options.get("annotate", True)


def test_assistant_search_keeps_its_annotations(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lr, "assistant_call", lambda: True)
    call = _validated_input(1, OPERATIONS_BY_NAME["code.search"], {"query": "uploads"}, "r")
    assert isinstance(call, CodeSearchInput) and call.annotate


@pytest.mark.parametrize(
    "query",
    [
        "What happens when two workers claim the same job?",
        "How does a reader handle an empty queue?",
        "I call counter.add(2) twice. What does counter.value() return?",
        "In my test I pass an empty path. Which error reaches the client?",
        "With a caller in another directory, what will the second call return?",
        "I use a URL from the examples. Which branch runs and why?",
        "After encode('docs'), which bytes reach the stream?",
        "What does Reader.find('path') return to the caller?",
        "The buffer is empty. What value does find return?",
        "In my cache, find takes a predicate. Which entries are visited, and what does find return?",
        "If I instead call `parse(tags)`, what list will I find at the key `'names'`?",
        "After I call `read(m)`, which value do we find under key `x`?",
        "I run the command. What exit code can my test read from the result?",
        "I run `job.run()`. What error can our test observe from the result?",
        "What will I see after the retry? Which action runs last?",
        "I pass `--file docs` twice. What is the resulting state?",
        "Which object is returned if the cache is empty?",
        "Will an empty input throw an exception or return a default?",
        "How many entries remain after the update?",
        'If my test calls open("docs"), do I get the same object back?',
        "How does the worker handle timeouts",
        "I write to a directory in the test. What will the reader see?",
        "If a caller passes a list of paths, what does parse() do?",
        "What happens if a caller sends data twice?",
        "In what order are the callbacks run?",
        "What encoding does parse() choose for this input?",
        "I parse two rows. What are the keys on the second record?",
        "What does the first page contain afterward?",
        "Which fields are on the resulting object?",
        "Does the parser reject an empty block?",
        "Does the parser accept trailing whitespace?",
        "Are the buffers shared?",
        "How long must the worker wait to retry?",
        "How often do the handlers run?",
        "Which handlers on the listener run first?",
        "Which functions does the profiler report?",
        "What does reset() return and which handler is in the slot afterward?",
        "What happens if my service calls it twice?",
        "What happens when a service calls pop() twice?",
        "What happens if pop() is called twice?",
        "What happens when pop() is called twice?",
        "How does the List class handle duplicates?",
        "How does the Queue class handle duplicates?",
        "What does the caller receive when the list is empty?",
        "What messages does view.render(exc, path='total') return?",
        "What does render(path = name, file='-') produce?",
        "Return values differ between tests. What does read() return?",
        "Return codes vary by file. What does read() return?",
        "I want to read a file. What does read(path='x') return?",
        "I also need a file handle. What does read(path='x') return?",
        "I need to write two tests. What does read(path='x') return?",
        "If I run two calls, what reaches my caller?",
        "Which error reaches our caller if the input is empty?",
        "I run first() and second() independently. What value do I see in each test?",
        "I try two calls. What result do I get in both tests?",
        "Which workers can finish before I release the lock?",
        "Two requests overlap. What does the first caller get if the retry fails?",
        "What does the next caller see, and what value is cached?",
        "Does the waiting caller receive a copy?",
        "After router.reset(), which handler responds to the request?",
        "If I disable retries, which handler responds to failures?",
        "After I reload the broker, which handlers respond to notifications?",
        "With retries disabled, which handler responds to the error?",
        "If I call parse() with line numbers enabled, what does it return?",
        "When I run resolve() with symbolic links, what does it return?",
        "With references enabled, what does visit() return?",
        "With links in the HTML, what does parse() return?",
        "With paths in multiple directories, what does resolve() return?",
        "How does the parser handle HTML, including links and images?",
        "If I call parse() with HTML, including links and images, what does it return?",
        "If I call parse() and include links in the HTML, what does it return?",
        "What happens if I call parse() and include links in the HTML?",
        "Including symbolic links, how many entries does scan() return?",
        "Including hard links, how does du() calculate disk usage?",
        "Including hidden files, how many entries does scan() return?",
        "Including empty files, how does du() calculate disk usage?",
        "What happens if the second caller receives a stale reference?",
        "What happens if the first caller gets the last line?",
        "If the hook raises, how does that error reach the caller?",
        "What does read() return? I pass an empty path.",
        "I pass an empty path. What does read() return?",
        "What does pop() return? The tests create an empty queue.",
        "What does parse() do? My file has two records.",
        "What happens if the shared cache is used after it expires?",
        "What happens after the listener is invoked?",
        "Which listeners get a Reset call and what order do they run in?",
        "What happens if open() gets a missing path?",
        "What happens if I pass an empty directory?",
        "What happens if I call backup(data, root) with a missing directory?",
        "What happens if a worker calls it before setup finishes?",
        "What filename does the compressor generate?",
        "Which path will the resolver use for the second request?",
        "The tests create an empty queue. What does pop() return?",
        "My class calls pop() twice. What happens on the second call?",
        "What does pop() do? In my test a worker retries. Which error reaches it?",
        "Which class does the factory return?",
        "I queue three lines and call flush(). Which lines print first?",
        "I run ship -p data /input/batch.pack.zip. Which items are created and where are they written?",
        "When I run `ship export --compact`, what does it print by default?",
        "I make `result = parser.read(text)`. What is `result.name`?",
        "I assign `rows := load(input)`. What is `rows[0].id`?",
        "I call `queue.extend(batch)`. What are the contents of the queue afterward?",
        "I call `queue.extend(batch)`. What are the contents of the queue afterward?  ",
        "I call `append(q, row)`. What are the contents of `q` afterward?",
        # Asking for the output already requests source without a container binding.
        "After `queue.update() // output`, what are the contents of output?",
        "I use tools/cache with data. After `cache.Update(x)`, what are the keys in data?",
        "I create b, call `b.reset()`, and run `b.store(data)`. What are the contents of b afterward?",
        "I use `result = decode(data)`. What are the exact entries in result afterwards?",
        "After `cache.update(key, item)`, what are the keys in cache?",
        "The source struct has two fields. After `writer.Flush(input, out)`, "
        "what are the final slices under Left and Right?",
        "I run `normalize(a, b)`. What are the exact contents of a and b afterward?",
        "I call `r = queue.pop()`. What is `r.label`? Does `r is first` evaluate to true?",
        "I try the following.\n```go\nr := Parse(s)\n```\nWhat does it return?",
        "I run this.\n```js\nlet result = f(1)\n```\nWhat is `result.keys`, in order?",
        "I run this.\n~~~py\nres = parse(s)\n~~~\nWhich fields are on the resulting object?",
        "I load the following configuration.\n```yaml\nkey: 2\n```\nWhat value do I get for data['key']?",
        "I run this code.\n```ts\nconst obj = apply(x)\n```\nIs `obj === x` true? What value does `obj.size` have?",
        'Which relative paths does `read("input").unwrap()` yield? I want only the results.',
        'Which paths do I get from iterating over `scan("docs").unwrap()`?',
        'What paths does `read("source paths and line numbers").unwrap()` yield?',
        'I pass a relative path. What does `read("sample").unwrap()` yield?',
        'Which lines does `read_lines("logs").unwrap()` yield?',
        'Which links does `parse("logs").unwrap()` yield?',
        'What lines of output does `read("sample").unwrap()` yield?',
        'I have a directory with files `a` and `b`. What does `read("sample").unwrap()` yield?',
        'With paths containing spaces, what values does `read("sample").unwrap()` yield?',
        'With files and symlinks, what does `read("sample").unwrap()` yield?',
        'With a file of empty lines, what does `read_lines("logs").unwrap()` yield?',
        "What do two consecutive calls to `queue.take()` return?",
        "For this stream, which values will three calls to `next(stream)` yield, in order?",
        "What does a call to `counter.read()` produce?",
        "In the dictionary returned by `group(items)`, what is under `active`?",
        "In the map returned by `scan(tags)`, what is under `test_id`?",
        "In the result returned by `parse(body)`, what, if anything, is under `meta`? "
        "For each nested object, list only its fields.",
        "I use `new Writer().indent(null)`. What exact text does it write for the first event "
        "and, in a separate document, for the next event? Please show the spaces.",
        "I call `format(record)`. What output does it write? Preserve whitespace.",
        'With a path to an empty directory, what does `read("sample").unwrap()` yield?',
        'No source files exist in this directory. What does `read("sample").unwrap()` yield?',
        'No files contain Rust code. What values does `read("sample").unwrap()` yield? '
        "Show the code.",
        'No paths point to source. What values does `read("sample").unwrap()` yield?',
        'With an absolute path, what values does `read("/tmp/a").unwrap()` yield? Show the code.',
        'With a file, what values does `read("sample").unwrap()` yield?',
        'No code was generated. What does `read("sample").unwrap()` yield?',
        'What values does `read("sample").unwrap()` yield? Show the code.',
        'I use this to list files. What values does `read("sample").unwrap()` yield?',
        'My directory contains no source files. What values does `read("sample").unwrap()` yield?',
        'When the path is invalid, what values does `read("sample").unwrap()` yield?',
        'My directory contains files `paths` and `lines`. What paths does `read("*").unwrap()` yield?',
    ],
)
def test_coding_behavior_questions_use_the_same_page_as_explicit_source(query: str) -> None:
    op = OPERATIONS_BY_NAME["code.search"]
    args = {"query": query}
    source = {"bodies": "auto", "token_budget": 2400}
    call = _validated_input(1, op, args, "r", toolset="coding+tracker")
    assert isinstance(call, CodeSearchInput)
    assert call == _validated_input(1, op, {**args, **source}, "r", toolset="coding")
    assert args == {"query": query}
    http = CodeSearchInput.model_validate(args)
    assert http.bodies is None and http.token_budget is None


@pytest.mark.parametrize(
    "query",
    [
        "queue.pop",
        "queue capacity limit",
        "Where is the queue declared?",
        "Where does dispatch run, and what happens there?",
        "What does the documentation say about empty queues?",
        "How is the queue tested?",
        "How do I find the call sites of pop()?",
        "Which calls to `cache.get()` return null?",
        "What do test calls to `cache.get()` return?",
        "What do two calls to `pop()` return, and how many methods call `pop()`?",
        "What do two calls to `pop()` return according to `README`?",
        "What do two calls to `pop()` return in `test_pop`?",
        "What do two calls to `pop()` return in `test_pop()`?",
        "What do two calls to `pop()` return according to `docs/queue`?",
        "What do two calls to `pop()` return, and which services make those calls?",
        "In `test_read()`, what do two calls to `read()` return?",
        "According to `docs/queue`, what do two calls to `read()` return?",
        "List refs to `pop()`. What do two calls to `pop()` return?",
        "Don't return code. What do two calls to `pop()` return?",
        "Don't return code, what do two calls to `pop()` return?",
        "What do two calls to `pop()` return, and list refs too?",
        "What do two calls to `cache.get()` return according to the documentation?",
        "List calls to `cache.get()` that return a value.",
        "Which callers of `queue.pop()` return a value?",
        "What do two calls to `read()` return, and where is it declared?",
        "What do two calls to `read()` return? Include the tests.",
        "What do two calls to `read()` return? Show only file names.",
        "What do two calls to `read()` return? Please show whitespace and line numbers.",
        "Show the call graph. What do two calls to `read()` return?",
        "In the dictionary returned by `group(items)`, what is under `active`? List references.",
        "In the source tree returned by `load()`, what is under `src`?",
        "In the map returned by `lookup()`, what is under `cfg`? For each object, list its callers.",
        "I use `encode(x)`. Which document describes the output? Please show whitespace.",
        "I use `encode(x)`. Where does it write the result? Show the whitespace.",
        "What do two calls to `encode(x)` return? Show whitespace. Tests too.",
        "Where do I find the keys for the cache?",
        "Which method does find call?",
        "What value does find return, and where is it declared?",
        "What does find return, and can you also look for `get`?",
        "What does find return? Also look for `get`.",
        "What does find return, and can you grep for `get`?",
        "What does find return, and can you list every place it appears?",
        "What calls get(), and what does find() return?",
        "Which operations use get(), and what does find return?",
        "I'm looking for all places that call find(). What does find return?",
        "I'm trying to find all callsites of `find`. What does find return?",
        "I'm trying to find src/util.py. What does find return?",
        "We hope to find `get`. What does find return?",
        "I use the app and need to find src/lib.rs. What does find return?",
        "What exit code can my test read from the result, and what calls run()?",
        "What error can our test observe from the result, and how do I grep for `get`?",
        "What value will I find at key x, and can you check every occurrence?",
        "What exit code can my test read from result, and can you locate the call?",
        "I also need source locations. What value does find return?",
        "What value does find return? I would also like the file paths.",
        "What value does find return? I'd also like the file paths.",
        "We’d like the path too. What value does find return?",
        "What value does find return? Only show file paths.",
        "What value does find return? File paths only.",
        "What value does find return? File names only.",
        "What value does find return? No code, just paths.",
        "What value does find return? I'd like to see the callers.",
        "What value does find return? I need to see the tests.",
        "What does find return? Also search for `get`.",
        "What does find return? Show all uses.",
        "What does find return? Show me every invocation.",
        "What does find return? Docs only.",
        "What does find return? Don't include code.",
        "If I instead call `read()`, which handler responds? Paths only.",
        "If I instead call read(), what reaches my caller? File paths only.",
        "Also search for `get`. What does find return?",
        "All uses, please. What does find return?",
        "Show me every invocation. What does find return?",
        "List calls to read(). What does find return?",
        "List occurrences of `find`. What does find return?",
        "I want all occurrences of `find`. What does find return?",
        "List occurrences of `get`. What does find return?",
        "No snippets please. What does find return?",
        "What exit code can my test read from the result? Test cases only.",
        "What value does find return? Just the filenames.",
        "What value does find return? Also, show me the paths.",
        "What value does find return? And give me the paths.",
        "What value does find return? Also, find the tests.",
        "What value does find return? And list its callers.",
        "What exit code can my test read from the result? Only the path.",
        "What value does find return? Tell me the filenames.",
        "What value does find return? Show me just the paths.",
        "What list will I find at the key `x`? Please only show the file paths.",
        "Where will I find the tests for the key `color`?",
        "What list will I find at the key `x`? What tests cover it?",
        "What should my test assert about the exit code?",
        "What exit code can my test read from the result, and which tests check it?",
        "What does the signature of pop() look like?",
        "When is pop() called?",
        "What happens if pop() is called twice and where is it called?",
        "What does pop() return? Where is it used?",
        "How does the example use pop()?",
        "What is a queue?",
        "What is a queue? What happens when it is full?",
        "What is the role of a queue?",
        "Which functions call pop()?",
        "Which method does dispatch() use?",
        'Which source paths define `read("input").unwrap()`?',
        'Which paths do I get from iterating over `scan("docs").unwrap()`? List its callers.',
        'Which paths does `scan("docs").unwrap()` yield? I also need the source paths.',
        'With file paths and line numbers, what paths does `read("sample").unwrap()` yield?',
        'In Rust, list all callers. What paths does `read("sample").unwrap()` yield?',
        "In Rust, with the source file and line numbers, "
        'what paths does `read("sample").unwrap()` yield?',
        'In Rust, with source links, what paths does `read("sample").unwrap()` yield?',
        "In your answer, only paths and line numbers. "
        'What paths does `read("sample").unwrap()` yield?',
        'In your answer, no code blocks. What paths does `read("sample").unwrap()` yield?',
        'In your answer, just the file paths. What paths does `read("sample").unwrap()` yield?',
        'In Rust, just the file paths. What paths does `read("sample").unwrap()` yield?',
        'In Rust return the source file. What paths does `read("sample").unwrap()` yield?',
        "In your answer please include file paths and line numbers. "
        'What paths does `read("sample").unwrap()` yield?',
        'What paths does `read("sample").unwrap()` yield? I would also like the source paths.',
        'With line numbers, which relative paths does `read("sample").unwrap()` yield?',
        'With file names, what paths does `read("sample").unwrap()` yield?',
        'With file:line links, what paths does `read("sample").unwrap()` yield?',
        'With `file:line` links, what paths does `read("sample").unwrap()` yield?',
        'With a link to the source, what paths does `read("sample").unwrap()` yield?',
        'Without showing code, what paths does `read("sample").unwrap()` yield?',
        'With file and line, what paths does `read("sample").unwrap()` yield?',
        'With source links, what paths does `read("sample").unwrap()` yield?',
        'Including line numbers, what paths does `read("sample").unwrap()` yield?',
        'With source file names, what paths does `read("sample").unwrap()` yield?',
        'Line numbers only. What paths does `read("sample").unwrap()` yield?',
        'If possible, cite line numbers. What paths does `read("sample").unwrap()` yield?',
        'In Rust, cite line numbers, what paths does `read("sample").unwrap()` yield?',
        'I would like to see line numbers. What paths does `read("sample").unwrap()` yield?',
        'I need no code. What paths does `read("sample").unwrap()` yield?',
        'I use Rust and need the source file too. What paths does `read("sample").unwrap()` yield?',
        'I use Rust and want no code. What paths does `read("sample").unwrap()` yield?',
        'The output should contain no code. What paths does `read("sample").unwrap()` yield?',
        'What paths does `read("sample").unwrap()` yield and can you link to the source?',
        'What paths does `read("sample").unwrap()` yield? No code.',
        'What paths does `read("sample").unwrap()` yield? Please skip all code.',
        'What paths does `read("sample").unwrap()` yield? Please don’t show code.',
        'What paths does `read("sample").unwrap()` yield? Tell me the file.',
        'What paths does `read("sample").unwrap()` yield? A link would be useful.',
        'What paths does `read("sample").unwrap()` yield? Please omit the source.',
        'What paths does `read("sample").unwrap()` yield? The file names would help.',
        'Which paths does `read("sample").unwrap()` yield? The file paths would help.',
        'With file paths and line numbers, what values does `read("sample").unwrap()` yield?',
        'What results does `read("sample").unwrap()` yield? I would also like the source paths.',
        "What does dispatch() return? Which handler is in this module?",
        "What happens if it fails? List the files involved.",
        "Find tests for pop(). What will happen when the list is empty?",
        "Which example shows how pop() behaves?",
        "What value is returned, and which test covers it?",
        "What does read(path='x') return and where is the file?",
        "What does read(path='x') return? Give me a link to the source.",
        "What does read(path='x') return? Please return the file path.",
        "What does read(path='x') return? I need the exact file path.",
        "I want both callers. What does read(path='x') return?",
        "What does read(path='x') return? We would like the tests.",
        "What does read(path='x') return? Return all its callers.",
        "What does read(path='x') return? Also return the tests.",
        "What does read(path='x') return? Which path contains its definition?",
        "What does read(path='x') return? Show its tests.",
        "What reaches my caller? Include the call sites.",
        "What reaches my caller of submit()?",
        "What should I assert in each test?",
        "Which values are asserted in both tests?",
        "Which values are checked in both tests?",
        "Which helpers do we call in both tests?",
        "What do we set up for each test?",
        "Which files do we open in each test?",
        "What does render(path='foo') return? Which values are verified in both tests?",
        "What do we check in each test?",
        "What coverage do we get in both tests?",
        "How do I verify the result after each test?",
        "What does read() return in each test? Show their definitions.",
        "Which callers run before I release the lock?",
        "Show the definition of pop(). Which error will it raise?",
        "Which class defines pop() and what does it return?",
        "What does pop() return? Show its callers.",
        "What does pop() return? Show me the caller.",
        "Show me a caller. What does pop() return?",
        "Which caller receives the callback?",
        "What does the test caller receive?",
        "What does the second caller receive? List the callers of read().",
        "Which handler responds to GET /status?",
        "With file paths and line numbers, which handler responds to GET /status?",
        "With references to the tests, what does the second caller receive?",
        "Including exact call sites, what does the caller receive?",
        "With source filenames, which handler responds to GET /status?",
        "With file and line numbers, which handler responds to GET /status?",
        "If possible, which handler responds to GET /status?",
        "If you can provide file names and line numbers, which handler responds to GET /status?",
        "If I need file names, which handler responds to the request?",
        "If I need references, which handler responds to GET /status?",
        "What does the second caller receive? Provide a link to the source.",
        "What does the next caller receive? Include a citation.",
        "What does the next caller receive, and give the source links?",
        "What does the second caller receive? Please link to the source.",
        "After app.mount(), which handler responds to GET /status? Link to the source.",
        "What does the second caller receive? Can you provide source links?",
        "What does the second caller receive? Show me the exact line.",
        "With retries disabled, which handler responds to POST /foo? Give its source line.",
        "What does the second caller receive? Include source links.",
        "What does the second caller receive? Also provide links to the tests.",
        "After app.mount(), which handler responds to GET /status? Where is it defined?",
        "If I send a bad header, which handler calls validate()?",
        "What does pop() return? Point me to the caller.",
        "What does pop() return? List the classes.",
        "What does pop() return and which class calls it?",
        "What is the output according to the docs?",
        "Where is pop() defined? What happens when the input is empty?",
        "What does pop() return? Include the line numbers.",
        "How do I get started? Please include usage examples.",
        "What does pop() return? Cite the tests that verify it.",
        "What does pop() return? Any examples?",
        "What happens if pop() fails? Its callers?",
        "Any docs? What happens when the queue is empty?",
        "How does pop() behave? Tests please.",
        "What does pop() return? Point me to the tests.",
        "Point me to the tests. What does pop() return?",
        "Link to the docs. What does pop() return?",
        "Trace the call sites. What does pop() return?",
        "What does pop() return? Which services call pop()?",
        "Which services call pop? What does it return?",
        "What does pop() return? Which other services invoke stack.pop()?",
        "Which services use the stack? What does it return?",
        "Which services call `pop()`? What does it return?",
        "What does pop() return? Link to the docs.",
        "What does pop() return? Trace the call sites.",
        "What does pop() return? Trace the call chain.",
        "What does pop() return? Which services use this function?",
        "What does pop() return and which classes call pop()?",
        "How does pop() behave? Which class implements pop()?",
        "What is an exception?",
        "Will you add a queue implementation?",
        "What is the code for the worker? Which method handles timeouts?",
        "What does save() do? Which method handles the result?",
        "What happens after a retry and which functions call the worker?",
        "What happens if a worker fails, which files should I check?",
        "Where are the outputs written?",
        "When I run ship --compact which tests check the output?",
        "I run ship --compact. Which function writes the output?",
        "I run ship --compact. Where is the output format defined?",
        "Which module writes the output when I run ship export --compact?",
        "When I run ship export --compact, where is the output written in the source code?",
        "When I run ship export --compact, where is the output written in the codebase?",
        "Which class writes the output when I run ship export --compact?",
        "I run ship export --compact. Which line numbers control the output?",
        "I run ship export --compact. Which script writes stdout?",
        "I run ship export --compact. What line writes to stdout?",
        "I run ship export --compact. Which package prints the output?",
        "What does save() return? Which file is it in?",
        "What does save() return and which path contains the implementation?",
        "What does parse() do? Which class is responsible for the output?",
        "What happens to a failed job? Which methods use it?",
        "Who calls it if the queue is empty?",
        "Where can I see the generated filenames?",
        "What happens if the flag is set? Find the callers handling the result.",
        "I run `x = read()`. What is `config.value`?",
        "I run `x = read()`. What is `x.value`? Which test covers this?",
        "I run `x = read()`. What is `x.value`? Please include citations.",
        "I run `x = read()`. What is `x.value`? I need the exact file path.",
        "I run `x = read()`. I need the exact filename. What is `x.value`?",
        "I run this.\n```js\nconst x = read()\n```\nI need the exact filename. What is `x.value`?",
        "I run `x = read()`. Return the declaration. What is `x.value`?",
        "I run `x = read()`. I want the module name. What is `x.value`?",
        "I run `x = read()`. What is `x.value`? Show callers.",
        "Where is the definition? I run this.\n```go\nr := Parse(s)\n```\nWhat does it return?",
        "I run this.\n```js\nconst x = read()\n```\nWhat is `x.value` and which file defines it?",
        "I run this.\n```js\nconst x = read()\n```\nWhere is read defined?",
        "I run this.\n```js\nconst x = read()\n```\nWhat is `x.value`? Name the files too.",
        "I run this.\n```js\nconst x = read()\n```\nWhich other functions call read?",
        "I run this.\n```js\nconst x = read()\n```\nWhat is `other.value`?",
        "I run this.\n```js\nconst x = read()\nWhat is `x.value`?",
        "I run this.\n```js\nconst x = read()\n~~~\nWhat does read return?",
        "I run this.\n```js\nconst x = read()\n```\n```js\nf(x)\n```\nWhat does f return?",
        "I run this.\n```md\nWhat does read() return?\n```\nWhere is it defined?",
        "I read a ticket.\n```text\nPlease find the implementation\n```\nWhat does it return?",
        "I run this. Include links.\n```js\nf(x)\n```\nWhat does it return?",
        "I run this.\n```js\nf(x)\n```\nWhat does it return? And which line?",
        "I run this.\n```js\nf(x)\n```\nWhat does it return? Which tests cover f?",
        "I run `x == y`. What is `x.value`?",
        "I use `x => load(x)`. What is `x.value`?",
        "I call `e = read('x = queue.pop()')`. What is `x.value`?",
        "I call `queue.extend(batch)`. What are the contents of the queue?",
        "After `data`, what are the keys in cache?",
        "After `cache.update(key, item)`, what are the keys in the config file?",
        "After `read(x)`, what are the contents of the file?",
        "After `read(x)`, what are the contents of `state.json`?",
        "After `read(x)`, what are the contents of `docs/`?",
        "After `build()`, what are the contents of the `directory`?",
        "After `scaffold()`, what are the contents of the subdirectory?",
        "After `build(subfolder)`, what are the contents of the subfolder?",
        "After `queue.extend(batch)`, what are the contents of the workspace?",
        "I start with an empty workspace. After `build()`, what are the contents of the workspace?",
        "In a clean checkout. After `build()`, what are the contents of the checkout?",
        "With all usage sites listed, after `cache.update(k,v)`, what are the keys in cache?",
        'With "references to extend()" included, after `queue.extend(x)`, what are the contents of queue?',
        'After `copytree("src", "build/dist")`, what are the contents of `dist`?',
        "After `copytree('src', 'build')`, what are the contents of build?",
        "After `queue.update() // dist`, what are the contents of dist?",
        "With the call-sites listed, after `cache.update(k, v)`, what are the keys in cache?",
        "Show me `src/config.py`. After `load(input)`, what are the contents of cache?",
        "Show the documentation. After `load(input)`, what are the contents of cache?",
        "I need the directory containing the definition. "
        "After `merge(a,b)`, what are the contents of a?",
        "Return the folder. After `merge(a,b)`, what are the contents of a?",
        "With module names, after `merge(a,b)`, what are the contents of a?",
        "I run `scaffold()`. What are the contents of `LICENSE` afterward?",
        "After `scaffold()`, what are the contents of `Pipfile`?",
        "After `scaffold()`, what are the contents of the repository?",
        "After `scaffold()`, what are the contents of NOTICE and COPYING?",
        "I run `scaffold()`. What are the contents of the Dockerfile afterward?",
        "I run `scaffold()`. What are the contents of the Makefile afterward?",
        "I run `scaffold()`. What are the contents of `Rakefile` afterward?",
        "Return the function definition. After `queue.extend(batch)`, what are the contents of the queue?",
        "I need `README`. After `queue.extend(batch)`, what are the contents of the queue?",
        "I want its declaration. After `append(q, x)`, what are the contents of q?",
        "With the `LICENSE` visible, after `append(q, x)`, what are the contents of q?",
        "With `src/` listed, after `cache.update(k, v)`, what are the keys in cache?",
        "With src/ listed, after `cache.update(k, v)`, what are the keys in cache?",
        "With src/config listed, after `cache.update(k, v)`, what are the keys in cache?",
        "With src\\config listed, after `cache.update(k, v)`, what are the keys in cache?",
        "With the `call sites` listed, after `cache.update(k, v)`, what are the keys in cache?",
        "With the `line numbers` visible, after `append(q, x)`, what are the contents of q?",
        'In "config/local" after `cache.update(k, v)`, what are the keys in cache?',
        "In `app\\settings` after `cache.update(k, v)`, what are the keys in cache?",
        "After `read(x)`, what are the entries in `references`?",
        "After `read(x)`, what are the keys in 'config.ini'?",
        'After `read(x)`, what are the keys in "report.json"?',
        "After `read(x)`, what are the contents of the module?",
        "I call `add(x)`. What are the contents of the directory afterward?",
        "I run `build()` in the `dist` dir. What are the contents of `dist` afterward?",
        "I run `build()` in `dist`. What are the contents of `dist` afterward?",
        "After `os.mkdir(dir)`, what are the contents of dir?",
        "After `os.mkdir(subdir)`, what are the contents of `subdir`?",
        "I run `build(dist)` in a subdir. What are the contents of `dist` afterward?",
        "I set `dist = Path('build/dist')` and call `dist.mkdir()`. What are the contents of `dist` afterward?",
        "After `os.mkdir(dist)`, what are the contents of dist?",
        "After `load('src/bin', items)`, what are the contents of items?",
        "After `shutil.copytree(src, dest)`, what are the contents of dest?",
        "After `shutil.rmtree(dest)`, what are the contents of dest?",
        "After `archive.extractall(dest)`, what are the contents of dest?",
        "After `shutil.copytree(src, dest)`, what are the entries in dest?",
        "After `archive.extractall(dest)`, what are the entries in dest?",
        "After `unpack(src, dest)`, what are the entries in dest?",
        "The manifest has two fields. After `build()`, what are the contents under `src` and `dist`?",
        "I call `queue.extend(x)` and need its call graph. What are the contents of queue afterward?",
        "With the call tree, after `queue.extend(x)`, what are the contents of queue?",
        "Enumerate all calls to `queue.extend()`. After `queue.extend(batch)`, what are the contents of queue?",
        "I call `queue.extend(batch)`, please list every invocation. What are the contents of queue afterward?",
        "I call `queue.extend(batch)` and please list its clients. What are the contents of queue afterward?",
        'I use "`queue.extend(batch)`" as a string. What are the contents of queue afterward?',
        "I call `queue.extend(batch)` and would like a list of all its uses. What are the contents of the queue afterward?",
        "I call `queue.extend(batch)` and check its invocations. What are the contents of the queue afterward?",
        "I am looking for invocations of `queue.extend`. After `queue.extend(x)`, what are the contents of queue?",
        "Please enumerate the functions that call `queue.extend`. After `queue.extend(x)`, what are the contents of queue?",
        "With all uses of `extend`, after `queue.extend(batch)`, what are the contents of queue?",
        "With all occurrences of extend, after `queue.extend(batch)`, what are the contents of queue?",
        "With `references to extend()` included, after `queue.extend(x)`, what are the contents of queue?",
        "Including all refs to `extend()`, after `queue.extend(x)`, what are the contents of queue?",
        "I call `add(x)`. What are the contents of the tests afterward?",
        "I call `add(x)`. What are the entries in the references afterward?",
        "I use `load(items)`. What are the entries in items afterward? Give me the references.",
        "Where is add defined? After `add(xs)`, what are the elements in xs?",
        "I call `store(x)`. What are the contents of the source directory afterward?",
        "I use `items`. What are the entries in items afterward?",
        "I use `'add(items)'`. What are the entries in items afterward?",
        "I use `items = [r'add(items)']`. What are the entries in items afterward?",
        "I use `items = [] # add(items)`. What are the entries in items afterward?",
        "I use `items = [] // add(items)`. What are the entries in items afterward?",
    ],
)
def test_coding_lookups_keep_places(query: str) -> None:
    call = _validated_input(
        1, OPERATIONS_BY_NAME["code.search"], {"query": query}, "r", toolset="coding"
    )
    assert isinstance(call, CodeSearchInput)
    assert call.bodies is None and call.token_budget == 0 and not call.annotate


@pytest.mark.parametrize(
    "options",
    [{"bodies": mode} for mode in ("none", "preview", "paths", "auto", None)]
    + [
        {"token_budget": 0},
        {"token_budget": 200},
        {"token_budget": None},
        {"bodies": "auto", "token_budget": 0},
        {"cursor": "page"},
        {"namespaces": ["one"]},
        {"namespaces": ["one", "two"]},
        {"repo_group": "checkout"},
        {"report": "full issue report"},
        {"explain": True},
    ],
)
def test_coding_search_preserves_explicit_controls_and_paging(options: dict[str, Any]) -> None:
    op = OPERATIONS_BY_NAME["code.search"]
    args = {"query": "What happens when the queue is empty?", **options}
    assert _validated_input(1, op, args, "r", toolset="coding") == _validated_input(
        1, op, args, "r", toolset="core"
    )


def test_coding_source_respects_operator_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    op = OPERATIONS_BY_NAME["code.search"]
    args = {"query": "What does pop() return on an empty queue?"}
    monkeypatch.setattr(settings, "mcp_toolset", "coding")
    places = _validated_input(1, op, args, "r", toolset="core")
    assert isinstance(places, CodeSearchInput) and places.bodies is None
    for budget in (300, 4000):
        monkeypatch.setattr(settings, "code_search_token_budget", budget)
        call = _validated_input(1, op, args, "r")
        assert isinstance(call, CodeSearchInput) and call.bodies == "auto"
        assert call.token_budget == min(budget, 2400)
    for field, value in (
        ("code_search_bodies_default", "none"),
        ("code_search_places_source_max_lines", 0),
        ("code_search_places_source_max_lines", 8),
        ("code_search_places_token_budget", 100),
    ):
        with monkeypatch.context() as patch:
            patch.setattr(settings, field, value)
            assert _validated_input(1, op, args, "r") == places


def test_a_finite_budget_bounds_the_places_and_keeps_their_lines(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    line = "    quota_usage = quota_usage_limit(account, period)  # the quota a period allows\n"
    rows = [_unit(f"dir/module_{i}.py", "def quota_usage():\n" + line * 40) for i in range(15)]
    query = {"query": "quota usage limit of an account"}
    default = _served(query, rows[:5])["results"]
    assert all(len(place["lines"]) == 2 for place in default)
    # a body is about 900 tokens: the op's own budgeting of 800 would serve cards
    assert _served({**query, "token_budget": 800}, rows[:5])["results"] == default
    larger = _served({**query, "top_k": 15, "token_budget": 1500}, rows)["results"]
    assert len(larger) == 15 and all("lines" in place for place in larger)
    assert estimate_json_tokens(larger) <= 1500
    # a reply with source is the op's page, within the op's budget
    source = {**query, "bodies": "auto"}
    assert all(row["body"] for row in _served(source, rows[:5])["results"])
    for asked in ({**source, "token_budget": 800}, {**query, "explain": True, "token_budget": 800}):
        assert not any(row.get("body") for row in _served(asked, rows[:5])["results"])
    monkeypatch.setattr(settings, "code_search_token_budget", 800)
    assert _served(query, rows[:5])["results"] == default
    assert not any(row.get("body") for row in _served(source, rows[:5])["results"])


def test_a_short_word_matches_a_whole_word_or_identifier_part_not_inside_a_word() -> None:
    body = (
        "def store(other):\n"
        "    offset = format(other)\n"
        "    cache.set(offset)\n"
        "    setQuota(for_user)\n"
        "    free_symbols = offset\n"
    )
    rows = [_unit("store.py", body), _unit("b.py", "x = 1\n")]
    out = lean_code("code.search", _reply(rows), {"query": "the set for"})
    assert out["results"][0]["lines"] == ["12: cache.set(offset)", "13: setQuota(for_user)"]
    longer = lean_code("code.search", _reply(rows), {"query": "symbol"})
    assert longer["results"][0]["lines"] == ["14: free_symbols = offset"]


def test_search_places_limit_the_query_words_used_for_matching(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = [_unit("a.py", "cache = {}\nreturn relationship\n"), _unit("b.py", "x = 1\n")]
    query = {"query": "cache relationship"}
    assert lean_code("code.search", _reply(rows), query)["results"][0]["lines"] == [
        "10: cache = {}",
        "11: return relationship",
    ]

    monkeypatch.setattr(settings, "code_search_places_query_max_words", 1)
    assert lean_code("code.search", _reply(rows), query)["results"][0]["lines"] == [
        "11: return relationship",
    ]


def test_a_score_lead_can_put_short_source_in_the_first_place() -> None:
    query = {"query": "save"}
    alone = lean_code("code.search", _reply([_unit("a.py", SAVE, via="symbol")]), query)
    assert alone["results"] == [
        {
            "path": "a.py",
            "start_line": 10,
            "end_line": 14,
            "symbol": "pkg.a::f",
            "kind": "function",
            "reason": "exact name",
            "body": SAVE,
        }
    ]
    lead = code_place_source.TOP_SOURCE_LEAD
    for second, has_source in ((0.03 / lead, True), (0.03 / (lead - 0.3), False)):
        rows = [_unit("a.py", SAVE), _unit("b.py", SAVE, score=second)]
        first, runner_up = lean_code("code.search", _reply(rows), query)["results"]
        assert ("body" in first) is has_source and ("lines" in first) is not has_source
        assert "body" not in runner_up
    long = _unit("a.py", SAVE * (settings.code_search_places_source_max_lines // 5 + 1))
    assert "body" not in lean_code("code.search", _reply([long]), query)["results"][0]
    # two namespaces rank on separate scales: a score lead across them is no lead
    rows = [_unit("a.py", SAVE, namespace="code-a"), _unit("b.py", SAVE, score=0.01)]
    assert "body" not in lean_code("code.search", _reply(rows), query)["results"][0]


def _quota_places(source: str, *, preface: str = "") -> list[dict[str, Any]]:
    quota = _unit(
        "rate.py", preface + source, symbol="rate::apply_quota", end_line=9 + source.count("\n")
    )
    notes = "# The quota for this request comes from the rate limit on the account.\n" * 2
    return [quota, *[_unit(f"other{i}.py", notes) for i in range(4)]]


def test_short_python_logic_can_fit_after_a_long_docstring() -> None:
    source = (
        "def apply_quota(request):\n"
        '    """Limits.\n' + "    Usage examples and exceptions.\n" * 24 + '    """\n'
        "    available = request.quota\n"
        "    if available is None:\n"
        "        return False\n"
        "    used = request.count\n"
        "    extra = request.extra\n"
        "    allowed = available - used\n"
        "    if extra > 0:\n"
        "        allowed += extra\n"
        "    if allowed <= 0:\n"
        "        return False\n"
        "    return True\n"
    )
    args = {"query": "How does apply_quota use the quota on a request?"}
    rows = _quota_places(source, preface="Limits.\n")
    ordinary = _served({**args, "token_budget": 0}, rows)["results"]
    places = _served(args, rows)["results"]
    lines = places[0]["lines"]
    assert lines[-11:] == [f"{i}: {text}" for i, text in enumerate(source.splitlines()[27:], 37)]
    assert len(lines) <= 14
    assert estimate_json_tokens(places) <= estimate_json_tokens(ordinary)


def test_docstring_matches_stay_when_the_complete_body_would_displace_them() -> None:
    source = (
        "def apply_quota(request):\n"
        '    """\n'
        "    incoming byte quota: the size of a request.\n"
        "    outgoing byte quota: the size of a response.\n" + "    Examples.\n" * 24 + '    """\n'
        "    quota = request.size\n" + "    quota -= 1\n" * 11 + "    return quota\n"
    )
    args = {"query": "How does apply_quota handle incoming byte quota and outgoing byte quota?"}
    lines = _served(args, _quota_places(source))["results"][0]["lines"]
    assert "12:     incoming byte quota: the size of a request." in lines
    assert "13:     outgoing byte quota: the size of a response." in lines


def test_an_explanation_visible_beside_a_matching_line_stays() -> None:
    source = (
        "def apply_quota(request):\n"
        '    """\n' + "    Examples.\n" * 24 + "    A zero quota means that\n"
        "    the account has no limit.\n"
        '    """\n'
        "    quota = request.quota\n"
        "    if not quota:\n"
        "        return None\n" + "    quota -= 1\n" * 9 + "    return quota\n"
    )
    args = {"query": "How does apply_quota treat a zero quota on a request?"}
    lines = _served(args, _quota_places(source))["results"][0]["lines"]
    assert "36:     A zero quota means that" in lines
    assert "37:     the account has no limit." in lines


def test_the_end_of_a_multiline_signature_can_carry_the_only_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "code_search_places_source_max_lines", 6)
    source = (
        "def apply_quota(request,\n"
        "                reset=False):\n"
        '    """Apply a limit."""\n'
        "    quota = request.quota\n"
        "    if reset:\n"
        "        quota = 1\n"
        "    quota -= request.count\n"
        "    return quota\n"
    )
    args = {"query": "How does apply_quota handle quota reset on a request?"}
    lines = _served(args, _quota_places(source))["results"][0]["lines"]
    assert "11:                 reset=False):" in lines


@pytest.mark.parametrize(
    ("signature", "question", "explicit"),
    [
        ("def send(value=0, *, mode=False):", "send(value=1, mode=True)", True),
        ("def send(value=0, *, mode=False):", "send(value=1)", False),
        ("def send(value=0):", "send(value=1) then send()", False),
        ("def send(value=0):", "send(make()) then send(value=1)", False),
        ("def send(value=0):", "How does send(value=1) differ from the default?", False),
        ("def send(value=0):", "send(value=)", False),
        ("def send(value=0):", 'send(name="value=1")', False),
        ("@cached\ndef send(value):", "send(value=1)", False),
    ],
)
def test_signatures_with_omitted_defaults_stay(
    signature: str, question: str, explicit: bool
) -> None:
    assert code_place_source._defaults_supplied(signature, question) is explicit


def test_a_short_block_can_replace_a_signature_only_when_the_default_is_supplied(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "code_search_places_source_max_lines", 6)
    source = (
        "def apply_quota(request, reset=False):\n"
        '    """Check the limit.\n' + "    Notes.\n" * 12 + '    """\n'
        "    quota = request.quota\n"
        "    if reset:\n"
        "        quota = 1\n"
        "    if quota:\n"
        "        return True\n"
        "    return False\n"
    )
    rows = _quota_places(source)
    implicit = _served({"query": "How does apply_quota reset the quota?"}, rows)["results"]
    explicit = _served(
        {"query": "How does apply_quota(request, reset=True) handle the quota?"}, rows
    )["results"]
    assert implicit[0]["lines"][0] == "10: def apply_quota(request, reset=False):"
    assert explicit[0]["lines"] == [
        f"{n}: {text}" for n, text in enumerate(source.splitlines()[-6:], 25)
    ]


def test_a_named_behavior_gets_source_within_the_cost_of_ordinary_places() -> None:
    source = "def apply_quota(request):\n    if request.quota <= 0:\n        return False\n    return True\n"
    rows = _quota_places(source, preface="Apply the quota to a request.\n")
    rows[1] = _unit("caller.py", "def submit(request):\n    return apply_quota(request)\n")
    rows[2] = _unit(
        "rate.py", "class Rate:\n    def apply_quota(request): ...\n", kind="class_skeleton"
    )
    rows[3] = _unit("reset.py", "def reset(request):\n    request.quota = 0\n")
    query = {"query": "How does apply_quota reject a request at its limit?"}
    ordinary = _served({**query, "token_budget": 0}, rows)["results"]
    places = _served(query, rows)["results"]
    assert "body" not in ordinary[0]
    assert places[0]["body"] == source and "lines" not in places[0]
    assert [s["path"] for s in places] == [s["path"] for s in ordinary]
    assert estimate_json_tokens(places) <= estimate_json_tokens(ordinary)
    assert "11: return apply_quota(request)" in places[1]["lines"]
    assert all("lines" not in place for place in places[2:])


def test_a_question_about_two_options_gets_both_guards_and_their_actions() -> None:
    rows = _quota_places(
        "def apply_quota(request):\n"
        "    if 'strict' in request:\n"
        "        validate(request)\n"
        + "    record_event()\n"
        * 30
        + "    if 'cached' in request:\n"
        "        reuse(request)\n"
    )
    query = {"query": "Does apply_quota honor 'strict' and 'cached' for this request?"}
    places = _served(query, rows)["results"]
    lines = places[0]["lines"]
    assert "11:     if 'strict' in request:" in lines
    assert "12:         validate(request)" in lines
    assert "43:     if 'cached' in request:" in lines
    assert "44:         reuse(request)" in lines
    assert estimate_json_tokens(places) <= estimate_json_tokens(
        _served({**query, "token_budget": 0}, rows)["results"]
    )


def test_the_written_owner_can_pick_a_later_definition_without_moving_it() -> None:
    rows = _quota_places("def apply_quota(request):\n    return False\n")
    source = "def apply_quota(request):\n    return request.quota > 0\n"
    rows[0]["symbol"] = "rate::Fallback::apply_quota"
    rows[1] = _unit("account.py", source, symbol="users::Account::apply_quota")
    query = {"query": "When does Account.apply_quota accept a request?"}
    places = _served(query, rows)["results"]
    assert [s["path"] for s in places] == [s["path"] for s in rows]
    assert "body" not in places[0]
    assert "lines" not in places[0]
    assert places[1]["body"] == source
    # Removing the owner makes the two definitions ambiguous again.
    query = {"query": "When does apply_quota accept a request?"}
    assert _served(query, rows)["results"] == _served({**query, "token_budget": 0}, rows)["results"]


def test_a_different_owner_cannot_take_the_space_for_the_named_class() -> None:
    rows = _quota_places("def apply_quota(self, request):\n    return request.quota > 0\n")
    rows[0]["symbol"] = "rate::Fallback::apply_quota"
    rows[1] = _unit(
        "account.py",
        "class Account:\n    def apply_quota(self, request): ...\n",
        kind="class_skeleton",
        symbol="users::Account",
    )
    query = {"query": "When does Account.apply_quota accept a request?"}
    assert _served(query, rows)["results"] == _served({**query, "token_budget": 0}, rows)["results"]


@pytest.mark.parametrize(
    "question",
    [
        "Which functions call apply_quota?",
        "When is apply_quota called?",
        "Which clients use apply_quota?",
        "Here is an example. When is Rate.apply_quota() called?",
        "Who references apply_quota? What happens when the request is blocked?",
        "Which functions are calling apply_quota?",
        "When is apply_quota being called?",
        "List all callers of apply_quota. What does it return?",
    ],
)
def test_a_caller_question_keeps_the_calls(question: str) -> None:
    rows = _quota_places(
        "def apply_quota(request):\n" + "    record(request)\n" * 7 + "    return True\n"
    )
    for i in range(1, len(rows)):
        rows[i] = _unit(
            f"{i}.py",
            f"def submit_{i}(request):\n    return apply_quota(request)\n",
            symbol=f"m::submit_{i}",
        )
    places = _served({"query": question}, rows)["results"]
    assert all("11: return apply_quota(request)" in row["lines"] for row in places[1:])


def test_a_call_in_the_setup_does_not_ask_for_callers() -> None:
    source = "def apply_quota(request):\n    return request.quota > 0\n"
    rows = _quota_places(source)
    query = {"query": "My client calls apply_quota(request). What does it return for quota zero?"}
    assert _served(query, rows)["results"][0]["body"] == source


def _message_places() -> list[dict[str, Any]]:
    notes = "# The next message from the queue can contain a value or an exception.\n" * 2
    method = "async def message(self):\n    data = await self.read()\n    return decode(data)\n"
    helper = (
        "async def read(self):\n    data = await self.queue.get()\n"
        "    if isinstance(data, Exception):\n        raise data\n    return data\n"
    )
    return [
        _unit("guide.py", notes),
        _unit("queue.py", method, symbol="queue::Queue::message"),
        _unit("client.py", notes),
        _unit("queue.py", helper, 42, symbol="queue::Queue::read", unit_id="read"),
        _unit("event.py", notes),
    ]


def test_a_test_scenario_can_show_a_named_call_and_its_short_helper() -> None:
    rows = _message_places()
    query = {"query": "In a test I await Queue.message(). What if the next value is an exception?"}
    ordinary = _served({**query, "token_budget": 0}, rows)["results"]
    places = _served(query, rows)["results"]
    assert [p["path"] for p in places] == [r["path"] for r in rows]
    assert [p["body"] for p in places if "body" in p] == [rows[1]["body"], rows[3]["body"]]
    assert estimate_json_tokens(places) <= estimate_json_tokens(ordinary)


def test_test_setup_retains_the_test_that_calls_the_named_method() -> None:
    rows = _message_places()
    rows[0] = _unit("socket.test.ts", "function testNext() { return socket.message(); }\n")
    source = "message() {\n  return this.queue.shift();\n}\n"
    rows[1] = _unit("socket.ts", source, symbol="socket::Socket::message")
    query = {"query": "My test calls Socket.message(). Which value does it return from the queue?"}
    places = _served(query, rows)["results"]
    assert "socket.message()" in places[0]["lines"][0]
    assert places[1]["body"] == source


def test_test_setup_can_set_a_named_argument_and_describe_several_steps() -> None:
    rows = _message_places()
    question = (
        "My test calls Queue.message(path='/tmp'). The next item is an exception. "
        "What happens when the queue receives it?"
    )
    places = _served({"query": question}, rows)["results"]
    assert places[1]["body"] == rows[1]["body"]


@pytest.mark.parametrize(
    "query",
    [
        "My test calls Queue.message(). Which tests cover the exception?",
        "My test calls Queue.message(). Which callers handle the exception?",
        "My test calls Queue.message(). Where is the method defined?",
        "My test calls Queue.message(). How can I test the returned value?",
        "My test calls Queue.message(). What does Queue.read return?",
        "My test calls Other.message(). What is the next value?",
        "My test calls message(). What is the next value?",
        "Find the test that calls Queue.message(). What does it assert?",
        "My test calls Queue.message(). Show the tests. What does it return?",
        "In my test I call Queue.message(). Find callers. What does it return?",
        "In my test I call Queue.message(). Show its docs. What does it return?",
        "My test calls Queue.message() in tests/socket.py. What does it return?",
        "The test suite is flaky. I call Queue.message(). What is the next value?",
        "Our test calls Queue.message() and Server.notify(). What value do I get?",
        "In our test I call Queue.message(). Which call sites handle the exception?",
        "I'm writing a test for Queue.message(). What does it return?",
        "My test calls Queue.message(). Which functions call it?",
        "My test calls Queue.message(). What other code calls this method?",
        "My test calls Queue.message(). When is it invoked?",
        "My test calls Queue.message(). List call sites. What does it return?",
        "In test.py I call Queue.message(). What error does my assertion expect?",
        "In test.py I call Queue.message(). What is the next value?",
        "My test calls Queue.message(). What error does my assertion expect?",
        "My test calls Queue.message(), then close(). What result does the second call return?",
    ],
)
def test_a_request_for_tests_or_another_method_keeps_ordinary_matches(query: str) -> None:
    rows = _message_places()
    ordinary = _served({"query": query, "token_budget": 0}, rows)["results"]
    assert _served({"query": query}, rows)["results"] == ordinary


@pytest.mark.parametrize(
    "other",
    ["Queue.close()", "Queue.close", "close()", ".close()", "`.close()`", "Other.message()"],
)
def test_a_competing_method_can_be_absent_from_the_results(other: str) -> None:
    rows = _message_places()
    rows[0] = _unit(
        "test_queue.py",
        "async def test_close(self):\n    result = await self.queue.close()\n    assert result == 'closed'\n",
        symbol="test_queue::TestQueue::test_close",
    )
    query = f"My test calls Queue.message(). What result does {other} return?"
    ordinary = _served({"query": query, "token_budget": 0}, rows)["results"]
    assert _served({"query": query}, rows)["results"] == ordinary


@pytest.mark.parametrize(
    "reason",
    [
        "different owner",
        "ambiguous",
        "elided",
        "not a call",
        "discarded result",
        "different source",
    ],
)
def test_only_an_unambiguous_short_helper_can_gain_a_body(reason: str) -> None:
    rows = _message_places()
    if reason == "different owner":
        rows[3]["symbol"] = "queue::Other::read"
    if reason == "ambiguous":
        rows[4] = {**rows[3], "symbol": "queue::Queue::read#2", "unit_id": "again"}
    if reason == "elided":
        rows[3]["elided"] = True
    if reason == "not a call":
        rows[1]["body"] = rows[1]["body"].replace("await self.read()", "'self.read()'")
    if reason == "discarded result":
        rows[1]["body"] = rows[1]["body"].replace("decode(data)", "None")
    if reason == "different source":
        rows[3]["body"] = rows[3]["body"].replace("def read(", "def poll(")
    query = {"query": "In my test I await Queue.message(). What if the next value is an exception?"}
    places = _served(query, rows)["results"]
    assert places[1]["body"] == rows[1]["body"]
    assert "body" not in places[3]


@pytest.mark.parametrize("call", ["allowed", "self.allowed"])
def test_a_wrapper_cannot_displace_the_answer_from_its_helper(call: str) -> None:
    rows = [
        _unit(
            "rate.py",
            f"def apply_quota(request):\n    return {call}(request)\n",
            symbol="rate::apply_quota",
        ),
        _unit(
            "check.py",
            "def allowed(request):\n    return request.quota > 0 and not request.suspended\n",
            symbol="check::allowed",
        ),
    ]
    query = {"query": "How does apply_quota decide whether to accept a suspended request?"}
    places = _served(query, rows)["results"]
    assert "11: return request.quota > 0 and not request.suspended" in places[1]["lines"]
    assert estimate_json_tokens(places) <= estimate_json_tokens(
        _served({**query, "token_budget": 0}, rows)["results"]
    )


def test_a_generic_call_keeps_its_helpers_matches() -> None:
    rows = [
        _unit(
            "rate.ts",
            "function applyQuota(request: Request) {\n    return allowed<Request>(request);\n}\n",
            symbol="rate::applyQuota",
        ),
        _unit(
            "check.ts",
            "function allowed<T extends Request>(request: T) {\n"
            "    return request.quota > 0 && !request.suspended;\n}\n",
            symbol="check::allowed",
        ),
    ]
    query = {"query": "How does applyQuota decide whether to accept a suspended request?"}
    places = _served(query, rows)["results"]
    assert "11: return request.quota > 0 && !request.suspended;" in places[1]["lines"]


def test_an_override_keeps_the_matching_lines_of_a_same_named_helper() -> None:
    rows = [
        _unit(
            "rate.py",
            "    def apply_quota(self, request):\n        return super().apply_quota(request)\n",
            start=5,
            symbol="rate::Account::apply_quota",
        ),
        _unit(
            "rate.py",
            "    def apply_quota(self, request):\n"
            "        return request.quota > 0 and not request.suspended\n",
            start=2,
            symbol="rate::BaseAccount::apply_quota",
        ),
    ]
    query = {"query": "How does Account.apply_quota decide whether to accept a suspended request?"}
    places = _served(query, rows)["results"]
    assert "3: return request.quota > 0 and not request.suspended" in places[1]["lines"]


def test_a_clipped_match_keeps_its_indentation_inside_a_branch() -> None:
    long_line = "        return reject(request, 'at its limit' + '" + "x" * 130 + "')"
    rows = _quota_places(
        "def apply_quota(request):\n    if request.quota <= 0:\n"
        + long_line
        + "\n    return True\n"
        + "    record_event()\n" * 36
    )
    query = {"query": "How does apply_quota reject a request at its limit?"}
    lines = _served(query, rows)["results"][0]["lines"]
    assert "12: " + long_line[:120] in lines
    assert "13:     return True" in lines


@pytest.mark.parametrize(
    "setup,literal",
    [
        ("", "'/static/logo.png'"),
        ("", '"rules.py"'),
        ("I changed the download folder. ", "'config.json'"),
    ],
)
def test_a_quoted_path_can_supply_an_input_to_a_method(setup: str, literal: str) -> None:
    rows = _quota_places(
        "def apply_quota(self, path):\n    if not path:\n        return False\n    return True\n"
    )
    rows[0]["symbol"] = "rate::Bucket::apply_quota"
    query = f"{setup}What does Bucket.apply_quota({literal}) return when the quota is empty?"
    old = _served({"query": query, "token_budget": 0}, rows)["results"]
    new = _served({"query": query}, rows)["results"]
    assert new[0]["body"] == rows[0]["body"] and "body" not in old[0]
    assert estimate_json_tokens(new) <= estimate_json_tokens(old)


@pytest.mark.parametrize(
    "query",
    [
        "What does Bucket.apply_quota('a.csv') return if the file is missing?",
        "My test calls Bucket.apply_quota('a.csv'). What does it return when the quota is empty?",
    ],
)
def test_an_input_without_file_intent_keeps_the_method_body(query: str) -> None:
    rows = _quota_places("def apply_quota(self, path):\n    return bool(path)\n")
    rows[0]["symbol"] = "rate::Bucket::apply_quota"
    assert _served({"query": query}, rows)["results"][0]["body"] == rows[0]["body"]


@pytest.mark.parametrize(
    "query",
    [
        "Where does Bucket.apply_quota('notes.txt') read its quota?",
        "Which file handles Bucket.apply_quota('/dir/a.txt')?",
        "Which functions call Bucket.apply_quota('notes.txt')?",
        "How does Bucket.apply_quota('notes.txt') handle the quota in quota.py?",
        "What does Bucket.apply_quota(path) return for a quota in 'rules.py'?",
        "Which tests cover Bucket.apply_quota('notes.txt') and its quota?",
        "I call Bucket.apply_quota('rules.py'). What does reset() return?",
        "I call Bucket.apply_quota('rules.py'). What does Bucket.reset return?",
        "I call Bucket.apply_quota('rules.py'). List call sites. What does it return?",
        "Which directory contains the config passed into Bucket.apply_quota('config.json')?",
        "What is the location of the config passed to Bucket.apply_quota('config.json')?",
        "List the folders for Bucket.apply_quota('config.json'). What does it return?",
        "What is the filename of the module that implements Bucket.apply_quota('config.json')?",
        "What is the pathname of the module implementing Bucket.apply_quota('config.json')?",
        "Which module contains the implementation of Bucket.apply_quota('config.json')?",
        "How do I get the filename of the module for Bucket.apply_quota('config.json')?",
        "apply_quota = Cache.load('config.json'). What does it return if there is no quota?",
        "I set apply_quota=False. What does Cache.load('config.json') return for this request?",
    ],
)
def test_a_file_request_keeps_ordinary_places_even_with_a_literal_argument(query: str) -> None:
    rows = _quota_places("def apply_quota(self, path):\n    return bool(path)\n")
    rows[0]["symbol"] = "rate::Bucket::apply_quota"
    assert (
        _served({"query": query}, rows)["results"]
        == _served({"query": query, "token_budget": 0}, rows)["results"]
    )


@pytest.mark.parametrize("receiver", ["self", "this", "cls"])
def test_a_literal_argument_cannot_supply_a_missing_owner(receiver: str) -> None:
    rows = _quota_places("def go(self, path):\n    return bool(path)\n")
    rows[0]["symbol"] = "rate::Other::go"
    query = f'What does {receiver}.go("Other.go") return when the quota is empty?'
    assert (
        _served({"query": query}, rows)["results"]
        == _served({"query": query, "token_budget": 0}, rows)["results"]
    )


_ARGUMENT_QUERY = (
    "What happens if I set _enabled to false in apply_quota when _policy is present? "
    "How does the request get the default quota?"
)


def _quota_guard(guard: str) -> list[dict[str, Any]]:
    return _quota_places(
        "def apply_quota(_enabled=None, _policy=None):\n"
        "    if _enabled is None:\n"
        "        _enabled = _policy is not None\n"
        + "    recalculate()\n" * 31
        + guard
        + "    return result\n"
    )


_QUOTA_ERROR = '    if _policy is not None and not _enabled:\n        raise ValueError("policy")\n'


def test_a_default_and_the_later_guard_on_its_inputs_share_the_excerpt() -> None:
    rows = _quota_guard(_QUOTA_ERROR)
    args = {"query": _ARGUMENT_QUERY}
    ordinary = _served({**args, "token_budget": 0}, rows)["results"]
    places = _served(args, rows)["results"]
    lines = places[0]["lines"]
    assert "11:     if _enabled is None:" in lines
    assert "12:         _enabled = _policy is not None" in lines
    assert "44:     if _policy is not None and not _enabled:" in lines
    assert '45:         raise ValueError("policy")' in lines
    assert estimate_json_tokens(places) <= estimate_json_tokens(ordinary)


@pytest.mark.parametrize(
    "guard",
    [
        _QUOTA_ERROR.replace("_policy", "_other"),
        _QUOTA_ERROR.replace("_policy is not None", "any(_policy for _policy in options)"),
        _QUOTA_ERROR.replace("_policy is not None", "(lambda _policy: _policy)(other)"),
        _QUOTA_ERROR.replace("ValueError(", "ValueError(\n            "),
        _QUOTA_ERROR.replace('ValueError("policy")', 'ValueError("' + "policy" * 40 + '")'),
        _QUOTA_ERROR + _QUOTA_ERROR,
        '    """\n' + _QUOTA_ERROR + '    """\n',
    ],
)
def test_a_partial_ambiguous_or_unrelated_guard_cannot_take_the_window(guard: str) -> None:
    lines = _served({"query": _ARGUMENT_QUERY}, _quota_guard(guard))["results"][0]["lines"]
    assert "12:         _enabled = _policy is not None" in lines
    assert all("raise " not in s for s in lines)


def test_a_tight_line_limit_keeps_the_ordinary_window(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "code_search_places_source_max_lines", 3)
    lines = _served({"query": _ARGUMENT_QUERY}, _quota_guard(_QUOTA_ERROR))["results"][0]["lines"]
    assert len(lines) <= 3
    assert all("raise " not in s and not s.startswith("44:") for s in lines)


def test_an_inner_default_cannot_claim_the_outer_functions_guard() -> None:
    rows = _quota_places(
        "def apply_quota(_enabled=None, _policy=None):\n"
        "    def retry(_enabled=None, _policy=None):\n"
        "        if _enabled is None:\n"
        "            _enabled = _policy is not None\n"
        + "    recalculate()\n" * 31
        + _QUOTA_ERROR
        + "    return result\n"
    )
    lines = _served({"query": _ARGUMENT_QUERY}, rows)["results"][0]["lines"]
    assert "13:             _enabled = _policy is not None" in lines
    assert all("raise " not in s for s in lines)


_STATE = (
    "I use Buffer.store('conf/input.json') before the request. "
    "If the source is empty, what will size() show after the call? "
    "If it fails, what will the buffer label be?"
)


def _class_pair() -> list[dict[str, Any]]:
    signature = "    def store(self, source):\n"
    return [
        _unit(
            "cache.py",
            "class Buffer:\n" + signature + "    # … body elided (indexed as its own chunk) …\n",
            symbol="cache::Buffer",
            kind="class_skeleton",
            end_line=28,
        ),
        _unit(
            "cache.py",
            signature + "        self.label = source\n        return self.write(source)\n",
            start=26,
            symbol="cache::Buffer::store",
            unit_id="store",
        ),
        _unit(
            "state.py",
            "class Message:\n    # The label before a request is stored in the message buffer.\n"
            "    # Store a new buffer label on the next request.\n",
            symbol="state::Message",
            kind="class_skeleton",
        ),
    ]


@pytest.mark.parametrize(
    "query",
    [
        _STATE,
        _STATE.replace("I use", "My upload helper calls").replace(
            "the buffer label be?", "the instance's label be when I catch the exception?"
        ),
    ],
)
def test_a_method_and_its_class_can_share_a_signature_when_asked_about_state(query: str) -> None:
    rows = _class_pair()
    old = _served({"query": query, "token_budget": 0}, rows)["results"]
    new = _served({"query": query}, rows)["results"]
    assert "body" not in old[1]
    assert new[0]["lines"] == ["class Buffer:"]
    assert new[1]["body"] == rows[1]["body"] and "lines" not in new[1]
    assert [p["symbol"] for p in new] == [p["symbol"] for p in old]
    assert estimate_json_tokens(new) <= estimate_json_tokens(old)


@pytest.mark.parametrize(
    "query",
    [
        _STATE.replace("Buffer.store", "Other.store"),
        _STATE.replace("Buffer.store", "self.store"),
        _STATE.replace("size()", "Other.size()"),
        _STATE.replace("size()", "other_missing.size()"),
        _STATE.replace("size()", "reset(42)"),
        _STATE.replace("after the call", "in isolation"),
        _STATE.replace("label", "capacity"),
        _STATE.replace("what will the buffer label be", "who calls the label setter"),
        "Where is Buffer.store('conf/input.json') declared? What will the buffer label be?",
        "Which file has Buffer.store('conf/input.json')? What will the buffer label be?",
        "I use Buffer.store('conf/input.json'). List call sites. What will the label be?",
        "I use Buffer.store('conf/input.json'). Which tests cover the label?",
        "I use Buffer.store('conf/input.json'). What will Message.label be?",
        "I use Buffer.store('conf/input.json'). What will Missing.label be?",
        "I use Buffer.store('conf/input.json'). What will Missing::label be?",
        "I use Buffer.store('conf/input.json'). What will Missing's label be?",
        "I use Buffer.store('conf/input.json'). What is the location of the label setter?",
        "I use Buffer.store('conf/input.json'). What will the module name for label be?",
        "I use Buffer.store('conf/input.json'). What is the label setter's filename?",
        "I use Buffer.store('conf/input.json'). What will reset do to the buffer label?",
        "I use Buffer.store('conf/input.json'). What does discard() do? What will the label be?",
        "I use Buffer.store('conf/input.json'). What does Message.reset return for the label?",
        "I use Buffer.store('conf/input.json'). If Buffer.reset fails, what will the label be?",
        "List the folders for Buffer.store('conf/input.json'). What will the buffer label be?",
        "I use Buffer.store('conf/input.json'). What is the filename of the module that sets the label?",
        _STATE.replace("the buffer label", "Message.label"),
        _STATE.replace("If it fails", "If Message.reset fails"),
        _STATE.replace("the buffer label", "the other object's label"),
        _STATE.replace("the buffer label be", "the label be on Message"),
        _STATE.replace("the buffer label be", "the label be for Missing"),
        _STATE.replace("the buffer label be", "the label be when Message fails"),
        _STATE.replace("I use", "List the functions that call"),
        _STATE.replace("I use", "Show the methods invoking"),
        _STATE.replace("I use", "List the folders for"),
    ],
)
def test_an_unrelated_target_cannot_borrow_the_class_outline(query: str) -> None:
    rows = _class_pair()
    assert (
        _served({"query": query}, rows)["results"]
        == _served({"query": query, "token_budget": 0}, rows)["results"]
    )


@pytest.mark.parametrize(
    "prefix", ["I need to know which functions call", "I want to know which functions call"]
)
def test_a_caller_request_before_a_state_question_keeps_the_call(prefix: str) -> None:
    query = _STATE.replace("I use", prefix)
    rows = _class_pair()[:2] + [
        _unit(
            "request.py",
            "def handle_request(source):\n    return Buffer.store('conf/input.json')\n",
            start=12,
            symbol="request::handle_request",
        )
    ]
    ordinary = _served({"query": query, "token_budget": 0}, rows)["results"]
    assert "13: return Buffer.store('conf/input.json')" in ordinary[2]["lines"]
    assert _served({"query": query}, rows)["results"] == ordinary


@pytest.mark.parametrize("symbol", ["s::store", "s::n", "s::n#2"])
def test_an_unqualified_observer_keeps_its_return_statement(symbol: str) -> None:
    name = symbol.split("::")[-1].split("#")[0]
    query = _STATE.replace("size()", f"{name}()")
    rows = _class_pair()[:2] + [
        _unit(
            "status.py",
            f"def {name}():\n    return len(source) if source else 0\n",
            symbol=symbol,
        )
    ]
    ordinary = _served({"query": query, "token_budget": 0}, rows)["results"]
    assert any("return" in line for line in ordinary[2]["lines"])
    assert _served({"query": query}, rows)["results"] == ordinary


@pytest.mark.parametrize(
    "case",
    [
        "path",
        "owner",
        "range",
        "duplicate",
        "observer on page",
        "numbered observer",
        "short first chunk",
        "declaration",
        "incomplete",
        "nested assignment",
        "line cap",
        "no room",
    ],
)
def test_uncertain_class_or_state_keeps_both_locations_unchanged(
    case: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows = _class_pair()
    if case == "path":
        rows[0]["path"] = "other.py"
    elif case == "owner":
        rows[0]["symbol"] = "testing::Buffer"
    elif case == "range":
        rows[0]["end_line"] = 23
    elif case == "duplicate":
        rows.append({**rows[1], "unit_id": "other", "symbol": "cache::Buffer::store#2"})
    elif case in {"observer on page", "numbered observer"}:
        symbol = "s::size" if case == "observer on page" else "s::size#2"
        rows.append(_unit("status.py", "def size():\n    return len(source)\n", symbol=symbol))
    elif case == "short first chunk":
        rows[0]["end_line"] = 35
    elif case == "declaration":
        rows[0]["body"] = rows[0]["body"].replace("source", "request")
    elif case == "incomplete":
        rows[1]["elided"] = True
    elif case == "nested assignment":
        rows[1]["body"] = rows[1]["body"].replace(
            "self.label = source", "def helper(): self.label = source"
        )
    elif case == "line cap":
        monkeypatch.setattr(settings, "code_search_places_source_max_lines", 2)
    else:
        rows[1]["body"] += "        self.write(12345)\n" * 20
        rows[1]["end_line"] += 20
        rows[0]["end_line"] += 20
    ordinary = _served({"query": _STATE, "token_budget": 0}, rows)["results"]
    assert _served({"query": _STATE}, rows)["results"] == ordinary


@pytest.mark.parametrize("writer", ["Writer", "Writer#2"])
def test_a_generic_helper_keeps_its_class_matches(writer: str) -> None:
    rows = _class_pair()
    rows[1]["body"] = rows[1]["body"].replace("self.write(source)", "Writer[str](source)")
    rows[2]["body"] = rows[2]["body"].replace("Message", "Writer")
    rows[2]["symbol"] = f"state::{writer}"
    ordinary = _served({"query": _STATE, "token_budget": 0}, rows)["results"]
    places = _served({"query": _STATE}, rows)["results"]
    assert places[2]["lines"] == ordinary[2]["lines"]


def test_a_statement_in_a_docstring_cannot_center_the_excerpt() -> None:
    rows = _quota_places(
        "def apply_quota(request):\n"
        '    """Examples\n'
        "    if request.quota <= 0: reject(request)\n" + "    More notes.\n" * 32 + '    """\n'
        "    if request.quota:\n"
        "        return True\n"
        "    return False\n"
    )
    query = {"query": "How does apply_quota reject a request at its limit?"}
    lines = _served(query, rows)["results"][0]["lines"]
    assert "46:     if request.quota:" in lines
    assert "48:     return False" in lines
    assert "47:         return True" in lines


def test_a_named_window_keeps_source_matches_and_the_code_under_a_separate_comment() -> None:
    rows = _quota_places(
        "def apply_quota(request):\n"
        "    request.quota = load_quota(request)\n"
        + "    record_event()\n"
        * 30
        + "    # Reject a request at the limit\n"
        "    if blocked:\n"
        "        return False\n"
    )
    query = {"query": "How does apply_quota reject a request at its limit?"}
    ordinary = _served({**query, "token_budget": 0}, rows)["results"]
    places = _served(query, rows)["results"]
    assert estimate_json_tokens(places) <= estimate_json_tokens(ordinary)
    lines = places[0]["lines"]
    assert "11:     request.quota = load_quota(request)" in lines
    assert lines[-3:] == [
        "42:     # Reject a request at the limit",
        "43:     if blocked:",
        "44:         return False",
    ]
    numbers = [int(line.partition(":")[0]) for line in lines]
    assert numbers == sorted(set(numbers))
    assert 3 < len(lines) <= 14


@pytest.mark.parametrize(
    ("options", "peer"),
    [
        ({"query": "Where is apply_quota defined?"}, {}),
        ({"query": "Which files have references to apply_quota?"}, {}),
        ({"query": "Does the module declare apply_quota?"}, {}),
        ({"query": "How does apply_quota call check_limit?"}, {"symbol": "local::check_limit"}),
        ({}, {"symbol": "another::apply_quota"}),
        ({}, {"namespace": "code-b"}),
        ({"cursor": "page"}, {}),
        ({"bodies": "none"}, {}),
    ],
)
def test_focusing_a_named_function_requires_one_clear_target(
    options: dict[str, Any], peer: dict[str, str]
) -> None:
    rows = _quota_places("def apply_quota(request):\n    return request.quota > 0\n")
    rows[1].update(peer)
    args = {"query": "How does apply_quota reject a request at its limit?", **options}
    places = _served(args, rows)["results"]
    assert all("body" not in place for place in places)
    assert all(len(place.get("lines", [])) <= 2 for place in places)


@pytest.mark.parametrize(
    "partial",
    [
        {"granularity": "window"},
        {"elided": True},
        {"body": "# … continued here\ndef apply_quota(request):\n    return request.limit\n"},
    ],
)
def test_a_partial_chunk_cannot_replace_other_places_matches(partial: dict[str, Any]) -> None:
    rows = _quota_places("def apply_quota(request):\n    return request.limit\n")
    rows[0].update(partial)
    query = {"query": "How does apply_quota use the request limit?"}
    assert _served(query, rows)["results"] == _served({**query, "token_budget": 0}, rows)["results"]


def test_a_named_window_respects_the_source_limit_and_the_call_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = _quota_places(
        "def apply_quota(request):\n    if request.quota:\n        return True\n    return False\n"
    )
    query = {"query": "How does apply_quota reject a request at its limit?"}
    for cap in (0, 1, 2, 3, 30):
        monkeypatch.setattr(settings, "code_search_places_source_max_lines", cap)
        for budget in (250, 340, 600):
            places = _served({**query, "token_budget": budget}, rows)["results"]
            assert estimate_json_tokens(places) <= budget
            assert len(places[0].get("lines", [])) <= max(2, cap)
            assert len(places[0].get("body", "").splitlines()) <= cap


def test_a_short_body_keeps_priority_over_optional_matching_lines() -> None:
    rows = [
        _unit("account.py", "quota=1\n", score=0.08),
        _unit("limit.py", "def limit():\n    return 42\n"),
    ]
    query = {"query": "quota limit"}
    expected = _served({**query, "token_budget": 0}, rows)["results"]
    del expected[1]["lines"]
    # Numbering this one line costs more than keeping the whole definition.
    budget = estimate_json_tokens(expected)
    assert _served({**query, "token_budget": budget}, rows)["results"] == expected


def test_a_short_body_must_fit_beside_the_other_places() -> None:
    query = {"query": "quota limit"}
    line = "    check_quota(account, period, limit, previous_balance, pending_transfers, now)\n"
    body = "def check_account():\n" + line * 20
    rows = [
        _unit("account.py", body, score=0.08),
        _unit("limit.py", "def limit():\n    return 42\n"),
    ]
    full = _served({**query, "token_budget": 0}, rows)["results"]
    assert full[0]["body"] == body
    assert full[1]["lines"] == ["10: def limit():"]
    cost = estimate_json_tokens(full)
    assert _served({**query, "token_budget": cost}, rows)["results"] == full
    with_body = [full[0], {k: v for k, v in full[1].items() if k != "lines"}]
    required = estimate_json_tokens(with_body)
    for budget in (cost - 1, required):
        assert _served({**query, "token_budget": budget}, rows)["results"] == with_body
    for budget in (required - 1, estimate_json_tokens(full[:1]), 200):
        places = _served({**query, "token_budget": budget}, rows)["results"]
        assert [p["path"] for p in places] == ["account.py", "limit.py"]
        assert "body" not in places[0]
        assert places[0]["lines"] == [f"{i}: {line.strip()}" for i in (11, 12)]
        assert places[1] == full[1]
        assert estimate_json_tokens(places) <= budget


def test_a_single_short_body_with_long_lines_respects_the_default_places_budget() -> None:
    body = "def quota():\n    return " + repr("x" * 3000) + "\n"
    rows = [_unit("quota.py", body)]
    places = _served({"query": "quota"}, rows)["results"]
    assert places[0]["lines"] == ["10: def quota():"]
    assert estimate_json_tokens(places) <= settings.code_search_places_token_budget
    pointer = [{k: v for k, v in places[0].items() if k != "lines"}]
    tight = {"query": "quota", "token_budget": estimate_json_tokens(pointer)}
    assert _served(tight, rows)["results"] == pointer
    assert _served({"query": "quota", "bodies": "auto"}, rows)["results"][0]["body"] == body


def test_a_pasted_issue_matches_lines_by_its_longest_words() -> None:
    issue = " ".join(f"word{i}" for i in range(500)) + " delete_cached_value"
    row = _unit("base.py", SAVE)
    out = lean_code("code.search", _reply([row, _unit("b.py", "x = 1\n")]), {"query": issue})
    assert out["results"][0]["lines"] == ["13: field.delete_cached_value(self)"]


def test_a_paging_call_keeps_its_cursor_and_a_stale_index_every_staleness_field() -> None:
    stale = {**FRESH, "stale": True, "status": "stale", "lag_commits": 23}
    out = lean_code(
        "code.search",
        {**_reply(_two()), "as_of": stale, "abstain": True, "matched_files": 3},
        {"query": "clear", "cursor": "c" * 274},
    )
    assert out["next_cursor"] == "c" * 274
    assert out["as_of"]["stale"] is True and out["as_of"]["lag_commits"] == 23
    assert out["as_of"]["branch"] == "main"
    assert out["abstain"] is True and out["matched_files"] == 3


def test_a_paging_call_keeps_every_place_of_the_page_its_cursor_continues_after() -> None:
    line = "    quota_usage = quota_usage_limit(account, period)  # the quota a period allows\n"
    rows = [_unit(f"dir/module_{i}.py", "def quota_usage():\n" + line * 3) for i in range(25)]
    query = {"query": "quota usage limit of an account", "top_k": 25}
    first = lean_code("code.search", {**_reply(rows), "has_more": False}, query)
    assert len(first["results"]) < 25 and first["has_more"] is True
    paged = lean_code(
        "code.search", {**_reply(rows), "has_more": False}, {**query, "cursor": "c" * 274}
    )
    assert [place["path"] for place in paged["results"]] == [row["path"] for row in rows]
    assert not any("lines" in place for place in paged["results"]), "lines still leave"
    assert "has_more" not in paged and paged["next_cursor"] == "c" * 274


def test_a_budget_the_call_names_bounds_the_lessons_after_the_places(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The op answers a places call with no budget of its own, so the reply shaping gives
    the lessons what the places leave of a budget the call names, the best-ranked first, and
    counts the rest in `lessons_left_out`; the places' default budget bounds the places
    alone."""
    lessons = [{"path": "base.py", "memory_key": f"m{i}", "excerpt": "z" * 400} for i in range(4)]
    answer = {**_reply(_two()), "lessons": lessons, "lessons_left_out": 1}
    query = {"query": "clear the cached relationship"}
    noted: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(
        request_work, "note_reply_carried", lambda op, kept: noted.append((op, kept))
    )
    call = _validated_input(1, OPERATIONS_BY_NAME["code.search"], {**query, "token_budget": 9}, "r")
    assert isinstance(call, CodeSearchInput) and call.token_budget == 0

    whole = lr.mcp_op_result("code.search", answer, query, None)
    assert whole["lessons"] == lessons and whole["lessons_left_out"] == 1 and noted == []
    unnamed = lr.mcp_op_result("code.search", answer, {**query, "token_budget": None}, None)
    assert unnamed == whole and noted == []

    places = estimate_json_tokens(whole["results"])
    two = places + sum(estimate_json_tokens(lesson) for lesson in lessons[:2])
    some = lr.mcp_op_result("code.search", answer, {**query, "token_budget": two}, None)
    assert some["results"] == whole["results"]
    assert some["lessons"] == lessons[:2] and some["lessons_left_out"] == 3
    assert noted == [("code.search", {"lessons": (0, 2, 4)})]
    # The receipts follow what the cap left that the reply's fit then kept.
    assert _answer_kept({"lessons": (0, 1, 2)}, noted[0][1]) == {"lessons": (0, 1, 4)}

    spent = lr.mcp_op_result("code.search", answer, {**query, "token_budget": places}, None)
    assert "lessons" not in spent and spent["lessons_left_out"] == 5

    # A budget too small for the places too notes both lists at once.
    lr.mcp_op_result("code.search", answer, {**query, "token_budget": 1}, None)
    assert noted[-1] == ("code.search", {"results": (0, 1, 2), "lessons": (0, 0, 4)})
