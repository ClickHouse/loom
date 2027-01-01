"""Literal hits retain physical source coordinates through chunk presentation text."""

from __future__ import annotations

from types import SimpleNamespace
from typing import cast

import pytest

from server.code.api.models_grep import CodeGrepInput
from server.code.app.grep import _line_coverage_fields, _matching_lines
from server.code.app.grep_source import (
    collect_contexts,
    match_revisions,
    page_contexts,
    verify_complete_contexts,
)
from server.code.app.symbol.uses import _uses_lines
from server.code.domain import deadline
from server.code.domain.search_scope import SearchScope
from server.code.store.index import CodeRepo
from tests.unit.clock_fake import ManualClock


@pytest.mark.parametrize(
    "prefix", ["Documents current_app.\n", "# … continued from def current_app():\n"]
)
def test_grep_and_mentions_ignore_non_source_prefixes(prefix: str) -> None:
    body = 'def response():\n    """Use current_app."""\n    return current_app.response_class()\n'
    row = {
        "path": "helpers.py",
        "scope": "response",
        "kind": "function",
        "start_line": 10,
        "end_line": 12,
        "content": prefix + body,
    }
    spans = {("helpers.py", "response"): (10, 12)}
    actual, capped = _matching_lines([row], spans, CodeGrepInput(pattern="current_app"), None, 20)
    assert not capped
    expected = [(11, '"""Use current_app."""'), (12, "return current_app.response_class()")]
    assert [(hit["line"], hit["text"]) for hit in actual] == expected
    assert [
        (hit["line"], hit["text"]) for hit in _uses_lines([row], ["current_app"], spans)
    ] == expected


def test_unicode_string_separators_are_not_source_line_boundaries() -> None:
    row = {
        "path": "m.py",
        "scope": "f",
        "kind": "function",
        "start_line": 1,
        "end_line": 3,
        "content": 'def f():\n    text = "before\u2028after"\n    return target()\n',
    }
    matches, _ = _matching_lines([row], {}, CodeGrepInput(pattern="target"), None, 20)
    assert [(hit["line"], hit["text"]) for hit in matches] == [(3, "return target()")]


def test_grep_context_unions_overlapping_windows_on_the_served_page() -> None:
    text = "def register():\n    after(target)\n    before(target)\n    return done\n"
    chunk = {
        "path": "cli.py",
        "scope": "register",
        "kind": "function",
        "start_line": 20,
        "end_line": 23,
        "content": "# Presentation prefix\n" + text,
        "indexed_commit": "a" * 40,
    }
    request = CodeGrepInput(pattern="target", context_lines=1)
    matches, _ = _matching_lines([chunk], {}, request, None, 20)
    pool = collect_contexts(
        [chunk],
        matches,
        request.context_lines,
        1000,
        match_commits={("cli.py", 21): "a" * 40, ("cli.py", 22): "a" * 40},
    )
    combined = page_contexts(pool, matches, request.context_lines)
    assert [hit["line"] for hit in matches] == [21, 22]
    assert combined["contexts"] == [
        {"path": "cli.py", "start_line": 20, "end_line": 23, "text": text}
    ]
    next_page = page_contexts(pool, matches[1:], request.context_lines)
    assert next_page["contexts"][0]["start_line"] == 21
    assert not combined["contexts_partial"]


@pytest.mark.parametrize(
    ("suffix_revision", "symbol_end", "symbol_revision"),
    [
        ("a" * 40, 9, "a" * 40),
        ("b" * 40, 9, "a" * 40),
        ("a" * 40, 13, "a" * 40),
        ("a" * 40, 9, "b" * 40),
    ],
)
async def test_grep_excerpt_uses_retained_lines_to_complete_a_short_definition(
    suffix_revision: str,
    symbol_end: int,
    symbol_revision: str,
) -> None:
    path, revision = "cli.py", "a" * 40
    preceding = "# Previous function\nbefore()\n\n"
    declaration = "def target():\n    first()\n    second()\n    third()\n"
    suffix = "    return done\n"
    chunks = [
        {
            "path": path,
            "start_line": 2,
            "end_line": 8,
            "content": preceding + declaration,
            "indexed_commit": revision,
            "scope": "target",
            "symbol_ids": ["target-id"],
        },
        {
            "path": path,
            "start_line": 9,
            "end_line": 9,
            "content": suffix,
            "indexed_commit": suffix_revision,
        },
    ]
    match = {"path": path, "line": 5, "scope": "target", "scope_start_line": 5, "scope_end_line": 9}
    commits = {(path, 5): revision}

    async def spans(org, ns, ids, *, source_only):
        assert (org, ns, ids, source_only) == ("org", "ns", ["target-id"], True)
        return [
            {
                "path": path,
                "qualified_name": "target",
                "start_line": 5,
                "end_line": symbol_end,
                "extent_commit": symbol_revision,
            }
        ]

    repo = cast(CodeRepo, SimpleNamespace(symbol_spans_by_ids=spans))
    proof = await verify_complete_contexts(repo, "org", "ns", chunks, [match], commits, 3, None)
    pool = collect_contexts(
        chunks, [match], 3, 1000, match_commits=commits, complete_contexts=proof
    )
    ordinary = {"path": path, "start_line": 2, "end_line": 8, "text": preceding + declaration}
    completed = {
        "path": path,
        "start_line": 3,
        "end_line": 9,
        "text": "before()\n\n" + declaration + suffix,
    }
    assert page_contexts(pool, [match], 3)["contexts"] == [ordinary]
    eligible = suffix_revision == symbol_revision == revision and symbol_end == 9
    assert page_contexts(pool, [match], 3, complete_contexts=proof) == {
        "contexts": [completed if eligible else ordinary],
        "contexts_partial": False,
    }


@pytest.mark.parametrize("verified", [True, False])
async def test_requested_grep_context_crosses_declaration_boundaries(
    monkeypatch: pytest.MonkeyPatch, verified: bool
) -> None:
    from server.code.app import grep, read

    revision = "a" * 40
    path = "tests/test_blueprints.py"
    source = "# previous test\n\ndef test_blueprint():\n    setup()\n    check()\n"
    chunk = {
        "path": path,
        "start_line": 3,
        "end_line": 4,
        "content": "def test_blueprint():\n    setup()\n",
        "indexed_commit": revision,
    }
    match = {"path": path, "line": 3}
    scan = grep._GrepLineScan([chunk], [match], {(path, 3): revision}, 1, False, "", "", "")
    calls = []

    async def paths(org, ns, wanted):
        assert (org, ns, wanted) == ("org", "ns", [path])
        return {
            path: {
                "indexed_commit": revision if verified else "b" * 40,
                "blob_sha": "blob",
                "chunk_count": 1,
                "lang": "python",
            }
        }

    async def present(_):
        return "verified-mirror"

    async def blob(git_dir, blob_path, commit, digest, *, max_bytes, batch=None):
        calls.append((git_dir, blob_path, commit, digest, max_bytes))
        raw = source.encode()
        return raw, len(raw)

    monkeypatch.setattr(read, "repo_for_namespace", lambda *_: SimpleNamespace(path_prefixes=()))
    monkeypatch.setattr(read, "present_dir", present)
    monkeypatch.setattr(read, "_verified_blob", blob)
    reply, _, _, _ = await grep._grep_page_context(
        cast(CodeRepo, SimpleNamespace(file_rows_for_paths=paths)),
        "org",
        "ns",
        CodeGrepInput(pattern="def test_blueprint", context_lines=3, include_body=False),
        scan,
        [match],
        None,
    )

    assert len(calls) == int(verified)
    assert reply["contexts_partial"] is not verified
    window = reply["contexts"][0]
    assert window["start_line"] == (1 if verified else 3)
    assert window["end_line"] == (5 if verified else 4)
    assert window["text"] == (source if verified else chunk["content"])


@pytest.mark.parametrize(
    "mode",
    [
        "complete",
        "moved",
        "mixed",
        "no revision",
        "no room",
        "missing",
        "marker",
        "multi",
        "multi marker",
        "scoped",
        "sql",
        "sql missing",
        "sql marker",
        "sql shifted",
        "literal note",
        "literal suffix",
    ],
)
async def test_grep_confirms_a_split_line_before_reporting_it(
    monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    from server.code.app import grep, read

    revision = "a" * 40
    path = "flags.yaml"
    source = "header\n  - flag: target" + "a" * 9012 + "\nuntouched\n"
    chunk = {
        "path": path,
        "kind": "other",
        "scope": "",
        "start_line": 2,
        "end_line": 2,
        "content": "  - flag: target" + "a" * 100 + " … … line continues\n",
        "indexed_commit": "" if mode == "no revision" else revision,
    }
    multi = mode.startswith("multi")
    if multi:
        source = "header\nflags:\n  - flag: target\nuntouched\n"
        chunk.update(end_line=3, content="flags:\n  - flag: target\n… continued at line 4\n")
    if mode.startswith("literal"):
        note = "… continued at line 3" if mode == "literal note" else "… line continues"
        chunk["content"] = f"target genuine note here {note}\n"
        source = f"header\n{chunk['content']}untouched\n"
    other = dict(chunk, indexed_commit="b" * 40) if mode == "mixed" else dict(chunk)
    if mode == "scoped":
        from server.code.domain.extract.chunker import _split_oversized

        path = "flags.py"
        source = "def flags():\n    s = 'target" + "a" * 9012 + "target'\n    return s\n"
        windows = _split_oversized(source, "def flags():", 1, 6000, leader="#")
        chunk, other = [
            dict(chunk, path=path, kind="function", scope="flags", symbol_ids=["id"], content=text)
            for text, start, end in windows
            if start == end == 2 and "target" in text
        ]
    if mode.startswith("sql"):
        from server.code.domain.extract.lang_sql import _split_lines

        path = "flags.sql"
        source = "-- header\nINSERT INTO flags VALUES ('target" + "a" * 7200 + "'),\n('b');\n"
        text, start, end = _split_lines(source.split("\n", 1)[1], 2, 6000)[0]
        chunk = dict(chunk, path=path, start_line=start, end_line=end, content=text)
        if mode == "sql shifted":
            from server.code.domain.extract.lang_sql import parse_sql, sql_units

            # SQL can count a separator inside a string as a line break.
            source = (
                "SELECT 'foo\u2028"
                + "x" * 5600
                + "',\n  'target"
                + "a" * 1500
                + "',\n  '"
                + "b" * 5100
                + "',\n  'last';\n"
            )
            units = sql_units(parse_sql(path, source.encode()), max_chars=6000)
            [piece] = [c for c in units.chunks if "target" in c.content]
            assert piece.start_line == 3 and "target" in source.split("\n")[1]
            chunk.update(
                start_line=piece.start_line, end_line=piece.end_line, content=piece.content
            )
        other = dict(chunk)
    calls = []

    async def spans(org, ns, ids):
        assert ids == ["id"]
        return [{"path": path, "symbol_id": "id", "start_line": 1, "end_line": 3}]

    async def paths(org, ns, wanted):
        assert (org, ns, wanted) == ("org", "ns", [path])
        return {
            path: {
                "indexed_commit": "b" * 40 if mode == "moved" else revision,
                "blob_sha": "blob",
                "chunk_count": 3,
                "lang": "config",
            }
        }

    async def present(_):
        return "mirror"

    async def blob(git_dir, blob_path, commit, digest, *, max_bytes, batch=None):
        calls.append((git_dir, blob_path, commit, digest, max_bytes))
        if mode in {"missing", "sql missing"}:
            return None, 0
        return source.encode(), len(source.encode())

    monkeypatch.setattr(read, "repo_for_namespace", lambda *_: SimpleNamespace(path_prefixes=()))
    monkeypatch.setattr(read, "present_dir", present)
    monkeypatch.setattr(read, "_verified_blob", blob)
    if mode == "no room":
        monkeypatch.setattr(grep, "_LINE_SCAN_MAX_CHARS", 250)
    pattern = "line continues" if mode == "marker" else "target"
    if mode == "multi marker":
        pattern = "continued at line 4"
    if mode == "sql marker":
        pattern = "continued at line 3"
    pool, matches, commits, _ = await grep._read_line_matches(
        cast(CodeRepo, SimpleNamespace(file_rows_for_paths=paths, symbol_spans_by_ids=spans)),
        "org",
        "ns",
        [chunk, other],
        CodeGrepInput(pattern=pattern, context_lines=0),
        None,
        10,
        None,
    )
    recoverable = (
        multi
        or mode.startswith(("sql", "literal"))
        or mode in {"complete", "marker", "missing", "scoped"}
    )
    if mode == "scoped":
        assert [(m["scope"], m["scope_start_line"], m["scope_end_line"]) for m in matches] == [
            ("flags", 1, 3)
        ]
    assert len(calls) == int(recoverable)
    if mode.startswith("literal") or mode in {"complete", "multi", "scoped", "sql"}:
        line = 3 if multi else 2
        assert [(m["path"], m["line"], m["text"]) for m in matches] == [
            (path, line, source.splitlines()[line - 1].strip()[:300])
        ]
        assert commits == {(path, line): revision}
    else:
        assert not matches
    if recoverable and not mode.endswith("missing") and mode != "sql shifted":
        assert len(pool) == 1 and pool[0]["content"] == "".join(
            source.splitlines(keepends=True)[1:-1]
        )
        assert not grep._line_coverage_fields(pool, None).get("partial")
    else:
        assert grep._line_coverage_fields(pool, None)["partial"]


@pytest.mark.parametrize("language", ["python", "sql"])
async def test_one_matching_first_fragment_keeps_its_enclosing_span(
    monkeypatch: pytest.MonkeyPatch, language: str
) -> None:
    from server.code.app import grep, grep_source
    from server.code.domain.extract.chunker import _split_oversized
    from server.code.domain.extract.lang_sql import _split_lines

    if language == "python":
        source = "def flags(value='" + "a" * 190 + "needle" + "b" * 7200 + "'):\n    return value\n"
        pieces = _split_oversized(source, source.splitlines()[0], 1, 6000, leader="#")
    else:
        source = "INSERT INTO flags VALUES ('needle" + "a" * 3800 + "'),\n('" + "b" * 3700 + "');\n"
        pieces = _split_lines(source, 1, 6000)
    [(text, start, end)] = [piece for piece in pieces if "needle" in piece[0]]
    assert start == end == 1
    path = "flags.py" if language == "python" else "flags.sql"
    chunk = {
        "path": path,
        "start_line": start,
        "end_line": end,
        "content": text,
        "scope": "flags",
        "symbol_ids": ["id"],
        "indexed_commit": "a" * 40,
        "kind": "function" if language == "python" else "other",
    }

    async def spans(org, ns, ids):
        assert ids == ["id"]
        return [{"path": path, "symbol_id": "id", "start_line": 1, "end_line": 2}]

    async def fill(repo, org, ns, ranges, **kwargs):
        from server.code.app.read import _fill_ranges

        _fill_ranges(source.encode(), ranges, len(source))

    monkeypatch.setattr(grep_source, "fill_verified_ranges", fill)
    _, hits, _, _ = await grep._read_line_matches(
        cast(CodeRepo, SimpleNamespace(symbol_spans_by_ids=spans)),
        "org",
        "ns",
        [chunk],
        CodeGrepInput(pattern="needle"),
        None,
        10,
        None,
    )
    assert [(hit["line"], hit["scope_start_line"], hit["scope_end_line"]) for hit in hits] == [
        (1, 1, 2)
    ]


async def test_split_decorator_belongs_to_the_enclosing_function(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.code.app import grep, grep_source, read
    from server.code.domain.extract.lang_python import parse_python
    from server.code.domain.extract.py_decorated_chunks import python_chunks

    source = ("@command('needle" + "a" * 7100 + "')\ndef flags():\n    return True\n").encode()
    path = "commands.py"
    parsed = parse_python(path, source)
    [symbol] = [s for s in parsed.symbols if s.kind == "function"]
    [piece] = [c for c in python_chunks(parsed, max_chars=6000) if "needle" in c.content]
    row = {
        "path": path,
        "start_line": piece.start_line,
        "end_line": piece.end_line,
        "content": piece.content,
        "scope": piece.scope,
        "symbol_ids": piece.symbol_ids,
        "indexed_commit": "a" * 40,
        "kind": piece.kind,
    }

    async def spans(org, ns, ids):
        return [
            {
                "path": path,
                "symbol_id": ids[0],
                "start_line": symbol.start_line,
                "end_line": symbol.end_line,
            }
        ]

    async def fill(repo, org, ns, ranges, **kwargs):
        read._fill_ranges(source, ranges, len(source))

    monkeypatch.setattr(grep_source, "fill_verified_ranges", fill)
    pool, hits, _, _ = await grep._read_line_matches(
        cast(CodeRepo, SimpleNamespace(symbol_spans_by_ids=spans)),
        "org",
        "ns",
        [row],
        CodeGrepInput(pattern="needle"),
        None,
        10,
        None,
    )
    assert not grep._line_coverage_fields(pool, None).get("partial")
    assert [(hit["line"], hit["scope_start_line"], hit["scope_end_line"]) for hit in hits] == [
        (1, 1, 3)
    ]


@pytest.mark.parametrize("expired", [True, False])
async def test_split_unit_lookup_keeps_other_results_at_the_deadline(
    monkeypatch: pytest.MonkeyPatch, expired: bool
) -> None:
    import asyncio

    from server.code.app import grep

    # A pause before the lookup must leave the live case time to start the read.
    clock = ManualClock(t=10)
    monkeypatch.setattr(deadline, "time", SimpleNamespace(monotonic=clock.monotonic))
    budget = deadline.Budget(100, started=clock.t)
    if expired:
        clock.advance(1)
    looked_up = []

    async def spans(org, ns, ids):
        looked_up.extend(ids)
        clock.advance(1)  # The read spends the budget before split-line recovery.
        await asyncio.sleep(1)
        raise AssertionError("lookup outlived the budget")

    chunk = {
        "path": "commands.py",
        "start_line": 1,
        "end_line": 1,
        "content": "@command('needle # … line continues\n",
        "scope": "flags",
        "symbol_ids": ["s"],
        "indexed_commit": "a" * 40,
        "kind": "function",
    }
    ordinary = dict(chunk, path="z.py", scope="ok", symbol_ids=[], content="needle = 1\n")
    pool, hits, _, _ = await grep._read_line_matches(
        cast(CodeRepo, SimpleNamespace(symbol_spans_by_ids=spans)),
        "org",
        "ns",
        [chunk, ordinary],
        CodeGrepInput(pattern="needle"),
        None,
        10,
        budget,
    )
    assert looked_up == ([] if expired else ["s"])
    assert [hit["path"] for hit in hits] == ["z.py"]
    reason = "symbol spans skipped" if expired else "symbol spans timed out"
    assert reason in grep._line_coverage_fields(pool, budget)["partial_reason"]


async def test_a_symbol_read_failure_keeps_the_hits_already_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.code.app import grep
    from server.core.errors import BackendTimeoutError

    failed = BackendTimeoutError("the statement ran past its deadline")
    recorded = []
    monkeypatch.setattr(grep.degradations, "partial", lambda *args: recorded.append(args))

    async def spans(org, ns, ids):
        raise failed

    chunk = {
        "path": "commands.py",
        "start_line": 1,
        "end_line": 1,
        "content": "@command('needle # … line continues\n",
        "scope": "flags",
        "symbol_ids": ["s"],
        "kind": "function",
    }
    ordinary = dict(chunk, path="z.py", scope="ok", symbol_ids=[], content="needle = 1\n")
    pool, hits, _, _ = await grep._read_line_matches(
        cast(CodeRepo, SimpleNamespace(symbol_spans_by_ids=spans)),
        "org",
        "ns",
        [chunk, ordinary],
        CodeGrepInput(pattern="needle"),
        None,
        10,
        None,
    )
    assert [hit["path"] for hit in hits] == ["z.py"]
    assert recorded == [("code_index", "declaration_extents_unread", failed)]
    assert grep._line_coverage_fields(pool, None)["partial"]


@pytest.mark.parametrize(
    "ending", ["\r", "\v", "\f", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029"]
)
async def test_verified_last_line_keeps_a_non_lf_separator(
    monkeypatch: pytest.MonkeyPatch, ending: str
) -> None:
    from server.code.app import grep, grep_source, read
    from server.code.domain.extract.chunker import _cut_line

    text = "needle" + "a" * 7200 + "needle" + ending
    chunks = [
        {
            "path": "raw.txt",
            "scope": "",
            "start_line": 1,
            "end_line": 1,
            "kind": "other",
            "content": piece,
            "indexed_commit": "a" * 40,
        }
        for piece in _cut_line(text, 6000, "…")
    ]

    async def fill(repo, org, ns, ranges, **kwargs):
        read._fill_ranges(text.encode(), ranges, len(text.encode()))

    monkeypatch.setattr(grep_source, "fill_verified_ranges", fill)
    pool, hits, _, _ = await grep._read_line_matches(
        cast(CodeRepo, object()),
        "org",
        "ns",
        chunks,
        CodeGrepInput(pattern="needle"),
        None,
        10,
        None,
    )
    assert len(pool) == 1 and pool[0]["content"] == text
    assert [(hit["line"], hit["text"]) for hit in hits] == [(1, text[: grep.GREP_MATCH_TEXT_CHARS])]
    assert not grep._line_coverage_fields(pool, None).get("partial")


async def test_cursor_does_not_recover_across_mixed_source_revisions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.code.app import grep, grep_source, search_cursor

    path = "tests/test_blueprints.py"
    hits = [{"path": path, "line": 10}, {"path": path, "line": 12}]
    commits = {(path, 10): "b" * 40, (path, 12): "a" * 40}
    scan = grep._GrepLineScan([], hits, commits, 2, False, "", "", "")
    query = CodeGrepInput(pattern="target", context_lines=2, include_body=False, limit=1)
    repo = cast(CodeRepo, object())
    calls = []

    async def unexpected(*_, **__):
        calls.append("file read")

    monkeypatch.setattr(grep_source, "fill_verified_ranges", unexpected)
    first, source, _, _ = await grep._grep_page_context(
        repo, "org", "ns", query, scan, hits[:1], None
    )
    assert first == {"contexts": [], "contexts_partial": True}

    stored = {}

    async def pool(org, ns, key, fields):
        return {"payload": stored[key]}

    async def empty(*_, **__):
        return {}

    monkeypatch.setattr(search_cursor, "enabled", lambda: True)
    monkeypatch.setattr(
        search_cursor, "put_pool", lambda org, ns, key, payload, **_: stored.update({key: payload})
    )
    monkeypatch.setattr(grep, "_read_pool_settling", pool)
    monkeypatch.setattr(grep, "definitions_for", empty)
    monkeypatch.setattr(grep, "index_as_of", empty)
    monkeypatch.setattr("server.code.app.common.index_as_of", empty)
    monkeypatch.setattr(grep, "schedule_code_trace", lambda **_: None)
    scope = SearchScope()
    cursor = grep._issue_grep_cursor(
        query,
        "org",
        "ns",
        hits,
        served=1,
        run_id="pool",
        chunks_matched=2,
        truncated=False,
        context_source=source,
        match_commits=commits,
        scope=scope,
    )
    second, _, offset = await grep._serve_grep_page(
        query.model_copy(update={"cursor": cursor}), "org", "ns", repo, "grep", 0, scope=scope
    )
    assert offset == 1
    assert second is not None and second.matches == hits[1:]
    assert second.contexts == [] and second.contexts_partial
    assert not calls


def test_grep_context_discloses_conflicting_lines_from_duplicate_hits() -> None:
    row = {
        "path": "app.py",
        "scope": "",
        "start_line": 1,
        "end_line": 2,
        "content": "prepare()\ntarget()\n",
        "indexed_commit": "a" * 40,
    }
    chunks = [row, {**row, "content": "setup()\ntarget()\n"}]
    request = CodeGrepInput(pattern="target", context_lines=1)
    matches, _ = _matching_lines(chunks, {}, request, None, 20)
    assert [hit["line"] for hit in matches] == [2]
    pool = collect_contexts(
        chunks, matches, request.context_lines, 1000, match_commits={("app.py", 2): "a" * 40}
    )
    output = page_contexts(pool, matches, request.context_lines)
    assert output == {
        "contexts": [{"path": "app.py", "start_line": 2, "end_line": 2, "text": "target()\n"}],
        "contexts_partial": True,
    }


def test_grep_context_excludes_lines_from_other_revisions() -> None:
    row = {
        "path": "app.py",
        "scope": "",
        "start_line": 10,
        "end_line": 10,
        "content": "target()\n",
        "indexed_commit": "a" * 40,
    }
    other = {
        **row,
        "start_line": 11,
        "end_line": 11,
        "content": "# target at another revision\n",
        "indexed_commit": "b" * 40,
    }
    all_matches = [{"path": "app.py", "line": line} for line in (10, 11)]
    commits = {("app.py", 10): "a" * 40, ("app.py", 11): "b" * 40}
    matches = all_matches[:1]
    pool = collect_contexts([row, other], matches, 1, 1000, match_commits=commits)
    assert page_contexts(pool, matches, 1) == {
        "contexts": [{"path": "app.py", "start_line": 10, "end_line": 10, "text": "target()\n"}],
        "contexts_partial": True,
    }
    ambiguous = collect_contexts([row, other], all_matches, 1, 1000, match_commits=commits)
    assert page_contexts(ambiguous, all_matches, 1) == {"contexts": [], "contexts_partial": True}


def test_a_grep_line_uses_retained_chunk_provenance() -> None:
    row = {
        "path": "m.py",
        "scope": "",
        "start_line": 124,
        "end_line": 124,
        "content": "target = 1\n",
        "indexed_commit": "b" * 40,
    }
    request = CodeGrepInput(pattern="target")
    commits: dict[tuple[str, int], str] = {}
    matches, _ = _matching_lines([row], {}, request, None, 20, match_commits=commits)
    assert commits == {("m.py", 124): "b" * 40}
    assert "indexed_commit" not in matches[0]
    other = {**row, "indexed_commit": "a" * 40}
    repeated, _ = _matching_lines([row, other], {}, request, None, 20, match_commits=commits)
    assert repeated == matches
    assert commits == {("m.py", 124): ""}


@pytest.mark.parametrize("alternate_revision", ["a" * 40, "b" * 40])
async def test_edit_context_keeps_candidates_when_grep_discards_a_conflicting_hit(
    alternate_revision, monkeypatch
) -> None:
    from unittest.mock import Mock

    from server.code.app.symbol import edit_target

    revision = "a" * 40
    chunks = [
        {
            "path": f"{name}.py",
            "scope": name,
            "start_line": 1,
            "end_line": 1,
            "content": f"def {name}():\n",
            "indexed_commit": revision,
        }
        for name in ("alpha", "beta")
    ]
    chunks.extend(
        [
            {
                "path": "gamma.py",
                "scope": "old",
                "start_line": 15,
                "end_line": 16,
                "content": "def old():\n    marker = 3\n",
                "indexed_commit": revision,
            },
            {
                "path": "gamma.py",
                "scope": "gamma",
                "start_line": 16,
                "end_line": 16,
                "content": "def gamma():\n",
                "indexed_commit": alternate_revision,
            },
        ]
    )
    spans = {(row["path"], row["scope"]): (row["start_line"], row["end_line"]) for row in chunks}
    clues = ["def alpha(", "def beta(", "def gamma(", "marker = 3"]
    commits: dict[tuple[str, int], str] = {}
    hits, capped = _matching_lines(
        chunks, spans, CodeGrepInput(pattern=clues), None, 20, match_commits=commits
    )
    assert not capped and not _line_coverage_fields(chunks, None).get("partial")
    assert [(hit["path"], hit["line"]) for hit in hits] == [
        ("alpha.py", 1),
        ("beta.py", 1),
        ("gamma.py", 16),
    ]
    revisions = match_revisions(hits, commits)
    assert revisions == {"alpha.py": revision, "beta.py": revision}
    repo = Mock()
    monkeypatch.setattr(edit_target, "CodeRepo", repo)
    assert await edit_target._declaration_targets("o", "n", hits, revisions, clues) == []
    repo.assert_not_called()


def test_compacted_class_text_does_not_invent_a_matching_source_line() -> None:
    row = {
        "path": "m.py",
        "scope": "Container",
        "kind": "class_skeleton",
        "start_line": 1,
        "end_line": 100,
        "content": "class Container:\n    def first(self): ...\n    target = 1\n",
    }
    matches, _ = _matching_lines([row], {}, CodeGrepInput(pattern="target"), None, 20)
    assert matches == []


def test_rendered_message_grep_uses_the_same_source_coordinates() -> None:
    from server.code.app import message_grep

    row = {
        "path": "endpoint.cpp",
        "scope": "bind",
        "kind": "function",
        "start_line": 10,
        "end_line": 12,
        "content": 'Documents endpoint binding.\nvoid bind() {\n    throw Exception("Cannot bind public endpoint name");\n}\n',
    }
    ranked = message_grep.rank_statements(
        message_grep.split_message("Cannot bind public endpoint name"), [row]
    )
    assert ranked and ranked[0].line == 11


def test_coverage_validation_does_not_parse_a_chunk_past_the_scan_bound(monkeypatch) -> None:
    from server.code.app import grep

    row = {
        "path": "large.py",
        "scope": "",
        "start_line": 1,
        "end_line": 1,
        "content": "target " * 100,
    }
    calls = []
    retained = grep.retained_source_lines

    def tracked(chunk):
        calls.append(chunk)
        return retained(chunk)

    monkeypatch.setattr(grep, "_LINE_SCAN_MAX_CHARS", 10)
    monkeypatch.setattr(grep, "retained_source_lines", tracked)
    matches, capped = grep._matching_lines([row], {}, CodeGrepInput(pattern="target"), None, 20)
    assert not matches and capped and not calls
    coverage = grep._line_coverage_fields([row], None)
    assert coverage["partial"] and "scan limit" in coverage["partial_reason"]
    assert not calls
