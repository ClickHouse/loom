"""A source suggestion belongs to one complete checkout and never overrides a catalog answer."""

from __future__ import annotations

from dataclasses import FrozenInstanceError
from typing import Any

import pytest
from loom import file_sources
from loom.file_catalog import FileCatalog, from_files

_COMMIT = "a" * 40
_CHARGE = "Where does checkout record the invoice currency before rounding fractional charges?"
_RETRY = "Where does the pending notification queue resume delivery after a temporary outage?"
_SOURCES = {
    "src/jobs.py": (
        "def process_order(checkout):\n"
        "    currency = checkout.record_invoice_currency()\n"
        "    return rounding.fractional_charges(currency)\n"
    ),
    "src/worker.py": (
        "def flush():\n"
        "    if temporary_outage():\n"
        "        pending_notification_queue.resume_delivery()\n"
    ),
    "src/empty.py": "",
}


def _row(path: str, source: str) -> dict[str, Any]:
    name = source.split("(", 1)[0].removeprefix("def ").removeprefix("function ")
    loc = source.count("\n") + 1
    return {
        "path": path,
        "loc": loc,
        "size_bytes": len(source.encode()),
        "indexed_commit": "b" * 40,
        "declarations": [
            {
                "name": name,
                "qualified_name": path[:-3].replace("/", ".") + "::" + name,
                "kind": "function",
                "start_line": 1,
                "end_line": loc,
                "tier": "treesitter",
            }
        ]
        if name
        else [],
    }


def _catalog(sources: dict[str, str], *, nested: int | None = None, **first: Any) -> FileCatalog:
    rows = [_row(p, s) for p, s in sources.items()]
    rows[0].update(first)
    if nested is not None:
        rows[-1]["local_functions"] = {"total": nested, "spans": [[0, "csv", 2, 2]]}
    rows.extend([_row("src/tests/test_orders.py", ""), _row("src/notes.md", "")])
    if "links" in first:
        for row in rows[1:]:
            row["links"] = []
    reply = {
        "files": rows,
        "total": len(rows),
        "truncated": False,
        "as_of": {"commit": _COMMIT, "status": "fresh"},
    }
    catalog = from_files("org", "code-a", reply, path_prefix="src/", include_links="links" in first)
    assert catalog is not None
    return catalog


_BATCH = "src/batch/QueueWriter.java"
_QUOTA = "Why can writeItem hit the record quota in the batch writer?"
_TRACE = (
    "Why can writeItem hit the record quota for an incoming item? "
    "Trace the batch writer from receiving the item to the check that throws."
)


def _writers(
    *,
    call="reserve(Queue.INCOMING_ITEM);",
    guard="if (total >= recordQuota) {",
    action='throw new LimitException("Record quota exceeded");',
    helper="private",
    owner="QueueWriter",
    tier="treesitter",
    wrong_span=False,
    overload=False,
    rival="flush();",
    extra="",
    scanner="",
    reader="return chars[offset++];",
):
    input_method = f"  private int read() {{ {reader} }}\n" if scanner else ""
    source = (
        "public class QueueWriter {\n"
        "  public void writeItem() throws LimitException {\n"
        "    // Check incoming item when receiving the batch.\n"
        f"    {call}\n"
        "  }\n"
        f"  {helper} void reserve(int kind) throws LimitException {{\n"
        f"    {guard}\n"
        f"      {action}\n"
        "    }\n"
        "  }\n"
        f"{scanner}{input_method}{extra}"
        "}\n"
    )
    other = f"class CacheWriter {{\n  public void writeItem() {{\n    {rival}\n  }}\n}}\n"
    sources = {_BATCH: source, "src/cache/CacheWriter.java": other, "src/Pool.java": ""}

    def method(name, owner, start, end):
        return dict(
            name=name,
            qualified_name=f"src::{owner}.{name}",
            kind="function",
            start_line=start,
            end_line=end,
            tier=tier,
        )

    rows = [_row(p, t) for p, t in sources.items()]
    offset = call.count("\n")
    rows[0]["declarations"] = [
        method("writeItem", "QueueWriter", 2, 3 if wrong_span else 5 + offset),
        method("reserve", owner, 6 + offset, 10 + offset),
    ]
    if scanner:
        start = 11 + offset
        rows[0]["declarations"].append(
            method("token", "QueueWriter", start, start + scanner.count("\n") - 1)
        )
        line = start + scanner.count("\n")
        rows[0]["declarations"].append(method("read", "QueueWriter", line, line))
    if overload:
        rows[0]["declarations"].append(method("reserve", owner, 6, 10))
    rows[1]["declarations"] = [method("writeItem", "CacheWriter", 2, 4)]
    reply = {
        "files": rows,
        "total": len(rows),
        "truncated": False,
        "as_of": {"commit": _COMMIT, "status": "fresh"},
    }
    catalog = from_files("org", "code-a", reply)
    assert catalog is not None
    local = catalog.with_sources(sources, expected_commit=_COMMIT)
    assert local is not None
    return local, sources


_SEPARATE = (
    "I'm writing an incoming item with writeItem. "
    "Starting when the batch writer receives the item during the write, walk me through to the check that throws. "
    "Why does the record quota still apply?"
)


@pytest.mark.parametrize(
    "received", ["a refunded invoice", "the record quota", "an opening parenthesis"]
)
def test_an_event_cannot_replace_the_input_with_a_word_from_a_comment(received):
    local, sources = _writers(extra="  // Ignore a refunded invoice or an opening parenthesis.\n")
    deferred = local.catalog.defer_sources(lambda *_: sources, expected_commit=_COMMIT)
    assert deferred
    question = _SEPARATE.replace("receives the item", "receives " + received)
    for selector in (local, deferred):
        assert not selector.shortlist(question, expected_commit=_COMMIT)


_DISPATCH = (
    "int kind = cached;\n    if (kind == NONE) {\n      kind = token();\n    }\n"
    "    switch (kind) {\n      case READ_ITEM:\n        reserve(Queue.INCOMING_ITEM);\n    }"
)
_SCANNER = (
    "  private int token() {\n    int c = read();\n    switch (c) {\n"
    "      case '(':\n        cached = READ_ITEM;\n        return cached;\n"
    "      default: return NONE;\n    }\n  }\n"
)


@pytest.mark.parametrize(
    ("dispatch", "scanner", "expected"),
    [
        (_DISPATCH, _SCANNER, (_BATCH,)),
        (_DISPATCH.replace("switch (kind)", "switch (other)"), _SCANNER, ()),
        (_DISPATCH.replace("kind = token", "other = token"), _SCANNER, ()),
        (_DISPATCH.replace("READ_ITEM", "READ_VALUE"), _SCANNER, ()),
        (_DISPATCH, _SCANNER.replace("case '('", "case ')'"), ()),
        (_DISPATCH, _SCANNER.replace("cached = READ_ITEM", "cached = READ_VALUE"), ()),
        (_DISPATCH, _SCANNER.replace("return cached", "return other"), ()),
        (_DISPATCH, _SCANNER.replace("switch (c)", "switch (other)"), ()),
        (_DISPATCH, _SCANNER.replace("read()", "42"), ()),
        (_DISPATCH, _SCANNER.replace("cached = READ_ITEM;", "// cached = READ_ITEM;"), ()),
    ],
)
def test_a_received_delimiter_must_produce_the_case_that_calls_the_check(
    dispatch, scanner, expected
):
    local, sources = _writers(
        call=dispatch,
        scanner=scanner,
        extra="  // The writer encounters an opening parenthesis before the incoming item.\n",
    )
    deferred = local.catalog.defer_sources(lambda *_: sources, expected_commit=_COMMIT)
    assert deferred
    question = _SEPARATE.replace("receives the item", "encounters an opening parenthesis")
    for selector in (local, deferred):
        assert selector.shortlist(question, expected_commit=_COMMIT) == expected


@pytest.mark.parametrize(
    ("read", "reader", "expected"),
    [
        ("constant()", "return chars[offset++];", ()),
        ("read()", "return 0;", ()),
        ("read()", "return -1;", ()),
        ("read()", "int c = chars[offset++]; return 42;", ()),
        ("read()", "int c = chars[offset++]; c = 42; return c;", ()),
        ("read()", "int c = chars[offset++]; if (c == '(') return 0; return c;", ()),
        ("read()", "int c = chars[offset++]; return c;", (_BATCH,)),
        ("read()", "int c = chars[offset++]; if (c == '(') return -1; return c;", ()),
        (
            "read()",
            "while (true) { int c = chars[offset++]; if (c == '(') continue; return c; }",
            (),
        ),
        ("read()", "{ int c = chars[offset++]; } int c = 0; return c;", ()),
        ("read()", "int c = chars[offset++]; if (c == 'x' || c == '(') return -1; return c;", ()),
        ("read()", "int c = chars[offset++]; if (c != 'x') return -1; return c;", ()),
        ("read()", "int c = chars[offset++]; if (c == 'x') return -1; return c;", (_BATCH,)),
        (
            "read()",
            "while (true) { int c = chars[offset++]; if (c == ' ') continue; else { return c; } }",
            (_BATCH,),
        ),
        ("read()", "int c = chars[offset++]; return other;", ()),
        ("read()", "// return chars[offset++];", ()),
    ],
)
def test_a_literal_switch_needs_the_character_returned_by_the_reader(read, reader, expected):
    local, sources = _writers(
        call=_DISPATCH,
        scanner=_SCANNER.replace("read()", read),
        reader=reader,
        extra="  // The writer encounters an opening parenthesis before the incoming item.\n"
        "  private int constant() { return 0; }\n",
    )
    deferred = local.catalog.defer_sources(lambda *_: sources, expected_commit=_COMMIT)
    assert deferred
    question = _SEPARATE.replace("receives the item", "encounters an opening parenthesis")
    for selector in (local, deferred):
        assert selector.shortlist(question, expected_commit=_COMMIT) == expected


_INPUT_FIRST = (
    "How can an incoming item trigger the record quota in writeItem? "
    "Follow the batch writer from receiving the item to the check that throws."
)


@pytest.mark.parametrize(
    "query",
    [
        _QUOTA,
        _QUOTA.replace("writeItem", "`writeItem`"),
        _TRACE.replace("writeItem", "`writeItem`"),
        _TRACE,
        _TRACE.replace("Trace", "Follow"),
        _INPUT_FIRST,
        _SEPARATE,
        _SEPARATE.replace("during the write", "while writing").replace(
            "with writeItem", "using writeItem"
        ),
        _INPUT_FIRST.replace("How can", "Why does").replace("trigger", "reach"),
        _INPUT_FIRST.replace("Follow", "Trace"),
        "How is the record quota triggered by an incoming item in writeItem? Follow the batch writer from receiving the item to the check that throws.",
    ],
)
def test_a_named_limit_needs_the_matching_writer_and_its_private_check(query):
    local, sources = _writers()
    catalog = local.catalog
    assert not catalog.shortlist(query, expected_commit=_COMMIT)
    assert catalog.source_paths_for(query, expected_commit=_COMMIT) == tuple(sources)
    assert local.shortlist(query, expected_commit=_COMMIT) == (_BATCH,)
    assert not local.shortlist(query, expected_commit="b" * 40)
    lazy = catalog.defer_sources(lambda *_: sources, expected_commit=_COMMIT)
    assert lazy is not None
    assert lazy.shortlist(query, expected_commit=_COMMIT) == (_BATCH,)


@pytest.mark.parametrize(
    "changes",
    [
        dict(call="queue.reserve(Queue.INCOMING_ITEM);"),
        dict(call="queue.\n    reserve(Queue.INCOMING_ITEM);"),
        dict(call="/*\n    reserve(Queue.INCOMING_ITEM);\n    */"),
        dict(call='String message = """\n    reserve(Queue.INCOMING_ITEM);\n    """;'),
        dict(call="work(() -> {\n    reserve(Queue.INCOMING_ITEM);\n    });"),
        dict(call="// reserve(Queue.INCOMING_ITEM);"),
        dict(call='log("reserve(Queue.INCOMING_ITEM);");'),
        dict(call="flush();"),
        dict(helper="public"),
        dict(owner="OtherWriter"),
        dict(overload=True),
        dict(rival="// writeItem record quota in the batch writer"),
        dict(tier="scip"),
        dict(wrong_span=True),
        dict(guard="if (closed) {"),
        dict(guard="if (total >= memoryLimit) {"),
        dict(action='log("throw new LimitException(record quota)");'),
        dict(action="// throw new LimitException();"),
    ],
)
def test_an_unrelated_exception_cannot_explain_a_named_limit(changes):
    local, _ = _writers(**changes)
    assert not local.shortlist(_QUOTA, expected_commit=_COMMIT)


def test_a_direct_throw_can_explain_a_different_limit():
    local, _ = _writers(
        call="if (bytes > memoryThreshold) {\n      throw new CapacityException();\n    }",
    )
    query = "Why does writeItem exceed the memory threshold in the batch writer?"
    assert local.shortlist(query, expected_commit=_COMMIT) == (_BATCH,)
    assert not local.shortlist(_QUOTA, expected_commit=_COMMIT)


@pytest.mark.parametrize(
    "query",
    [
        _QUOTA.replace("record quota", "other quota"),
        _QUOTA.replace("record quota", "record quota error 20"),
        _QUOTA.replace("batch", "cache"),
        _QUOTA.replace("batch", "batch or cache"),
        _QUOTA.replace("batch", "batch and cache"),
        _QUOTA.replace("batch", "no batch"),
        _QUOTA.replace("batch writer", "writer"),
        _QUOTA.replace("hit", "prevent"),
        _QUOTA.replace("hit", "never hit"),
        _QUOTA.replace("writer", "writer tests"),
        _QUOTA.replace("writer", "writer after retrying"),
        _QUOTA.replace("writer", "writer without reserving"),
        _QUOTA.replace("writer", "writer but not the cache writer"),
        _SEPARATE.replace("incoming item", "refunded item"),
        _SEPARATE.replace("writing", "loading"),
        _SEPARATE.replace("the write,", "the read,"),
        _SEPARATE.replace("record quota", "record count"),
        _SEPARATE.replace("batch writer", "cache writer"),
        _SEPARATE.replace("still apply", "never apply"),
        _SEPARATE.replace("the item", "the item in tests"),
        _SEPARATE.replace("that throws", "that does not throw"),
        _TRACE.replace("batch", "cache"),
        _TRACE.replace("incoming item", "incoming record"),
        _TRACE.replace("an incoming item", "a queue"),
        _TRACE.replace("receiving", "refunding"),
        _TRACE.replace("Trace", "Where does reserve throw? Trace"),
        _TRACE.replace("that throws", "that prevents the error"),
    ],
)
def test_a_limit_check_cannot_settle_another_operation_or_another_owner(query):
    local, _ = _writers()
    assert not local.shortlist(query, expected_commit=_COMMIT)


def test_a_go_file_does_not_suppress_a_supported_python_traversal():
    sources = {
        "src/walker.py": "def explore():\n    return recursive_traversal_tracks_parent_folders()\n",
        "src/empty.py": "",
    }
    query = "Find the recursive traversal that tracks parent folders."
    specific = "Which recursive walk tracks parent folders to a tree used as a handler?"
    assert not _catalog(sources).source_paths_for(specific, expected_commit=_COMMIT)
    sources["src/extra.go"] = ""
    catalog = _catalog(sources)
    local = catalog.with_sources(sources, expected_commit=_COMMIT)
    assert local is not None
    assert local.shortlist(query, expected_commit=_COMMIT) == ("src/walker.py",)


def test_local_source_answers_only_the_questions_that_names_leave_open():
    sources = dict(_SOURCES)
    catalog = _catalog(sources)
    assert catalog.source_paths == tuple(sources)
    assert not catalog.shortlist(_CHARGE, expected_commit=_COMMIT)
    assert not catalog.shortlist(_RETRY, expected_commit=_COMMIT)
    local = catalog.with_sources(sources, expected_commit=_COMMIT)
    assert local is not None
    sources.clear()
    assert local.shortlist(_CHARGE, expected_commit=_COMMIT) == ("src/jobs.py",)
    assert local.shortlist(_RETRY, expected_commit=_COMMIT) == ("src/worker.py",)
    assert not catalog.shortlist(_RETRY, expected_commit=_COMMIT)
    assert "currency" not in repr(local) and "jobs.py" not in repr(local)
    with pytest.raises(FrozenInstanceError):
        local.catalog = catalog


def test_a_rival_declaration_leaves_the_choice_to_the_source_passage() -> None:
    sources = {
        "src/shipping.py": "def shipping(order):\n    return worker.compress_invoice(order)\n",
        "src/worker.py": (
            "def compress_invoice(shipping):\n    return encode(shipping.expired_payloads)\n"
        ),
    }
    query = "Where does shipping compress expired invoice payloads?"
    catalog = _catalog(sources)
    assert not catalog.shortlist(query, expected_commit=_COMMIT)
    assert catalog.source_paths_for(query, expected_commit=_COMMIT) == tuple(sources)
    local = catalog.defer_sources(lambda *_: sources, expected_commit=_COMMIT)
    assert local is not None
    assert local.shortlist(query, expected_commit=_COMMIT) == ("src/worker.py",)


@pytest.mark.parametrize(
    "query",
    [
        "process_order",
        "Where is process_order defined?",
        "Where is a test for process_order?",
        "Where does checkout use a cache and why?",
        "Where does process_order compare with application_config?",
        "Is it?",
        "currency recorded",
        "x" * 257,
        "",
    ],
)
def test_declarations_and_unsupported_questions_skip_source_reads(query: str) -> None:
    catalog = _catalog(_SOURCES)
    assert not catalog.source_paths_for(query, expected_commit=_COMMIT)
    local = catalog.with_sources(_SOURCES, expected_commit=_COMMIT)
    assert local is not None
    assert local.shortlist(query, expected_commit=_COMMIT) == catalog.shortlist(
        query, expected_commit=_COMMIT
    )


def test_a_deferred_source_read_needs_every_path_and_the_same_revision() -> None:
    catalog = _catalog(_SOURCES)
    assert not catalog.source_paths_for(_CHARGE, expected_commit="b" * 40)
    assert not _catalog(_SOURCES, size_bytes=None).source_paths_for(
        _CHARGE, expected_commit=_COMMIT
    )
    assert not catalog.source_paths_for("process_order", expected_commit=_COMMIT)
    paths = catalog.source_paths_for(f" {_CHARGE} ", expected_commit=_COMMIT)
    assert paths == catalog.source_paths == tuple(_SOURCES)
    local = catalog.with_sources({p: _SOURCES[p] for p in paths}, expected_commit=_COMMIT)
    assert local is not None
    assert local.shortlist(_CHARGE, expected_commit=_COMMIT) == ("src/jobs.py",)
    assert local.shortlist(_RETRY, expected_commit=_COMMIT) == ("src/worker.py",)


def test_repeated_identifiers_share_hashes_only_within_one_build(monkeypatch):
    sources = {
        "src/one.py": "def load(): return invoiceReceiptTotal + invoiceReceiptTotal",
        "src/two.py": "def save(): return invoiceReceiptTotal",
    }
    catalog = _catalog(sources)
    digest = file_sources._digest
    hashed = []

    def count(word):
        hashed.append(word)
        return digest(word)

    monkeypatch.setattr(file_sources, "_digest", count)
    for build in (1, 2):
        local = catalog.with_sources(sources, expected_commit=_COMMIT)
        assert local is not None
        assert hashed.count("receipt") == hashed.count("@invoiceReceiptTotal") == build
        first, second = local._documents
        for doc, count_in_file in ((first, 2), (second, 1)):
            starts = doc.positions[digest("@invoiceReceiptTotal")]
            assert len(starts) == count_in_file
            assert doc.positions[digest("receipt")] == tuple(i + 1 for i in starts)


def test_bounded_reuse_keeps_the_same_documents_as_streaming(monkeypatch):
    text = "if 0 A _Aa_Bb İD2 floor_Total ABC123 floorTotal floor_total " * 4
    text += "Ab" * 100 + " " + " ".join(f"user{i}" for i in range(2200))
    sources = {"src/mixed.py": f"def load():\n    # {text}\n    return floor_Total"}
    catalog = _catalog(sources)
    local = catalog.with_sources(sources, expected_commit=_COMMIT)
    assert local is not None
    monkeypatch.setattr(file_sources, "_MEMO_WORDS", 0)
    streamed = catalog.with_sources(sources, expected_commit=_COMMIT)
    assert streamed == local
    assert tuple(streamed._documents[0].positions.items()) == tuple(
        local._documents[0].positions.items()
    )


def test_long_identifiers_still_stop_at_the_term_budget(monkeypatch):
    word = "Ab" * 10000
    sources = {"src/long.py": f"def load(): return {word}"}
    catalog = _catalog(sources)
    terms = file_sources._terms
    read = 0

    def observed(text):
        nonlocal read
        for term in terms(text):
            if text == word:
                read += 1
            yield term

    monkeypatch.setattr(file_sources, "_terms", observed)
    monkeypatch.setattr(file_sources, "_FILE_TERMS", 8)
    assert catalog.with_sources(sources, expected_commit=_COMMIT) is None
    assert 0 < read <= 9


def test_published_html_does_not_disable_source_selection():
    catalog = _catalog({**_SOURCES, "src/_site/readme/index.html": ""})
    assert catalog.source_paths == tuple(_SOURCES)
    local = catalog.with_sources(_SOURCES, expected_commit=_COMMIT)
    assert local is not None
    assert local.shortlist(_CHARGE, expected_commit=_COMMIT) == ("src/jobs.py",)


def test_exact_named_linked_and_topic_decisions_win():
    sources = {
        **_SOURCES,
        "src/jobs.py": _SOURCES["src/jobs.py"].replace("process_order", "start_job"),
    }
    catalog = _catalog(sources)
    local = catalog.with_sources(sources, expected_commit=_COMMIT)
    assert local is not None
    for question in (
        "start_job",
        "Does start_job call src.worker.flush?",
        "jobs and the pending notification queue resume delivery",
    ):
        expected = catalog.shortlist(question, expected_commit=_COMMIT)
        assert expected
        assert local.shortlist(question, expected_commit=_COMMIT) == expected


def test_an_exact_definition_question_needs_no_passage_support():
    catalog = _catalog(_SOURCES)
    local = catalog.with_sources(_SOURCES, expected_commit=_COMMIT)
    assert local is not None
    assert local.shortlist("Where is process_order defined?", expected_commit=_COMMIT) == (
        "src/jobs.py",
    )
    assert not local.shortlist("Where is process_order defined?", expected_commit="b" * 40)


def test_source_and_name_lookups_both_check_the_callers_revision():
    catalog = _catalog(_SOURCES)
    assert catalog.with_sources(_SOURCES, expected_commit="b" * 40) is None
    local = catalog.with_sources(_SOURCES, expected_commit=_COMMIT)
    assert local is not None
    for question in (_CHARGE, "process_order"):
        assert local.shortlist(question, expected_commit="b" * 40) == ()


@pytest.mark.parametrize(
    "other", ["other/orders.py", "src/tests/test_orders.py", "src/notes.md", "../elsewhere.py"]
)
def test_only_the_exact_set_of_implementation_paths_can_compete(other):
    catalog = _catalog(_SOURCES)
    missing = dict(_SOURCES)
    del missing["src/empty.py"]
    for sources in [missing, {**missing, other: ""}, {**_SOURCES, other: ""}]:
        assert catalog.with_sources(sources, expected_commit=_COMMIT) is None


@pytest.mark.parametrize("end", ["", "\n", "\r\n"])
def test_index_counts_utf8_bytes_and_lf_separators(end):
    sources = {**_SOURCES, "src/empty.py": "", "src/labels.py": f"def name(): return 'café'{end}"}
    catalog = _catalog(sources)
    assert catalog.with_sources(sources, expected_commit=_COMMIT) is not None
    for bad in ("", "def name(): return 'cafe'" + end, None, b"not text", "\udcff"):
        assert (
            catalog.with_sources({**sources, "src/labels.py": bad}, expected_commit=_COMMIT) is None
        )
    changed = _SOURCES["src/jobs.py"].replace("\n", " ", 1)
    assert (
        catalog.with_sources({**sources, "src/jobs.py": changed}, expected_commit=_COMMIT) is None
    )


@pytest.mark.parametrize("size", [True, -1, None, 0, "99", 2**32])
def test_unusable_metadata_does_not_invalidate_the_base_catalog(size):
    catalog = _catalog(_SOURCES, size_bytes=size)
    assert catalog.with_sources(_SOURCES, expected_commit=_COMMIT) is None
    assert catalog.shortlist("process_order", expected_commit=_COMMIT) == ("src/jobs.py",)


@pytest.mark.parametrize(
    "query",
    [
        "checkout currency",
        "invoice invoice invoice currency currency",
        "Where does checkout record the invoice currency and where does the queue drain?",
        "Which files record the invoice currency before rounding fractional charges?",
        "Trace checkout through recording invoice currency before rounding fractional charges.",
        "Show checkout recording invoice currency and the definition of rounding fractional charges.",
        "Which tests record the invoice currency before rounding fractional charges?",
        "Which docs describe checkout recording invoice currency before rounding fractional charges?",
        "Where does AnotherProcessor record invoice currency before rounding fractional charges?",
        "Where does unknown_method record invoice currency before rounding fractional charges?",
        "Where does unknown() record invoice currency before rounding fractional charges?",
        "Where does `unknown` record invoice currency before rounding fractional charges?",
        "Where does src/helper.py record invoice currency before rounding fractional charges?",
        "Where does checkout skip rounding fractional charges, not record invoice currency?",
        _CHARGE + " " + _RETRY,
        _CHARGE + " à",
        _CHARGE + "\0",
        _CHARGE + " x" * 128,
    ],
)
def test_weak_unsupported_or_multiple_questions_stay_open(query):
    catalog = _catalog(_SOURCES)
    assert not catalog.shortlist(query, expected_commit=_COMMIT)
    local = catalog.with_sources(_SOURCES, expected_commit=_COMMIT)
    assert local is not None
    assert local.shortlist(query, expected_commit=_COMMIT) == ()


def test_an_equally_strong_document_or_a_competing_passage_rules_out_a_choice():
    rival = _SOURCES["src/jobs.py"].replace("process_order", "replay_order")
    for copy in (rival, rival + "    inspect(checkout)\n"):
        sources = {**_SOURCES, "src/parallel.py": copy}
        local = _catalog(sources).with_sources(sources, expected_commit=_COMMIT)
        assert local is not None
        assert local.shortlist(_CHARGE, expected_commit=_COMMIT) == ()


def test_bound_each_source_and_the_whole_snapshot_before_ranking():
    for extra in (
        {"src/null.py": "def invalid(): return '\x00'"},
        {"src/big.py": "def huge(): pass\n#" + "x" * (256 * 1024)},
        {"src/terms.py": "def many(): pass\n#" + "id " * 65_536},
        {f"src/m{i}.py": "def work(): pass\n#" + "x" * (250 * 1024) for i in range(17)},
        {f"src/t{i}.py": "def work(): pass\n#" + "id " * 60_000 for i in range(9)},
    ):
        sources = {**_SOURCES, **extra}
        assert _catalog(sources).with_sources(sources, expected_commit=_COMMIT) is None


def test_one_source_must_support_each_part_of_a_list():
    local = _catalog(_SOURCES).with_sources(_SOURCES, expected_commit=_COMMIT)
    assert local is not None
    for one in (
        "Where does checkout record invoice currency and round fractional charges?",
        "Where does checkout record invoice currency as well as round fractional charges?",
        "Where does checkout record invoice currency, process an order, and round fractional charges?",
        "Where does checkout record invoice currency before it rounds fractional charges?",
    ):
        assert local.shortlist(one, expected_commit=_COMMIT) == ("src/jobs.py",)
    for split in (
        "Where does checkout record invoice currency and resume delivery?",
        "Where does checkout record invoice currency and finalize purchases?",
        "Where does checkout record invoice currency and how are fractional charges rounded?",
        "Where does checkout record invoice currency and the code that rounds fractional charges?",
    ):
        assert local.shortlist(split, expected_commit=_COMMIT) == ()


def test_a_short_match_needs_an_ordered_pair_and_a_term_unique_to_one_source():
    local = _catalog(_SOURCES).with_sources(_SOURCES, expected_commit=_COMMIT)
    assert local is not None
    assert local.shortlist("invoice currency recorded", expected_commit=_COMMIT) == ("src/jobs.py",)
    for weak in ("currency invoice recorded", "invoice extra currency recorded"):
        assert local.shortlist(weak, expected_commit=_COMMIT) == ()
    sources = {
        **_SOURCES,
        "src/incoming.py": "def read(): return invoice()",
        "src/balance.py": "def build(): return record(currency())",
    }
    shared = _catalog(sources).with_sources(sources, expected_commit=_COMMIT)
    assert shared is not None
    assert shared.shortlist("invoice currency recorded", expected_commit=_COMMIT) == ()


def test_scattered_terms_cannot_substitute_for_a_passage():
    separated = ("fallback()\n    " * 50).join(
        (
            "record()",
            "checkout()",
            "invoice()",
            "currency()",
            "rounding()",
            "fractional()",
            "charges()",
        )
    )
    sources = {**_SOURCES, "src/jobs.py": "def process_order():\n    " + separated}
    local = _catalog(sources).with_sources(sources, expected_commit=_COMMIT)
    assert local is not None
    assert local.shortlist(_CHARGE, expected_commit=_COMMIT) == ()


def test_unsupported_paths_do_not_silently_shrink_the_catalog():
    sources = {**_SOURCES, "src/logo.png": ""}
    catalog = _catalog(sources)
    assert not catalog.source_paths
    assert catalog.with_sources(sources, expected_commit=_COMMIT) is None
    assert catalog.with_sources(_SOURCES, expected_commit=_COMMIT) is None


def test_named_constant_needs_its_exact_spelling_in_the_winning_passage():
    query = "Where does checkout record the invoice currency when APPLY_CHARGE_LIMIT is set?"
    for check, expected in (
        ("APPLY_CHARGE_LIMIT", ("src/jobs.py",)),
        ("apply_charge_limit", ()),
        ("APPLY_CHARGE_LIMIT_OTHER", ()),
        ("apply.charge.limit", ()),
        ("APPLY_CHARGE_LIMIT\n" + "    fallback()\n" * 50 + "    apply_charge_limit", ()),
    ):
        src = _SOURCES["src/jobs.py"].replace(
            "    currency =", f"    if {check}: pass\n    currency ="
        )
        sources = {**_SOURCES, "src/jobs.py": src}
        local = _catalog(sources).with_sources(sources, expected_commit=_COMMIT)
        assert local is not None
        assert local.shortlist(query, expected_commit=_COMMIT) == expected


@pytest.mark.parametrize(
    ("name", "spelling", "expected"),
    [
        ("LIMIT", "LIMIT", ("src/jobs.py",)),
        ("LIMIT", "LIMIT_OTHER", ()),
        ("LIMIT", "OTHER_LIMIT", ()),
        ("LIMIT", "Limit", ()),
        ("LIMIT", "limit", ()),
        ("LIMIT", "LIMIT2", ()),
        ("LIMIT2", "LIMIT", ()),
        ("LIMIT2", "LIMIT2", ("src/jobs.py",)),
        ("LIMIT", "LIMIT: pass\n" + "    fallback()\n" * 50 + "    if limit", ()),
    ],
)
def test_a_standalone_constant_must_match_the_same_token_in_the_passage(name, spelling, expected):
    query = f"Where does checkout record the invoice currency when {name} is set?"
    text = _SOURCES["src/jobs.py"].replace(
        "    currency =", f"    if {spelling}.is_set(): pass\n    currency ="
    )
    sources = {**_SOURCES, "src/jobs.py": text}
    catalog = _catalog(sources)
    assert not catalog.shortlist(query, expected_commit=_COMMIT)
    local = catalog.with_sources(sources, expected_commit=_COMMIT)
    assert local is not None
    assert local.shortlist(query, expected_commit=_COMMIT) == expected


def test_a_caller_cannot_claim_an_explicit_name_declared_elsewhere():
    body = _SOURCES["src/jobs.py"].replace("record_invoice_currency", "recordInvoiceCurrency")
    sources = {
        **_SOURCES,
        "src/jobs.py": body,
        "src/delegate.py": "def recordInvoiceCurrency(): pass\n",
    }
    local = _catalog(sources).with_sources(sources, expected_commit=_COMMIT)
    assert local is not None
    query = "Where does checkout use recordInvoiceCurrency before rounding fractional charges?"
    assert local.shortlist(query, expected_commit=_COMMIT) == ()


def test_two_complete_declarations_can_distinguish_an_owner_from_a_caller():
    question = (
        "Where does closing an escrow transaction restore the previous balance after rollback?"
    )
    owner = (
        "def close(): return escrow(rollback(transaction()))\n"
        "def escrow(): return restore(previous_balance())\n"
        "def restore(value): return transaction.rollback(value)\n"
    )
    caller = (
        "def retry():\n"
        "    result = close(escrow(transaction()), restore(previous_balance()), rollback())\n"
        "    return schedule(result, policy, timeout, attempt, region, context, priority)\n"
    )
    _assert_declaration_owner(question, owner, caller)


@pytest.mark.parametrize("action", ["skipped", "running"])
def test_inflected_declarations_match_the_same_words_in_source_and_prose(action):
    question = f"Where are {action} transactions applied to the previous balance after retries?"
    owner = (
        f"def {action}(): return applied(rollback(transaction()))\n"
        "def applied(): return retries(previous_balance())\n"
        "def retries(value): return transaction.rollback(value)\n"
    )
    caller = (
        "def report():\n"
        f"    result = {action}(applied(transaction()), retries(previous_balance()), rollback())\n"
        "    return schedule(result, policy, timeout, attempt, region, context, priority)\n"
    )
    _assert_declaration_owner(question, owner, caller)


def _assert_declaration_owner(question: str, owner: str, caller: str):
    sources = {"src/core.py": owner, "src/retry.py": caller, "src/setup.py": ""}
    declarations = [
        {**_row("src/core.py", line)["declarations"][0], "start_line": i, "end_line": i}
        for i, line in enumerate(owner.splitlines(), start=1)
    ]
    catalog = _catalog(sources, declarations=declarations)
    assert not catalog.shortlist(question, expected_commit=_COMMIT)
    local = catalog.with_sources(sources, expected_commit=_COMMIT)
    assert local is not None
    assert local.shortlist(question, expected_commit=_COMMIT) == ("src/core.py",)


@pytest.mark.parametrize(
    "question",
    [
        "Where is readFrame implemented for binary packets?",
        "Which file implements Reader for binary packets?",
    ],
)
def test_source_corroboration_cannot_turn_an_interface_into_an_implementation(question: str):
    path = "src/reader.ts"
    sources = {path: "export interface Reader { readFrame(binaryPackets: string): number }\n"}
    row = _row(path, sources[path])["declarations"][0]
    catalog = _catalog(
        sources,
        declarations=[
            {**row, "name": "Reader", "qualified_name": "src.reader::Reader", "kind": "interface"},
            {**row, "name": "readFrame", "qualified_name": "src.reader::Reader::readFrame"},
        ],
    )
    eager = catalog.with_sources(sources, expected_commit=_COMMIT)
    deferred = catalog.defer_sources(lambda *_: sources, expected_commit=_COMMIT)
    assert eager is not None and deferred is not None
    for client in (catalog, eager, deferred):
        assert client.shortlist(question, expected_commit=_COMMIT) == ()
        assert client.shortlist("Which file declares Reader?", expected_commit=_COMMIT) == (path,)


def test_a_reference_to_an_unresolved_symbol_is_not_its_declaration():
    local = _catalog(_SOURCES).with_sources(_SOURCES, expected_commit=_COMMIT)
    assert local is not None
    for query in ("record_invoice_currency", "Where is record_invoice_currency defined?"):
        assert local.shortlist(query, expected_commit=_COMMIT) == ()


def test_a_constant_in_a_tied_best_passage_can_confirm_the_spelling():
    query = "Where does checkout record the invoice currency when APPLY_CHARGE_LIMIT is set?"
    text = _SOURCES["src/jobs.py"] + "    if apply_charge_limit and APPLY_CHARGE_LIMIT: pass\n"
    sources = {**_SOURCES, "src/jobs.py": text}
    local = _catalog(sources).with_sources(sources, expected_commit=_COMMIT)
    assert local is not None
    assert local.shortlist(query, expected_commit=_COMMIT) == ("src/jobs.py",)


def test_distinct_identifiers_have_a_separate_bound():
    sources = {
        **_SOURCES,
        **{
            f"src/values{i}.py": "def keys():\n    return "
            + ", ".join(f"tag_{i}_{j}" for j in range(17_000))
            for i in range(4)
        },
    }
    catalog = _catalog(sources)
    assert catalog.source_paths
    assert catalog.with_sources(sources, expected_commit=_COMMIT) is None


@pytest.mark.parametrize("path", ["src/.GIT/file.py", "src/Tests/file.py"])
def test_case_insensitive_reserved_paths_are_not_checkout_sources(path):
    sources = {**_SOURCES, path: ""}
    catalog = _catalog(sources)
    assert not catalog.source_paths
    assert catalog.with_sources(sources, expected_commit=_COMMIT) is None


@pytest.mark.parametrize(
    "question",
    [
        "Where does checkout record invoice currency, resume delivery, and round fractional charges?",
        "Where does checkout record invoice currency, resume delivery and round fractional charges?",
        "Where does checkout record invoice currency before rounding fractional charges, as well as resume delivery?",
        "Where does checkout record invoice currency before rounding fractional charges as well as resume delivery?",
        "Where does checkout record invoice currency before rounding fractional charges plus resume delivery?",
        "Where does checkout record invoice currency before rounding fractional charges while resuming delivery?",
        "Where does checkout record invoice currency and round fractional charges before resuming delivery?",
        "Where does checkout record invoice currency and round fractional charges after resuming delivery?",
    ],
)
def test_an_unrelated_list_item_cannot_hide_inside_a_strong_clause(question):
    catalog = _catalog(_SOURCES)
    assert not catalog.shortlist(question, expected_commit=_COMMIT)
    local = catalog.with_sources(_SOURCES, expected_commit=_COMMIT)
    assert local is not None
    assert not local.shortlist(question, expected_commit=_COMMIT)


def test_an_ambiguous_list_item_stays_open():
    sources = {**_SOURCES, "src/other.py": "def retry(): return rounding.fractional_charges()\n"}
    question = "Where does checkout record invoice currency and round fractional charges?"
    catalog = _catalog(sources)
    assert not catalog.shortlist(question, expected_commit=_COMMIT)
    local = catalog.with_sources(sources, expected_commit=_COMMIT)
    assert local is not None
    assert not local.shortlist(question, expected_commit=_COMMIT)


@pytest.mark.parametrize(
    ("question", "expected"),
    [
        ("Where are thumbnails rendered?", ()),
        ("Which file formats thumbnails?", ()),
        ("Where is the lease clock deleted?", ()),
        ("Where is the lease clock reset?", ()),
        ("Is the lease clock deleted?", ()),
        ("Does it delete the lease clock?", ()),
        ("Is the lease clock reset?", ()),
        ("Does it delete the lease clock", ()),
        ("Is the lease clock deleted.", ()),
        ("Can it reset the lease clock", ()),
        ("Can it get the lease clock?", ()),
        ("Does it use the lease clock", ()),
        ("Does it update the lease clock", ("src/jobs.py",)),
        ("Does it update the lease clock?", ("src/jobs.py",)),
        ("Where is the lease clock updated?", ("src/jobs.py",)),
    ],
)
def test_a_report_cannot_supply_the_only_evidence_for_a_location(question, expected):
    sources = {
        "src/jobs.py": "def tick(): return scheduler.update(lease, clock)\n",
        "src/idle.py": "def idle(): pass\n",
    }
    query = "The scheduler updates the lease clock.  " + question
    catalog = _catalog(sources)
    assert not catalog.shortlist(query, expected_commit=_COMMIT)
    for local in (
        catalog.with_sources(sources, expected_commit=_COMMIT),
        catalog.defer_sources(lambda *_: sources, expected_commit=_COMMIT),
    ):
        assert local
        assert local.shortlist(query, expected_commit=_COMMIT) == expected


@pytest.mark.parametrize("opening", ["Please can it", "Please could it", "Can you"])
def test_a_polite_question_before_a_report_still_requires_evidence_for_its_action(opening):
    sources = {
        "src/jobs.py": "def tick(): return scheduler.update(lease, clock)\n",
        "src/idle.py": "def idle(): pass\n",
    }
    local = _catalog(sources).with_sources(sources, expected_commit=_COMMIT)
    assert local
    query = f"{opening} delete the lease clock. The scheduler updates the lease clock."
    assert not local.shortlist(query, expected_commit=_COMMIT)
    assert not local.shortlist(query.replace("delete", "get"), expected_commit=_COMMIT)
    assert local.shortlist(query.replace("delete", "update"), expected_commit=_COMMIT) == (
        "src/jobs.py",
    )


@pytest.mark.parametrize(
    ("report", "question", "body"),
    [
        (
            "The reader decodes the header value.",
            "Where is the header value encoded?",
            "def read(): return reader.decode(header, value)\n",
        ),
        (
            "The cache stores the session state.",
            "Which file restores the session state?",
            "def add(): return cache.store(session, state)\n",
        ),
    ],
)
def test_repeating_the_object_cannot_supply_a_different_action(report, question, body):
    sources = {"src/jobs.py": body, "src/idle.py": "def idle(): pass\n"}
    catalog = _catalog(sources)
    local = catalog.with_sources(sources, expected_commit=_COMMIT)
    assert local
    assert not local.shortlist(question, expected_commit=_COMMIT)
    assert not local.shortlist(report + " " + question, expected_commit=_COMMIT)
    assert not local.shortlist(question[:-1] + ". " + report, expected_commit=_COMMIT)


def test_a_report_can_repeat_an_object_when_the_source_supports_both_actions():
    sources = {
        "src/jobs.py": (
            "def tick(): return scheduler.update(lease, clock)\n"
            "def stop(): return scheduler.delete(lease, clock)\n"
        ),
        "src/idle.py": "def idle(): pass\n",
    }
    local = _catalog(sources).with_sources(sources, expected_commit=_COMMIT)
    assert local
    query = "The scheduler updates the lease clock. Where is the lease clock deleted?"
    assert local.shortlist(query, expected_commit=_COMMIT) == ("src/jobs.py",)
    assert not local.shortlist(query.replace("deleted", "reset"), expected_commit=_COMMIT)


@pytest.mark.parametrize(
    "request_text", ["Find the definition", "Show the declaration", "Locate the definition"]
)
def test_a_repeated_subject_keeps_the_definition_check_out_of_the_source_terms(request_text):
    sources = {
        "src/jobs.py": "def readFrame(): return decode(binary, packets)\n",
        "src/idle.py": "def idle(): pass\n",
    }
    local = _catalog(sources).with_sources(sources, expected_commit=_COMMIT)
    assert local
    query = f"{request_text} of readFrame for binary packets. It decodes binary packets."
    assert local.shortlist(query, expected_commit=_COMMIT) == ("src/jobs.py",)


def test_a_report_cannot_break_a_tie_for_the_requested_operation():
    sources = {
        "src/jobs.py": "def tick(): return scheduler.update(lease, clock)\n",
        "src/other.py": "def adjust(): return update(lease, clock)\n",
    }
    query = "The scheduler updates the lease clock. Where is the lease clock updated?"
    local = _catalog(sources).with_sources(sources, expected_commit=_COMMIT)
    assert local
    assert not local.shortlist(query, expected_commit=_COMMIT)


@pytest.mark.parametrize("order", ["Before", "After"])
@pytest.mark.parametrize(
    "rest",
    [
        "rounding fractional charges, where does checkout record invoice currency?",
        "a temporary outage. Where does the pending notification queue resume delivery?",
        "outage. Where does the pending notification queue resume delivery?",
    ],
)
def test_a_leading_event_cannot_establish_execution_order(order, rest):
    question = f"{order} {rest}"
    catalog = _catalog(_SOURCES)
    assert not catalog.source_paths_for(question, expected_commit=_COMMIT)
    local = catalog.with_sources(_SOURCES, expected_commit=_COMMIT)
    assert local
    assert not local.shortlist(question, expected_commit=_COMMIT)


@pytest.mark.parametrize(
    "question",
    [
        "Which file defines Checkout for recording invoice currency before rounding fractional charges?",
        "Where does Checkout record invoice currency before rounding fractional charges?",
        "Checkout records invoice currency before rounding fractional charges",
    ],
)
def test_capitalized_declarations_outweigh_normalized_source_words(question):
    sources = {**_SOURCES, "src/other.py": "def Checkout(): pass\n"}
    catalog = _catalog(sources)
    assert not catalog.shortlist(question, expected_commit=_COMMIT)
    local = catalog.with_sources(sources, expected_commit=_COMMIT)
    assert local is not None
    assert not local.shortlist(question, expected_commit=_COMMIT)


@pytest.mark.parametrize(
    "question",
    [
        "Where is record_invoice_currency defined for fractional charges?",
        "Where is record_invoice_currency implemented for fractional charges?",
        "Show the declaration of record_invoice_currency for fractional charges",
        "Which file defines Checkout for recording invoice currency before rounding fractional charges?",
        "Which file contains the record_invoice_currency function for rounding fractional charges?",
    ],
)
def test_context_cannot_supply_a_missing_declaration(question):
    catalog = _catalog(_SOURCES)
    assert not catalog.shortlist(question, expected_commit=_COMMIT)
    local = catalog.with_sources(_SOURCES, expected_commit=_COMMIT)
    assert local is not None
    assert not local.shortlist(question, expected_commit=_COMMIT)


@pytest.mark.parametrize(
    ("name", "question"),
    [
        (
            "Checkout",
            "Which file defines Checkout for recording invoice currency before rounding fractional charges?",
        ),
        (
            "record_invoice_currency",
            "Where is record_invoice_currency defined for fractional charges?",
        ),
        (
            "refund",
            "Where is refund defined for recording invoice currency before rounding fractional charges?",
        ),
    ],
)
def test_matching_declarations_can_still_support_definition_questions(name, question):
    sources = {
        **_SOURCES,
        "src/jobs.py": _SOURCES["src/jobs.py"].replace("process_order", name),
    }
    catalog = _catalog(sources)
    assert not catalog.shortlist(question, expected_commit=_COMMIT)
    local = catalog.with_sources(sources, expected_commit=_COMMIT)
    assert local is not None
    assert local.shortlist(question, expected_commit=_COMMIT) == ("src/jobs.py",)
    rival = {**sources, "src/other.py": f"def {name}(): pass\n"}
    ambiguous = _catalog(rival).with_sources(rival, expected_commit=_COMMIT)
    assert ambiguous is not None
    assert not ambiguous.shortlist(question, expected_commit=_COMMIT)


@pytest.mark.parametrize("padding", ["\r\n", " " * 256])
def test_source_questions_use_the_catalog_whitespace_rules(padding):
    local = _catalog(_SOURCES).with_sources(_SOURCES, expected_commit=_COMMIT)
    assert local is not None
    assert local.shortlist(padding + _CHARGE + padding, expected_commit=_COMMIT) == ("src/jobs.py",)
    assert not local.shortlist(_CHARGE.replace("invoice ", "invoice\n"), expected_commit=_COMMIT)


@pytest.mark.parametrize(
    "condition",
    [
        "before it resumes delivery",
        "after the queue resumes delivery",
        "before delivery resumes",
        "when the queue resumes delivery",
        "once it resumes delivery",
        "until delivery resumes",
        "if delivery resumes",
        "after delivery",
        "during delivery",
        "as it resumes delivery",
        "to resume delivery",
        "unless there is an outage",
        "unless there is a delay",
        "in case of an outage",
        "provided there is an outage",
        "assuming there is an outage",
        "on an outage",
    ],
)
def test_a_second_action_needs_its_own_source_support(condition):
    question = f"Where does checkout record invoice currency {condition}?"
    catalog = _catalog(_SOURCES)
    assert not catalog.shortlist(question, expected_commit=_COMMIT)
    local = catalog.with_sources(_SOURCES, expected_commit=_COMMIT)
    assert local is not None
    assert not local.shortlist(question, expected_commit=_COMMIT)


@pytest.mark.parametrize(
    "question",
    [
        "Where is refund for checkout invoice currency?",
        "Where does checkout record invoice currency to resume delayed delivery?",
        "Where does checkout record invoice currency to resume delivery?",
        "Where does checkout record invoice currency to resume?",
        "Where does checkout record invoice currency via the queue?",
        "Where does checkout record the temporary invoice currency?",
    ],
)
def test_any_query_word_found_only_in_another_source_blocks_the_suggestion(question: str) -> None:
    sources = {**_SOURCES, "src/other.py": "def refund(): pass\n"}
    catalog = _catalog(sources)
    assert not catalog.shortlist(question, expected_commit=_COMMIT)
    local = catalog.with_sources(sources, expected_commit=_COMMIT)
    assert local is not None
    assert not local.shortlist(question, expected_commit=_COMMIT)


def test_an_unknown_adjective_alone_does_not_point_to_another_source() -> None:
    local = _catalog(_SOURCES).with_sources(_SOURCES, expected_commit=_COMMIT)
    assert local is not None
    question = "Where does checkout record international invoice currency?"
    assert local.shortlist(question, expected_commit=_COMMIT) == ("src/jobs.py",)


@pytest.mark.parametrize(
    "question",
    [
        "Where can I record the invoice currency before rounding fractional charges?",
        "Where does the checkout record invoice currency before rounding fractional charges?",
        "A checkout can record invoice currency before rounding fractional charges.",
    ],
)
def test_an_article_pronoun_or_verb_can_introduce_a_source_question(question: str) -> None:
    for extra in ("", "def I(): pass\n", "def A(): pass\n"):
        sources = {**_SOURCES, "src/other.py": extra}
        catalog = _catalog(sources)
        assert not catalog.shortlist(question, expected_commit=_COMMIT)
        local = catalog.with_sources(sources, expected_commit=_COMMIT)
        assert local is not None
        assert local.shortlist(question, expected_commit=_COMMIT) == ("src/jobs.py",)


@pytest.mark.parametrize(
    "question",
    [
        "Where does the refund record store invoice currency?",
        "Does the refund record contain invoice currency?",
        "Where is the customer refund record containing invoice currency?",
        "Where does refund record invoice currency?",
        "Where does the cart handle invoice currency before rounding fractional charges?",
    ],
)
def test_the_subject_of_a_question_must_also_have_source_support(question: str) -> None:
    local = _catalog(_SOURCES).with_sources(_SOURCES, expected_commit=_COMMIT)
    assert local is not None
    assert not local.shortlist(question, expected_commit=_COMMIT)


@pytest.mark.parametrize("flag", ["A", "I", "B"])
def test_a_single_letter_in_a_flag_check_is_not_an_article_or_pronoun(flag: str) -> None:
    body = _SOURCES["src/jobs.py"].replace(
        "    currency =", "    if ENABLED.is_set(): pass\n    currency ="
    )
    sources = {
        **_SOURCES,
        "src/jobs.py": body,
        "src/settings.py": f"def tune():\n    {flag} = True\n    return {flag}\n",
    }
    local = _catalog(sources).with_sources(sources, expected_commit=_COMMIT)
    assert local is not None
    for preface in ("Where does checkout", "Where can I"):
        question = f"{preface} record the invoice currency when {flag} is set?"
        assert not local.shortlist(question, expected_commit=_COMMIT)
    question = f"Where does checkout record invoice currency using {flag}?"
    assert not local.shortlist(question, expected_commit=_COMMIT)


def test_a_purpose_or_target_needs_support_even_when_its_words_are_missing_or_shared() -> None:
    sources = {
        **_SOURCES,
        "src/jobs.py": _SOURCES["src/jobs.py"] + "    refund()\n",
        "src/other.py": "def refund(): pass\n",
    }
    local = _catalog(sources).with_sources(sources, expected_commit=_COMMIT)
    assert local is not None
    for question in (
        "Where is refund for checkout invoice currency?",
        "Where is rebate for checkout invoice currency?",
        "Where does checkout record invoice currency to finalize purchases?",
        "Where does checkout record invoice currency for scheduled settlement?",
    ):
        assert not local.shortlist(question, expected_commit=_COMMIT)


@pytest.mark.parametrize(
    "question",
    [
        "Where is refund defined for Checkout invoice currency?",
        "Where is refund implemented for Checkout invoice currency?",
        "Which file declares refund for Checkout invoice currency?",
        "Show the definition of refund for Checkout invoice currency",
        "Where does Checkout implement refund for invoice currency?",
        "Where is refund in Checkout defined for invoice currency?",
        "Where is the refund method on Checkout for invoice currency?",
        "Which file contains the refund method on Checkout for invoice currency?",
        "Which file contains the refund function for recording invoice currency before rounding fractional charges?",
        "What about the refund class on Checkout for invoice currency?",
        "Which file contains the refund procedure on Checkout for invoice currency?",
        "Which file holds the refund routines on Checkout for invoice currency?",
        "Where can I see the refund record on Checkout for invoice currency?",
        "Which file contains the refund record with checkout invoice currency?",
        "Where is the refund record containing invoice currency?",
        "Where can I see the refund interface on Checkout for invoice currency?",
    ],
)
@pytest.mark.parametrize("other", ["def refund(): pass\n", ""])
def test_the_contextual_name_cannot_stand_in_for_the_requested_declaration(question, other):
    sources = {
        **_SOURCES,
        "src/jobs.py": _SOURCES["src/jobs.py"].replace("process_order", "Checkout"),
        "src/other.py": other,
    }
    catalog = _catalog(sources)
    assert not catalog.shortlist(question, expected_commit=_COMMIT)
    local = catalog.with_sources(sources, expected_commit=_COMMIT)
    assert local is not None
    assert not local.shortlist(question, expected_commit=_COMMIT)


_TWO_STEPS = (
    "Where does checkout record the invoice currency "
    "and where does the notification queue resume delivery?"
)
_PAIR = ("src/jobs.py", "src/worker.py")
_QUEUE = {
    _PAIR[0]: _SOURCES[_PAIR[0]].replace("process_order", "write_invoice"),
    _PAIR[1]: _SOURCES[_PAIR[1]].replace("flush", "send_notification"),
    "src/empty.py": "def cache():\n    pass\n",
}


def test_source_planning_checks_that_the_live_pair_can_fit() -> None:
    only = _catalog({_PAIR[0]: _QUEUE[_PAIR[0]]})
    assert not only.source_paths_for(_TWO_STEPS, expected_commit=_COMMIT)
    assert only.source_paths_for(_CHARGE, expected_commit=_COMMIT) == (_PAIR[0],)
    catalog = _catalog(_QUEUE)
    assert catalog.source_paths_for("Find two files. " + _TWO_STEPS, expected_commit=_COMMIT)
    assert not catalog.source_paths_for("Find three files. " + _TWO_STEPS, expected_commit=_COMMIT)


@pytest.mark.parametrize(
    "query",
    [
        _TWO_STEPS.replace("the notification queue resume delivery", "it run"),
        _TWO_STEPS.replace("the notification queue resume delivery", "checkout record the invoice"),
        "Where does write_invoice retry?",
    ],
)
def test_source_planning_stops_when_the_question_cannot_supply_the_terms(query: str) -> None:
    assert not _catalog(_QUEUE).source_paths_for(query, expected_commit=_COMMIT)


def _preview(
    paths: tuple[str, ...] = _PAIR, *, sources: dict[str, str] | None = None
) -> dict[str, Any]:
    sources = _QUEUE if sources is None else sources
    return {
        "as_of": {"status": "fresh", "commit": _COMMIT},
        "retrieval_risk": "low",
        "results": [
            {
                "namespace": "code-a",
                "path": path,
                "symbol": _row(path, sources[path])["declarations"][0]["qualified_name"],
                "via": "both",
                "body": "1\t" + sources[path].splitlines()[0] + "\n",
                "granularity": "preview",
                "elided": False,
                "next": "code.read expected_commit=" + _COMMIT,
                "start_line": 1,
                "end_line": 1,
                "kind": "function",
            }
            for path in paths
        ],
    }


_FILENAME_TRACE = (
    "Trace a shipment filename ending in v2.v3-east-weekly.csv from the code that "
    "writes the invoice total to the code that sends a notification to the delivery queue."
)
_SHIPMENT = {
    _PAIR[0]: (
        "def write_invoice(shipment):\n"
        "    from .worker import send_notification\n"
        "    total = shipment.invoice_total()\n"
        "    return send_notification(total)\n"
    ),
    _PAIR[1]: "def send_notification(total):\n    return delivery_queue.notify(total)\n",
    "src/empty.py": "def cache(): pass\n",
}


@pytest.mark.parametrize(
    ("query", "links", "other", "expected"),
    [
        (_FILENAME_TRACE, [[0, 1, 0, "calls"]], "", _PAIR),
        (_FILENAME_TRACE.replace("a shipment ", ""), [[0, 1, 0, "calls"]], "", _PAIR),
        (_FILENAME_TRACE.replace("a shipment ", " "), [[0, 1, 0, "calls"]], "", _PAIR),
        (_FILENAME_TRACE.replace("ending in", "like"), [[0, 1, 0, "calls"]], "", _PAIR),
        (_FILENAME_TRACE, [], "", ()),
        (_FILENAME_TRACE.replace("filename ending in", "value"), [[0, 1, 0, "calls"]], "", ()),
        (
            _FILENAME_TRACE.replace("v2.v3-east-weekly.csv", "service.emit"),
            [[0, 1, 0, "calls"]],
            "",
            (),
        ),
        (
            _FILENAME_TRACE.replace("total to", "total in weekly.csv to"),
            [[0, 1, 0, "calls"]],
            "",
            (),
        ),
        (
            _FILENAME_TRACE.replace("writes the invoice", "computes the shipment"),
            [[0, 1, 0, "calls"]],
            "",
            (),
        ),
        (
            _FILENAME_TRACE.replace("sends a notification", "adds an item"),
            [[0, 1, 0, "calls"]],
            "",
            (),
        ),
        (
            _FILENAME_TRACE.replace(".csv", ".py"),
            [[0, 1, 0, "calls"]],
            "src/v2.v3-east-weekly.py",
            (),
        ),
        (_FILENAME_TRACE, [[0, 1, 0, "calls"]], "src/weekly.py", ()),
        (
            _FILENAME_TRACE.replace("v2.v3-east-weekly", "daily-sales"),
            [[0, 1, 0, "calls"]],
            "src/daily-sales.py",
            (),
        ),
    ],
)
async def test_a_filename_example_needs_an_independent_call(query, links, other, expected):
    from unittest.mock import Mock

    sources = dict(_SHIPMENT)
    if other:
        sources[other] = "def csv(): pass\n"
    catalog = _catalog(sources, links=links)
    read = Mock(return_value=sources)
    lazy = catalog.defer_sources(read, expected_commit=_COMMIT)
    local = catalog.with_sources(sources, expected_commit=_COMMIT)
    assert local and lazy
    preview = _preview(sources=sources)
    assert not local._check_preview(query, "org", "code-b", preview)
    stale = dict(preview, as_of={"status": "fresh", "commit": "f" * 40})
    assert not await lazy._check_preview(query, "org", "code-a", stale)
    read.assert_not_called()
    assert local._check_preview(query, "org", "code-a", preview) == expected
    assert await lazy._check_preview(query, "org", "code-a", preview) == expected
    assert read.call_count == int(bool(expected))


@pytest.mark.parametrize("count", [1, 2])
def test_a_filename_example_cannot_hide_a_nested_function_or_an_incomplete_scope(count):
    sources = {**_SHIPMENT, "src/tool.js": "function sales() {\n function csv() {}\n}\n"}
    catalog = _catalog(sources, links=[[0, 1, 0, "calls"]], nested=count)
    if count == 1:
        assert catalog.shortlist("sales.csv", expected_commit=_COMMIT) == ("src/tool.js",)
    else:
        assert catalog._locals is None
    local = catalog.with_sources(sources, expected_commit=_COMMIT)
    assert local is not None
    question = _FILENAME_TRACE.replace("v2.v3-east-weekly", "daily-sales")
    assert not local._check_preview(question, "org", "code-a", _preview(sources=sources))


@pytest.mark.parametrize("label", ["FileName", "metadata.filename"])
def test_a_filename_label_cannot_hide_a_named_declaration(label):
    name = label.split(".")[-1]
    sources = {**_SHIPMENT, "src/metadata.py": f"def {name}(): pass\n"}
    catalog = _catalog(sources, links=[[0, 1, 0, "calls"]])
    local = catalog.with_sources(sources, expected_commit=_COMMIT)
    assert local is not None
    question = _FILENAME_TRACE.replace("filename", label)
    assert not local._check_preview(question, "org", "code-a", _preview(sources=sources))


@pytest.mark.parametrize("label", ["filename", "file name"])
@pytest.mark.parametrize(("caller", "expected"), [("write_name", ()), ("write_filename", _PAIR)])
def test_a_filename_has_the_same_meaning_with_or_without_a_space(label, caller, expected):
    sources = {**_SHIPMENT, _PAIR[0]: _SHIPMENT[_PAIR[0]].replace("write_invoice", caller)}
    catalog = _catalog(sources, links=[[0, 1, 0, "calls"]])
    local = catalog.with_sources(sources, expected_commit=_COMMIT)
    assert local is not None
    question = _FILENAME_TRACE.replace("filename", label)
    assert local._check_preview(question, "org", "code-a", _preview(sources=sources)) == expected


async def test_a_filename_on_the_target_side_cannot_name_the_caller():
    from unittest.mock import Mock

    sources = {
        **_SHIPMENT,
        _PAIR[0]: (
            "def write_filename(shipment):\n"
            "    from .worker import send_notification\n"
            "    return send_notification(shipment.filename)\n"
        ),
    }
    question = (
        "Trace a shipment from the code that writes the invoice amount to the code "
        "that sends a notification for a filename ending in daily-sales.csv."
    )
    read = Mock(return_value=sources)
    catalog = _catalog(sources, links=[[0, 1, 0, "calls"]])
    local = catalog.with_sources(sources, expected_commit=_COMMIT)
    lazy = catalog.defer_sources(read, expected_commit=_COMMIT)
    assert local and lazy
    preview = _preview(sources=sources)
    assert not local._check_preview(question, "org", "code-a", preview)
    assert not await lazy._check_preview(question, "org", "code-a", preview)
    read.assert_not_called()


def test_a_filename_label_cannot_name_the_caller():
    sources = {
        **_SHIPMENT,
        _PAIR[0]: (
            "def filename_ending(shipment):\n"
            "    from .worker import send_notification\n"
            "    return send_notification(shipment)\n"
        ),
    }
    catalog = _catalog(sources, links=[[0, 1, 0, "calls"]])
    local = catalog.with_sources(sources, expected_commit=_COMMIT)
    assert local is not None
    assert not local._check_preview(_FILENAME_TRACE, "org", "code-a", _preview(sources=sources))


def test_a_filename_example_cannot_choose_between_calls_or_reverse_them():
    sources = dict(_SHIPMENT, **{"src/other.py": "def send_alert(total): pass\n"})
    preview = _preview(sources=sources)
    for files, links in [
        (sources, [[0, 1, 0, "calls"], [0, 3, 0, "calls"]]),
        (dict(reversed(list(sources.items()))), [[0, 3, 0, "calls"]]),
        ({_PAIR[1]: sources[_PAIR[1]], **sources}, [[0, 1, 0, "calls"]]),
    ]:
        catalog = _catalog(files, links=links)
        local = catalog.with_sources(files, expected_commit=_COMMIT)
        assert local is not None
        assert not local._check_preview(_FILENAME_TRACE, "org", "code-a", preview)


@pytest.mark.parametrize(
    ("name", "intro", "expected"),
    [
        ("Trace", "Trace how checkout works. ", _PAIR),
        ("For", "For a pending invoice, ", _PAIR),
        ("Explain", "Explain what checkout does. ", _PAIR),
        ("With", "With the queue enabled, ", _PAIR),
        ("Trace", "Trace how Trace works. ", ()),
        ("For", "Show how For handles invoices. ", ()),
        ("With", "With the With helper, ", ()),
        ("Trace", "Trace records the invoice. ", ()),
        ("Trace", "Trace.jobs records the invoice. ", ()),
        ("Checkout", "For a Checkout invoice, ", ()),
    ],
)
async def test_only_a_grammatical_opening_can_share_a_name_outside_the_pair(name, intro, expected):
    from unittest.mock import Mock

    sources = _QUEUE | {"src/other.py": f"def {name}(): pass\n"}
    read = Mock(return_value=sources)
    local = _catalog(sources).defer_sources(read, expected_commit=_COMMIT)
    assert local is not None
    assert await local._check_preview(intro + _TWO_STEPS, "org", "code-a", _preview()) == expected
    assert read.call_count == int(bool(expected))


def test_deferred_reader_checks_the_commit_before_loading_any_source() -> None:
    from unittest.mock import Mock

    catalog = _catalog(_SOURCES)
    read = Mock(return_value=_SOURCES)
    assert catalog.defer_sources(read, expected_commit="b" * 40) is None
    assert _catalog(_SOURCES, size_bytes=None).defer_sources(read, expected_commit=_COMMIT) is None
    local = catalog.defer_sources(read, expected_commit=_COMMIT)
    assert local is not None
    assert not local.shortlist(_CHARGE, expected_commit="b" * 40)
    assert not local.shortlist("Where is a test for process_order?", expected_commit=_COMMIT)
    assert local.shortlist("process_order", expected_commit=_COMMIT) == (_PAIR[0],)
    read.assert_not_called()
    assert local.shortlist(_CHARGE, expected_commit=_COMMIT) == (_PAIR[0],)
    assert local.shortlist(_RETRY, expected_commit=_COMMIT) == (_PAIR[1],)
    assert not local.shortlist(_CHARGE, expected_commit="b" * 40)
    read.assert_called_once_with(_COMMIT, tuple(_SOURCES))


async def test_deferred_reader_reuses_the_only_live_preview_and_the_whole_checkout() -> None:
    from threading import get_ident
    from unittest.mock import AsyncMock, Mock

    from loom.code import CodeClient
    from loom.file_selection import preview_request

    loop_thread = get_ident()
    reads = []

    def read(commit: str, paths: tuple[str, ...]) -> dict[str, str]:
        assert get_ident() != loop_thread
        reads.append((commit, paths))
        return _QUEUE

    local = _catalog(_QUEUE).defer_sources(read, expected_commit=_COMMIT)
    assert local is not None
    assert not local.shortlist(_TWO_STEPS, expected_commit=_COMMIT)
    assert not reads
    agent = Mock(org="org")
    client = CodeClient(agent)
    for pair in (_PAIR, _PAIR[::-1]):
        preview = _preview(pair + ("src/empty.py",))
        agent.transport.post = AsyncMock(return_value=preview)
        result = await client.file_selection(_TWO_STEPS, namespace="code-a", sources=local)
        assert result.preview is preview and result.shortlist == pair
        agent.transport.post.assert_awaited_once_with(
            "/v1/code.search",
            {"org": "org", "namespace": "code-a", **preview_request(_TWO_STEPS)},
        )
    assert reads == [(_COMMIT, tuple(_QUEUE))]


@pytest.mark.parametrize("denied", [False, True])
async def test_overlapping_pair_lookups_share_a_failed_read_then_retry(denied, monkeypatch):
    import asyncio
    from contextvars import ContextVar
    from threading import Event
    from unittest.mock import AsyncMock, Mock

    from loom.code import CodeClient

    loop = asyncio.get_running_loop()
    submitted = Mock(wraps=loop.run_in_executor)
    monkeypatch.setattr(loop, "run_in_executor", submitted)
    started, release = asyncio.Event(), Event()
    marker = ContextVar("marker", default="")
    reads = []

    def read(commit, paths):
        reads.append(marker.get())
        if len(reads) == 1:
            loop.call_soon_threadsafe(started.set)
            assert release.wait(timeout=10)
            if denied:
                raise PermissionError("denied")
            return {}
        return _QUEUE

    local = _catalog(_QUEUE).defer_sources(read, expected_commit=_COMMIT)
    agent = Mock(org="org")
    agent.transport.post = AsyncMock(return_value=_preview())
    client = CodeClient(agent)

    async def lookup():
        result = await client.file_selection(_TWO_STEPS, namespace="code-a", sources=local)
        return result.shortlist

    marker.set("first")
    tasks = [asyncio.create_task(lookup()) for _ in range(4)]
    try:
        await asyncio.wait_for(started.wait(), timeout=10)
        assert agent.transport.post.await_count == 4
        if not denied:
            # Cancel the first caller too. The fourth still needs the original read.
            for task in tasks[:3]:
                task.cancel()
            await asyncio.gather(*tasks[:3], return_exceptions=True)
    finally:
        release.set()
    results = await asyncio.gather(*tasks, return_exceptions=True)
    assert reads == ["first"]
    assert submitted.call_count == 1
    if denied:
        assert all(isinstance(error, PermissionError) for error in results)
    else:
        assert all(task.cancelled() for task in tasks[:3])
        assert results[3] == ()
    marker.set("next")
    assert await lookup() == _PAIR
    assert await lookup() == _PAIR
    assert reads == ["first", "next"]


async def test_exhausted_reader_reports_the_error_without_stranding_a_waiter() -> None:
    import asyncio
    from unittest.mock import Mock

    read = Mock(side_effect=[StopIteration(), StopIteration(), _QUEUE])
    local = _catalog(_QUEUE).defer_sources(read, expected_commit=_COMMIT)
    assert local is not None
    with pytest.raises(StopIteration):
        local.shortlist(_CHARGE, expected_commit=_COMMIT)
    with pytest.raises(RuntimeError) as failure:
        await asyncio.wait_for(
            local._check_preview(_TWO_STEPS, "org", "code-a", _preview()), timeout=2
        )
    assert isinstance(failure.value.__cause__, StopIteration)
    assert await local._check_preview(_TWO_STEPS, "org", "code-a", _preview()) == _PAIR


async def test_deferred_pair_still_requires_a_complete_read_and_source_agreement() -> None:
    from unittest.mock import AsyncMock, Mock

    from loom.code import CodeClient

    rival = _QUEUE | {"src/other.py": _QUEUE[_PAIR[1]]}
    read = Mock(side_effect=[_QUEUE, PermissionError("denied"), rival])
    local = _catalog(rival).defer_sources(read, expected_commit=_COMMIT)
    assert local is not None
    agent = Mock(org="org")
    agent.transport.post = AsyncMock(return_value=_preview())
    client = CodeClient(agent)

    async def lookup() -> tuple[str, ...]:
        result = await client.file_selection(_TWO_STEPS, namespace="code-a", sources=local)
        return result.shortlist

    assert not await lookup()  # One file is missing.
    with pytest.raises(PermissionError, match="denied"):
        await lookup()
    assert not await lookup()  # The other file ties for second place.
    assert read.call_count == agent.transport.post.await_count == 3


@pytest.mark.parametrize("reason", ["via", "owner", "stale", "commit", "org", "scope", "outside"])
async def test_rejected_live_pair_never_reads_the_checkout(reason: str) -> None:
    from unittest.mock import AsyncMock, Mock

    from loom.code import CodeClient

    query = _TWO_STEPS
    sources = dict(_QUEUE)
    preview = _preview()
    namespace = "code-a"
    agent = Mock(org="org")
    if reason == "via":
        preview["results"][1]["via"] = "lexical"
    elif reason == "owner":
        sources["src/other.py"] = "def Checkout(): pass\n"
        query = query.replace("checkout", "Checkout")
    elif reason == "stale":
        preview["as_of"]["page_fallback"] = True
    elif reason == "commit":
        preview["as_of"]["commit"] = "c" * 40
        for row in preview["results"]:
            row["next"] = "code.read expected_commit=" + "c" * 40
    elif reason == "org":
        agent.org = "other"
    elif reason == "scope":
        namespace = "code-b"
        for row in preview["results"]:
            row["namespace"] = namespace
    else:
        preview = _preview(tuple(_QUEUE))
        del sources["src/empty.py"]
    catalog = _catalog(sources)
    assert catalog.source_paths_for(query, expected_commit=_COMMIT)
    read = Mock(return_value=sources)
    local = catalog.defer_sources(read, expected_commit=_COMMIT)
    assert local is not None
    assert not local.shortlist(query, expected_commit=_COMMIT)
    agent.transport.post = AsyncMock(return_value=preview)
    result = await CodeClient(agent).file_selection(query, namespace=namespace, sources=local)
    assert not result.shortlist and result.preview is preview
    agent.transport.post.assert_awaited_once()
    read.assert_not_called()


async def _select(
    preview: dict[str, Any],
    query: str = _TWO_STEPS,
    sources: dict[str, str] = _QUEUE,
    *,
    org: str = "org",
    linked: bool = False,
    namespace: str = "code-a",
) -> tuple[str, ...]:
    from unittest.mock import AsyncMock, Mock

    from loom.code import CodeClient

    catalog = _catalog(sources)
    if linked:
        files = [_row(path, text) | {"links": []} for path, text in sources.items()]
        for entry in files:
            text = sources[entry["path"]]
            if "\ndef " in text:
                line = text.splitlines()[-1]
                extra = _row(entry["path"], line)["declarations"][0]
                extra["start_line"] = extra["end_line"] = len(text.splitlines())
                entry["declarations"].append(extra)
        files[0]["links"] = [[0, 1, 0, "calls"]]
        extended = from_files(
            "org",
            "code-a",
            {
                "files": files,
                "total": len(files),
                "truncated": False,
                "as_of": {"status": "fresh", "commit": _COMMIT},
            },
            include_links=True,
        )
        assert extended is not None and extended._links
        catalog = extended
    local = catalog.with_sources(sources, expected_commit=_COMMIT)
    assert local is not None
    agent = Mock(org=org)
    agent.transport.post = AsyncMock(return_value=preview)
    result = await CodeClient(agent).file_selection(query, namespace=namespace, sources=local)
    assert result.preview is preview
    request = agent.transport.post.await_args.args[1]
    assert request["query"] == query and "sources" not in request
    assert result.path is None
    agent.transport.post.assert_awaited_once()
    return result.shortlist


@pytest.mark.parametrize(
    "question",
    [
        _TWO_STEPS,
        "Follow the invoice currency from checkout through the pending notification queue.",
        "Show where checkout records the invoice currency and where the notification queue resumes delivery.",
    ],
)
async def test_deferred_source_preserves_a_pair_confirmed_only_after_live_search(
    question: str,
) -> None:
    catalog = _catalog(_QUEUE)
    assert not catalog.shortlist(question, expected_commit=_COMMIT)
    assert catalog.source_paths_for(question, expected_commit=_COMMIT) == tuple(_QUEUE)
    assert not catalog.source_paths_for(question, expected_commit="b" * 40)
    assert await _select(_preview(), question) == _PAIR


@pytest.mark.parametrize(
    "question",
    [
        _TWO_STEPS,
        "Show where checkout records the invoice currency and where the notification queue resumes delivery.",
        "Trace a checkout from recording the invoice currency to resuming notification delivery.",
        "Follow the invoice currency from checkout through the pending notification queue.",
    ],
)
async def test_live_preview_and_source_ranking_agree_on_two_files(question: str) -> None:
    assert await _select(_preview(), question) == _PAIR
    reverse = _PAIR[::-1] + ("src/empty.py",)
    assert await _select(_preview(reverse), question) == _PAIR[::-1]


@pytest.mark.parametrize(
    "question",
    [
        "Find three files. " + _TWO_STEPS,
        "Where does checkout record the invoice currency?",
        "Show where checkout records the invoice currency and where the queue resumes delivery.",
        _TWO_STEPS + " Where is the shipping label?",
        _TWO_STEPS[:-1] + ". What validates the shipping label?",
        "Show where checkout records the invoice currency and where the notification queue resumes delivery. Why is shipping delayed?",
        _TWO_STEPS[:-1] + " and how do I disable it?",
        _TWO_STEPS.replace("checkout", "unknown.module checkout"),
        _TWO_STEPS.replace("and where", "or where"),
        _TWO_STEPS.replace("does checkout", "doesn't checkout"),
        _TWO_STEPS.replace("does checkout", "doesn’t checkout"),
        _TWO_STEPS.replace("does checkout", "does not checkout"),
        _TWO_STEPS.replace("does checkout", "can't checkout"),
        _TWO_STEPS.replace("does checkout", "can’t checkout"),
        _TWO_STEPS.replace("does checkout", "cannot checkout"),
        _TWO_STEPS.replace("notification queue", "test notification queue"),
        _TWO_STEPS.replace("resume delivery", "resume delivery without locks"),
        _TWO_STEPS.replace("the notification queue resume delivery", "it run"),
        _TWO_STEPS.replace("the notification queue resume delivery", "a printer load paper"),
        _TWO_STEPS.replace("the notification queue resume delivery", "checkout record the invoice"),
        _TWO_STEPS.replace("the notification queue", "cache_data and the notification queue"),
        "Explain Query.where and WHERE clauses in checkout and notification delivery.",
        "Follow the checkout invoice currency and resume notification delivery.",
        "Where " * 48 + _TWO_STEPS,
    ],
)
async def test_a_pair_needs_two_supported_requests(question: str) -> None:
    assert not await _select(_preview(), question)


async def test_source_confirmation_stays_in_one_scope_revision_and_live_ranking() -> None:
    assert not await _select(_preview(), org="other")
    preview = _preview()
    for row in preview["results"]:
        row["namespace"] = "code-b"
    assert not await _select(preview, namespace="code-b")
    preview = _preview()
    preview["as_of"]["commit"] = "c" * 40
    for row in preview["results"]:
        row["next"] = "code.read expected_commit=" + "c" * 40
    assert not await _select(preview)
    for change in ({"degraded": True}, {"retrieval_risk": "high"}, {"partial": True}):
        assert not await _select(_preview() | change)
    preview = _preview()
    preview["results"][1]["via"] = "lexical"
    assert not await _select(preview)
    assert not await _select(_preview(_PAIR[:1]))
    assert not await _select(_preview((_PAIR[0], "src/empty.py", _PAIR[1])))
    assert not await _select(
        _preview(_PAIR + ("src/empty.py",)), sources=dict(list(_QUEUE.items())[:2])
    )


async def test_a_caller_repeating_the_whole_request_cannot_supply_both_ends() -> None:
    duplicate = _QUEUE | {_PAIR[0]: _QUEUE[_PAIR[0]] + _QUEUE[_PAIR[1]]}
    assert not await _select(_preview(), sources=duplicate)
    rival = _QUEUE | {"src/other.py": _QUEUE[_PAIR[1]]}
    assert not await _select(_preview(), sources=rival)


async def test_only_a_relevant_link_can_confirm_two_files_repeating_the_same_terms() -> None:
    shared = "    # Checkout record invoice currency and notification queue resume delivery.\n"
    sources = {k: v + shared for k, v in _QUEUE.items() if k in _PAIR}
    assert not await _select(_preview(), sources=sources)
    assert await _select(_preview(), sources=sources, linked=True) == _PAIR
    unrelated = {
        _PAIR[0]: sources[_PAIR[0]].replace("write_invoice", "send_batch")
        + "def write_invoice(): pass\n",
        _PAIR[1]: sources[_PAIR[1]].replace("send_notification", "flush")
        + "def send_notification(): pass\n",
    }
    assert not await _select(_preview(), sources=unrelated, linked=True)
    unrelated[_PAIR[0]] = unrelated[_PAIR[0]].replace("send_batch", "fetch_invoice_logo")
    preview = _preview()
    for row in preview["results"]:
        source = unrelated[row["path"]]
        row["symbol"] = _row(row["path"], source)["declarations"][0]["qualified_name"]
        row["body"] = "1\t" + source.splitlines()[0] + "\n"
    assert not await _select(preview, sources=unrelated, linked=True)


@pytest.mark.parametrize(
    "target",
    [
        "`Refund`",
        "Refund",
        "REFUND",
        "`refund`",
        "refund_work",
        "RefundWork",
    ],
)
async def test_preview_pair_cannot_ignore_a_named_declaration_in_another_file(target: str) -> None:
    sources = _QUEUE | {"src/other.py": f"def {target.strip('`')}(): pass\n"}
    query = _TWO_STEPS.replace("checkout", target)
    assert not await _select(_preview(), query, sources)


@pytest.mark.parametrize("word", ["`missing`", "`Refund`", "refund"])
async def test_preview_pair_does_not_identify_a_missing_definition(word: str) -> None:
    question = _TWO_STEPS.replace("does checkout", f"is {word} defined for checkout")
    assert not await _select(_preview(), question)


@pytest.mark.parametrize(
    "spelling",
    ["refund()", "refund(order)", "refund2()", '"refund"', "'refund'", "“refund”", "‘refund’"],
)
async def test_a_call_or_quoted_name_is_not_a_prose_handoff(spelling: str) -> None:
    name = "refund2" if "2" in spelling else "refund"
    sources = _QUEUE | {"src/other.py": f"def {name}(): pass\n"}
    assert not await _select(_preview(), _TWO_STEPS.replace("checkout", spelling), sources)


def _guarded_reader(
    *,
    action='throw new Error("Cannot read the stream buffer while draining")',
    extra="",
    copies=1,
    owner="interface",
    prefix="",
    wrong_line=False,
    duplicate=False,
    exact="readFrame",
    card=True,
    deferred=False,
    note="",
):
    nested = (
        "export function openReader() {\n"
        f"  function {exact}(): number {{\n"
        f"    {prefix}if (drainingBuffer) {{\n"
        f"      {action}\n"
        "    }\n"
        f"    return currentFrame{note}\n"
        "  }\n"
        "  return { readFrame }\n"
        "}\n"
    )
    sources = {
        "src/stream.ts": nested,
        "src/types.ts": "export interface Reader {\n  readFrame(): number\n}\n",
        "src/other.ts": extra or "export const outputLimit = 100\n",
    }
    if copies == 2:
        sources["src/rival.ts"] = nested

    def entry(name, qualified, start, end, kind="function"):
        return dict(
            name=name,
            qualified_name=qualified,
            kind=kind,
            tier="treesitter",
            start_line=start,
            end_line=end,
        )

    files = []
    for path, text in sources.items():
        module = path[:-3].replace("/", ".") + "::"
        file = {**_row(path, text), "declarations": []}
        if text == nested:
            file["declarations"] = [entry("openReader", module + "openReader", 1, 9)]
            file["local_functions"] = {
                "total": copies,
                "spans": [[0, "readFrame", 3 if wrong_line else 2, 7]],
            }
        elif path.endswith("types.ts"):
            file["declarations"] = [
                entry("Reader", module + "Reader", 1, 3, owner),
                entry("readFrame", module + "Reader::readFrame", 2, 2),
            ]
        elif duplicate == "interface":
            file["declarations"] = [
                entry("Writer", module + "Writer", 1, 3, "interface"),
                entry("readFrame", module + "Writer::readFrame", 2, 2),
            ]
        elif duplicate:
            file["declarations"] = [entry("readFrame", module + "readFrame", 1, 1)]
        files.append(file)
    answer = dict(
        files=files, total=len(files), truncated=False, as_of=dict(status="fresh", commit=_COMMIT)
    )
    catalog = from_files("org", "code-a", answer, include_links=card)
    assert catalog
    local = (
        catalog.defer_sources(lambda *_: sources, expected_commit=_COMMIT)
        if deferred
        else catalog.with_sources(sources, expected_commit=_COMMIT)
    )
    assert local
    return local


_ACCEPTS = "I can read the stream buffer in a reader"
_REFUSES = "doing that while draining throws"
_CHECKED = "Where in readFrame is that rule enforced?"
_REPEAT = f"{_ACCEPTS}, but {_REFUSES}. {_CHECKED}"


@pytest.mark.parametrize(
    "subject",
    [_ACCEPTS, _ACCEPTS.replace("I can", "We can"), _ACCEPTS.replace("buffer", "buffer directly")],
)
@pytest.mark.parametrize("contrast", [", but ", ", yet ", " whereas "])
@pytest.mark.parametrize(
    "question",
    [
        _CHECKED,
        "Where does readFrame enforce that restriction?",
        "Where is this check in readFrame?",
    ],
)
def test_a_repeated_action_can_fail_in_the_second_context(subject, contrast, question):
    local = _guarded_reader()
    q = subject + contrast + _REFUSES + ". " + question
    assert local.catalog.source_paths_for(q, expected_commit=_COMMIT)
    assert not local.catalog.shortlist(q, expected_commit=_COMMIT)
    assert local.shortlist(q, expected_commit=_COMMIT) == ("src/stream.ts",)
    assert not local.shortlist(q, expected_commit="c" * 40)


@pytest.mark.parametrize(
    "old,new",
    [
        ("stream buffer", "stream length"),
        ("read", "close"),
        ("in a reader", "in another writer"),
        ("reader", "buffer"),
        ("draining", "writing"),
        ("draining", "draining the account"),
        ("while draining", "before draining"),
        ("doing that", "not doing that"),
        ("doing that", "reading another stream"),
        ("throws", "succeeds"),
        ("throws", "never throws"),
        ("rule", "write limit"),
        ("I can", "I cannot"),
        ("in readFrame", "in openReader"),
        ("checked", "written"),
        ("rule enforced", "rule enforced twice"),
        ("enforced", "enforced after recovery"),
        ("enforced", "enforced in tests"),
        ("that rule", "the billing rule"),
        ("in a reader", "in a buffer in a reader"),
        ("read the stream buffer", "read the stream buffer or read the code"),
    ],
)
def test_a_failure_needs_the_same_action_with_a_distinct_success_context(old, new):
    local = _guarded_reader()
    q = _REPEAT.replace("enforced", "checked") if old == "checked" else _REPEAT
    assert old in q
    assert not local.shortlist(q.replace(old, new), expected_commit=_COMMIT)


@pytest.mark.parametrize(
    "changes",
    [
        dict(action='throw new Error("billing error")'),
        dict(copies=2),
        dict(owner="class"),
        dict(duplicate=True, extra="function readFrame() {}"),
        dict(card=False),
    ],
)
def test_the_failing_side_still_needs_a_unique_guard(changes):
    assert not _guarded_reader(**changes).shortlist(_REPEAT, expected_commit=_COMMIT)


@pytest.mark.parametrize(
    "operation",
    [
        "drain the stream buffer while reading",
        "make the stream buffer while draining",
        "read the buffer stream while draining",
        "read the stream while buffering",
        "drain the stream buffer while draining",
    ],
)
def test_the_trigger_is_distinct_from_the_action_that_fails(operation):
    action, _, trigger = operation.partition(" while ")
    q = _REPEAT.replace("read the stream buffer", action).replace(
        "while draining", "while " + trigger
    )
    assert not _guarded_reader().shortlist(q, expected_commit=_COMMIT)


@pytest.mark.parametrize("contrast", [" but ", " whereas "])
def test_a_non_interface_passage_is_still_eligible(contrast):
    sources = {
        "src/stream.py": 'def readFrame(reader, stream):\n    if reader.draining:\n        raise RuntimeError("Cannot read the stream buffer while draining")\n    return stream.buffer\n',
        "src/other.py": "def billing(): pass\n",
        "src/unrelated.py": "def summarise(): pass\n",
    }
    local = _catalog(sources).with_sources(sources, expected_commit=_COMMIT)
    assert local
    q = _REPEAT.replace("I can", "We can").replace(", but ", contrast)
    assert local.shortlist(q, expected_commit=_COMMIT) == ("src/stream.py",)


@pytest.mark.parametrize(
    "substitute",
    [
        " ",
        "   ",
        "",
        "read into the",
        "read over the",
        "read to the",
        "read from the",
        "read past the",
        "read without the",
        "read behind the",
        "read with the",
        "read some other",
    ],
)
def test_only_a_direct_action_can_use_the_failing_context(substitute):
    q = _REPEAT.replace(
        "read the stream buffer",
        substitute if not substitute.strip() else substitute + " stream buffer",
    )
    local = _guarded_reader()
    local.catalog.source_paths_for(q, expected_commit=_COMMIT)
    assert not local.shortlist(q, expected_commit=_COMMIT)


@pytest.mark.parametrize(
    "msg",
    [
        "Cannot read the stream buffer except while draining",
        "You may read the stream buffer while draining",
        "You can only read the stream buffer while draining",
        "Read the stream buffer while draining instead",
        "Cannot read the stream buffer unless draining",
        "Cannot read the stream buffer only while draining",
        "Cannot read the stream buffer while draining is disabled",
        "Cannot read the stream buffer while draining is not running",
    ],
)
def test_a_permitted_context_cannot_establish_a_failure(msg):
    local = _guarded_reader(action='throw new Error("' + msg + '")')
    assert not local.shortlist(_REPEAT, expected_commit=_COMMIT)


@pytest.mark.parametrize(
    "message",
    [
        "Cannot write while draining. You may read the stream buffer instead.",
        "Cannot close the stream while draining. Read the stream buffer instead.",
        "Cannot read into the stream buffer while draining",
        "Cannot read the stream buffer contents while draining",
        "Cannot read the stream buffer from backup while draining",
        "Cannot call source.writeFrame() while draining. Try reading the stream buffer.",
        "Cannot call queue.readFrame() while draining. Try reading the stream buffer.",
    ],
)
def test_the_prohibition_must_name_the_action_and_object_together(message):
    local = _guarded_reader(action=f'throw new Error("{message}")')
    assert not local.shortlist(_REPEAT, expected_commit=_COMMIT)


@pytest.mark.parametrize("name", ["readFrame", "getFrame"])
def test_the_prohibited_method_can_be_the_named_read(name):
    local = _guarded_reader(
        action=f'throw new Error("You may not call stream.{name}() while draining. Use the frame instead of reading from the stream.")',
        exact=name,
    )
    q = _REPEAT.replace("the stream buffer", "the stream").replace("readFrame", name)
    if name == "readFrame":
        assert local.shortlist(q, expected_commit=_COMMIT) == ("src/stream.ts",)
        assert not local.shortlist(q.replace("the stream", "the frame"), expected_commit=_COMMIT)
    else:
        assert not local.shortlist(q, expected_commit=_COMMIT)


_BUFFER = "Where does readFrame throw the stream buffer error?"


@pytest.mark.parametrize(
    "q",
    [
        _BUFFER,
        "The stream buffer throws during draining. Where does readFrame enforce this check?",
        "A draining stream buffer throws. Where does readFrame check that condition?",
        "The stream buffer throws. Where does readFrame raise this exception?",
        "The stream buffer throws an exception during draining. Where does readFrame throw this exception?",
        "Where does readFrame throw an error for a draining stream buffer?",
    ],
)
def test_a_local_guard_can_identify_the_source_behind_an_interface(q):
    local = _guarded_reader()
    assert not local.catalog.shortlist(q, expected_commit=_COMMIT)
    assert local.shortlist(q, expected_commit=_COMMIT) == ("src/stream.ts",)
    assert not local.shortlist(q, expected_commit="c" * 40)
    assert "Cannot read" not in repr(local)


@pytest.mark.parametrize(
    "changes",
    [
        dict(action='// throw new Error("Cannot read the stream buffer while draining")'),
        dict(action='console.log("throw stream buffer error")'),
        dict(action='throw new Error("Payment expired")'),
        dict(action='throw new Error("stream buffer")', prefix="/* "),
        dict(prefix="const fake = `"),
        dict(copies=2),
        dict(
            duplicate="interface",
            extra="export interface Writer {\n  readFrame(): number\n}\n",
        ),
        dict(action='throw new Error("The stream buffer " + status)'),
        dict(action='throw new Error("The stream buffer " + invalid("state"))'),
        dict(action='throw new Error("The stream buffer " + "drained" + status)'),
        dict(action='throw new Error("The stream buffer " + "unfinished"'),
        dict(card=False),
        dict(duplicate=True, extra="function readFrame() { return 1 }"),
        dict(owner="class"),
        dict(wrong_line=True),
        dict(exact="ReadFrame"),
        dict(extra="// Where does readFrame throw the stream buffer error?\n" * 20),
    ],
)
def test_a_guard_location_needs_unique_and_concrete_evidence(changes):
    assert not _guarded_reader(**changes).shortlist(_BUFFER, expected_commit=_COMMIT)


@pytest.mark.parametrize(
    "question",
    [
        "Where is readFrame implemented?",
        "Where does readFrame throw the invoice reconciliation error?",
        "Where does readFrame throw the stream buffer error and close the database?",
        "A stream buffer throws. Where does readFrame write that result?",
        "A stream buffer throws. Where does readFrame enforce the output limit?",
        "Where does writeFrame throw the stream buffer error?",
        "Where does readFrame throw the stream buffer error without retrying?",
        "Where does readFrame throw the stream buffer error in tests?",
        "Where do readFrame and writeFrame throw the stream buffer error?",
        "Does readFrame throw the stream buffer error?",
        "Closing the stream buffer throws. Where does readFrame enforce that restriction?",
        "A stream buffer throws. The reader is offline. Where does readFrame enforce that rule?",
        "A stream buffer throws during shutdown. Where does readFrame enforce this rule?",
        "The stream buffer rejects reads. Where does readFrame throw this error?",
        "A stream buffer throws. Where does readFrame throw a billing error?",
        "A stream buffer error. Where does readFrame throw the buffer error?",
        "Where does readFrame prevent the stream buffer error?",
        "Where does readFrame block the stream buffer error?",
        "Where does readFrame check the stream buffer error?",
        "Draining the stream buffer throws. Where does readFrame enforce this check?",
        "A stream buffer throws. Where does readFrame prevent this error?",
        "The stream buffer throws though the alarm works. Where does readFrame enforce this rule?",
        "A remote stream buffer throws. Where does readFrame check that condition?",
    ],
)
def test_an_error_message_does_not_prove_another_action(question):
    assert not _guarded_reader().shortlist(question, expected_commit=_COMMIT)


def test_guard_evidence_includes_the_static_parts_of_the_same_message():
    local = _guarded_reader(
        action="throw new Error(\n        'The stream ' +\n        'buffer drained'\n      )"
    )
    assert local.shortlist(_BUFFER, expected_commit=_COMMIT) == ("src/stream.ts",)


def test_a_name_can_also_occur_in_the_report_without_providing_independent_evidence():
    local = _guarded_reader()
    enough = "Where does readFrame throw the stream buffer read error?"
    assert local.shortlist(enough, expected_commit=_COMMIT) == ("src/stream.ts",)
    assert not local.shortlist(
        "Where does readFrame throw the stream read error?", expected_commit=_COMMIT
    )


@pytest.mark.parametrize(
    "question",
    [
        "Where does readFrame throw error 404 for the stream buffer?",
        "The stream buffer throws error 404. Where does readFrame enforce this check?",
        "Where does readFrame throw the stream buffer error before draining?",
        "Where does readFrame throw the stream buffer error after draining?",
        "The stream buffer throws before draining. Where does readFrame enforce this check?",
        "The stream buffer throws after draining. Where does readFrame enforce this check?",
    ],
)
def test_a_guard_must_not_ignore_an_error_code_or_event_order(question):
    local = _guarded_reader(
        action='throw new Error("Cannot read stream buffer 403 while draining")',
        extra="const status = 404\n",
    )
    assert not local.shortlist(question, expected_commit=_COMMIT)


@pytest.mark.parametrize(
    "call",
    [
        "reserve(Queue.OUTGOING_ITEM);",
        "reserve(Queue.SAVED_ITEM);\n    enqueue(Queue.INCOMING_ITEM);",
        "reserve(Queue.NOT_INCOMING_ITEM);",
        "reserve(Queue.INCOMING_RECORD);\n    reserve(Queue.OUTGOING_ITEM);",
    ],
)
def test_a_limit_argument_matches_all_its_qualifiers_on_the_same_call(call):
    local, _ = _writers(call=call)
    assert not local.shortlist(_TRACE, expected_commit=_COMMIT)


@pytest.mark.parametrize(
    "call",
    [
        "flush();\n  }\n  public void readItem() {\n    reserve(Queue.INCOMING_ITEM);",
        "if (false) {\n      reserve(Queue.INCOMING_ITEM);\n    }",
        "if (false) {\n    } else if (false) {\n      reserve(Queue.INCOMING_ITEM);\n    }",
        "if (1 == 2) {\n      reserve(Queue.INCOMING_ITEM);\n    }",
        "return;\n    reserve(Queue.INCOMING_ITEM);",
        "do {\n      continue;\n      reserve(Queue.INCOMING_ITEM);\n    } while (more);",
        "switch (event) {\n      case BEGIN:\n        break;\n        reserve(Queue.INCOMING_ITEM);\n    }",
        "while (false) {\n      reserve(Queue.INCOMING_ITEM);\n    }",
        "if (open)\n      return;\n    else {\n      return;\n    }\n    reserve(Queue.INCOMING_ITEM);",
        "return; // nothing left\n    reserve(Queue.INCOMING_ITEM);",
    ],
)
def test_a_dead_call_or_adjacent_method_cannot_explain_the_check(call):
    local, _ = _writers(call=call)
    assert not local.shortlist(_QUOTA, expected_commit=_COMMIT)
    assert not local.shortlist(_TRACE, expected_commit=_COMMIT)


def test_an_event_loop_may_dispatch_a_private_limit_check_from_a_case():
    local, _ = _writers(
        call="int kind = event;\n    do {\n      switch (kind) {\n        case ARRIVED:\n          reserve(Queue.INCOMING_ITEM);\n          break;\n      }\n    } while (pending);"
    )
    assert local.shortlist(_TRACE, expected_commit=_COMMIT) == (_BATCH,)


@pytest.mark.parametrize(
    "query",
    [
        _INPUT_FIRST.split("?")[0] + "?",
        _INPUT_FIRST.replace("an incoming item", "a record quota"),
        _INPUT_FIRST.replace("incoming item", "outgoing item"),
        _INPUT_FIRST.replace("incoming item", "item incoming"),
        _INPUT_FIRST.replace("incoming item", "follow item"),
        _INPUT_FIRST.replace("trigger", "avoid"),
        _INPUT_FIRST.replace("trigger", "not trigger"),
        _INPUT_FIRST.replace("writeItem", "flush"),
        _INPUT_FIRST.replace("writeItem", "WriteItem"),
        _INPUT_FIRST.replace("record quota", "cache quota"),
        _INPUT_FIRST.replace("batch writer", "cache writer"),
        _INPUT_FIRST.replace("batch writer", "writer"),
        _INPUT_FIRST.replace("receiving", "following"),
        _INPUT_FIRST.replace("check", "follow check"),
        _INPUT_FIRST.replace("that throws", "that throws and logs"),
        _INPUT_FIRST.replace("Follow", "Follow tests for"),
        _INPUT_FIRST.replace("Follow", "Follow the caller of"),
        _INPUT_FIRST.replace("Follow", "Follow and trace"),
        _INPUT_FIRST.replace("Follow", "Which method delegates? Follow"),
    ],
)
def test_a_reordered_limit_request_still_needs_one_owner_argument_and_trace(query):
    local, _ = _writers()
    assert not local.shortlist(query, expected_commit=_COMMIT)


@pytest.mark.parametrize(
    "changes",
    [
        dict(call="reserve(Queue.OUTGOING_ITEM);"),
        dict(call="reserve(Queue.INCOMING_RECORD);"),
        dict(call="reserve(Queue.ITEM_INCOMING);"),
        dict(call="log(Queue.INCOMING_ITEM);"),
        dict(call="if (false) {\n      reserve(Queue.INCOMING_ITEM);\n    }"),
        dict(helper="public"),
        dict(overload=True),
        dict(tier="scip"),
        dict(guard="if (total >= memoryLimit) {"),
        dict(action="log(recordQuota);"),
    ],
)
def test_input_first_requires_the_same_checked_argument_in_source(changes):
    local, _ = _writers(**changes)
    assert not local.shortlist(_INPUT_FIRST, expected_commit=_COMMIT)


@pytest.mark.parametrize("template", [_INPUT_FIRST, _TRACE])
@pytest.mark.parametrize(
    "description,actual",
    [
        ("first incoming item", "LAST_INCOMING_ITEM"),
        ("last incoming item", "FIRST_INCOMING_ITEM"),
        ("incoming file item", "INCOMING_ITEM"),
        ("incoming item", "INCOMING_FILE_ITEM"),
        ("first incoming item", "FIRST_INCOMING_ITEM"),
    ],
)
def test_an_argument_qualifier_is_part_of_the_checked_value(template, description, actual):
    local, _ = _writers(call=f"reserve(Queue.{actual});")
    query = template.replace("an incoming item", f"the {description}")
    expect = (_BATCH,) if description.upper().replace(" ", "_") == actual else ()
    assert local.shortlist(query, expected_commit=_COMMIT) == expect


@pytest.mark.parametrize("template", [_INPUT_FIRST, _TRACE])
@pytest.mark.parametrize(
    "operand",
    [
        "the incoming item",
        "an incoming item",
        "incoming item",
        "the first outgoing item",
        "the outgoing item",
        "the item",
    ],
)
def test_the_trace_cannot_assign_another_qualifier_to_the_same_argument(template, operand):
    local, _ = _writers(call="reserve(Queue.OUTGOING_ITEM);")
    query = template.replace("an incoming item", "an outgoing item").replace(
        "receiving the item", "receiving " + operand
    )
    expected = (_BATCH,) if operand in ("the outgoing item", "the item") else ()
    assert local.shortlist(query, expected_commit=_COMMIT) == expected


@pytest.mark.parametrize("qualifier", ["first", "last", "file"])
def test_named_bound_cannot_lose_a_qualifier(qualifier):
    local, _ = _writers()
    assert not local.shortlist(
        _INPUT_FIRST.replace("record quota", qualifier + " record quota"), expected_commit=_COMMIT
    )


@pytest.mark.parametrize("template", [_TRACE, _INPUT_FIRST])
@pytest.mark.parametrize(
    "description,ok",
    [
        ("receiving items", True),
        ("receiving incoming items", True),
        ("receiving outgoing items", False),
        ("receiving first incoming items", False),
        ("receiving incoming file items", False),
        ("outgoing items", False),
        ("incoming items", True),
    ],
)
def test_a_trace_step_can_act_on_a_plural_without_an_article(template, description, ok):
    local, _ = _writers()
    query = template.replace("receiving the item", description)
    assert local.shortlist(query, expected_commit=_COMMIT) == ((_BATCH,) if ok else ())


@pytest.mark.parametrize(
    "sentence,answers",
    [
        ("Cannot read the stream buffer while draining is disabled", False),
        ("Cannot read the stream buffer while draining is not running", False),
        ("Cannot read the stream buffer while draining", True),
        ("Cannot read the stream buffer while draining. Try again.", True),
    ],
)
@pytest.mark.parametrize("split", [6, 17, 29, 44])
def test_concatenation_preserves_the_meaning_of_the_prohibition(sentence, answers, split):
    message = '"' + sentence[:split] + '" + "' + sentence[split:] + '"'
    local = _guarded_reader(action=f"throw new Error({message})")
    assert local.shortlist(_REPEAT, expected_commit=_COMMIT) == (
        ("src/stream.ts",) if answers else ()
    )


@pytest.mark.parametrize(
    "event",
    [
        "when it receives",
        "from the moment it sees",
        "from the point it encounters",
        "from the moment it receives",
    ],
)
@pytest.mark.parametrize("active", ["trigger", "trip", "hit"])
@pytest.mark.parametrize("order", [True, False])
def test_an_event_in_a_trace_cannot_change_the_named_limit(event, active, order):
    first = "How can an incoming item " + active + " the record quota during writeItem?"
    then = f"Could you trace the batch writer {event} an item to the check that throws?"
    question = " ".join((first, then) if order else (then, first))
    local, sources = _writers()
    assert local.catalog.source_paths_for(question, expected_commit=_COMMIT)
    deferred = local.catalog.defer_sources(lambda *_: sources, expected_commit=_COMMIT)
    assert deferred
    for method in (deferred.shortlist, local.shortlist):
        assert method(question, expected_commit=_COMMIT) == (_BATCH,)


@pytest.mark.parametrize(
    "a,b",
    [
        ("receives", "never receives"),
        ("receives", "ignores"),
        ("item to the", "outgoing item to the"),
        ("incoming", "outgoing"),
        ("writer", "reader"),
        ("quota", "timeout"),
        ("trip", "skip"),
        ("trip", "not trip"),
        ("during writeItem", "during flush"),
        ("trace", "trace tests of"),
        ("throws", "throws and logs"),
        ("the moment", "the second"),
        ("check that throws", "check that never throws"),
        ("item to", "item away from"),
    ],
)
def test_trace_observation_has_to_agree_with_the_report_and_direction(a, b):
    q = "How can an incoming item trip the record quota during writeItem? Could you trace the batch writer from the moment it receives an item to the check that throws?"
    local, _ = _writers()
    assert a in q
    assert not local.shortlist(q.replace(a, b), expected_commit=_COMMIT)


_EVENT = (
    "How can an incoming item trip the record quota during writeItem? "
    "Could you trace the batch writer from the moment it receives an item to the check that throws?"
)


@pytest.mark.parametrize(
    "change",
    [
        "an exception",
        "an incoming record",
        "the last batch",
        "the record quota",
        "an outgoing item",
        "an exception and an item",
        "nothing",
        "an item from an exception",
    ],
)
def test_an_argument_from_the_error_cannot_replace_the_received_input(change):
    local, sources = _writers()
    deferred = local.catalog.defer_sources(lambda *_: sources, expected_commit=_COMMIT)
    assert deferred
    q = _EVENT.replace("receives an item", "receives " + change)
    for option in (local, deferred):
        assert not option.shortlist(q, expected_commit=_COMMIT)


@pytest.mark.parametrize(
    "reader, call",
    [
        ("return chars[offset++];", "read()"),
        (
            "int end=offset; while(true){if(offset==end) return -1; return chars[offset++];}",
            "read()",
        ),
        ("int[] chars={0}; return chars[0];", "read()"),
        ("return chars[offset++];", "read(true)"),
        ("int ch = chars[offset++]; if (ch == '(') return 0; return ch;", "read()"),
    ],
)
def test_a_delimiter_in_the_reader_does_not_prove_which_input_reaches_the_check(reader, call):
    local, sources = _writers(
        call="int type = token();\n    switch(type) {\n      case READ_ITEM:\n        reserve(Queue.INCOMING_ITEM);\n    }",
        extra=(
            "  private static final int READ_ITEM = 1;\n"
            "  private int selected;\n"
            f"  private int read() {{{reader}}}\n"
            "  private int token() {\n"
            f"    int c = {call};\n"
            "    switch (c) {\n      case '(': \n        selected = READ_ITEM;\n        return selected;\n"
            "      default: return 0;\n    }\n  }\n"
        ),
        action='throw new LimitException("Opening parenthesis");',
    )
    deferred = local.catalog.defer_sources(lambda *_: sources, expected_commit=_COMMIT)
    assert deferred
    q = _EVENT.replace("receives an item", "encounters an opening parenthesis")
    for selector in (local, deferred):
        assert not selector.shortlist(q, expected_commit=_COMMIT)


@pytest.mark.parametrize(
    "opening",
    [
        "Please",
        "Will you",
        "Could you please",
        "I would like to",
        "I'd like to",
        "I’d like to",
        "I’m trying to",
        "I'm looking to",
        "I am trying to",
    ],
)
def test_request_openings_cannot_turn_a_destination_into_the_subject(opening: str) -> None:
    sources = {"src/ledger.py": "def ledger(): pass\n", "src/handler.py": "def persist(): pass\n"}
    catalog = _catalog(sources)
    query = f"{opening} find the batch exporter that writes to the ledger."
    assert not catalog.shortlist(query, expected_commit=_COMMIT)
    assert catalog.source_paths_for(query, expected_commit=_COMMIT) == tuple(sources)
    local = catalog.with_sources(sources, expected_commit=_COMMIT)
    assert local
    assert not local.shortlist(query, expected_commit=_COMMIT)


@pytest.mark.parametrize(
    "opening", ["Can you", "Could you please", "I would like to", "I’m trying to"]
)
def test_request_openings_do_not_compete_with_terms_in_the_passage(opening: str) -> None:
    sources = {**_SOURCES, "src/empty.py": "def helper(): pass\n# Please try looking here\n"}
    catalog = _catalog(sources)
    query = f"{opening} locate the pending notification queue that resumes delivery after a temporary outage"
    assert not catalog.shortlist(query, expected_commit=_COMMIT)
    assert catalog.source_paths_for(query, expected_commit=_COMMIT) == tuple(sources)
    local = catalog.with_sources(sources, expected_commit=_COMMIT)
    assert local
    calls = []

    def read(commit, paths):
        calls.append((commit, paths))
        return sources

    lazy = catalog.defer_sources(read, expected_commit=_COMMIT)
    assert lazy
    for view in (local, lazy):
        assert not view.shortlist(query, expected_commit="c" * 40)
        assert not view.shortlist(query + (" " + "x" * 240), expected_commit=_COMMIT)
        assert not calls
        assert view.shortlist(query, expected_commit=_COMMIT) == ("src/worker.py",)
        assert view.shortlist(query, expected_commit=_COMMIT) == ("src/worker.py",)
        assert not view.shortlist(
            query + " and the unrelated payment gateway", expected_commit=_COMMIT
        )
    assert calls == [(_COMMIT, tuple(sources))]


@pytest.mark.parametrize("opening", ["Could you", "I’d like to", "I am looking to"])
async def test_request_openings_keep_the_wire_query_for_a_supported_pair(opening: str) -> None:
    query = f"{opening} follow the invoice currency from checkout through the pending notification queue."
    catalog = _catalog(_QUEUE)
    assert catalog.source_paths_for(query, expected_commit=_COMMIT) == tuple(_QUEUE)
    assert await _select(_preview(), query) == _PAIR
    calls = []

    def read(commit, paths):
        calls.append((commit, paths))
        return _QUEUE

    lazy = catalog.defer_sources(read, expected_commit=_COMMIT)
    assert lazy
    assert not await lazy._check_preview(query, "other", "code-a", _preview())
    assert not await lazy._check_preview(query, "org", "code-b", _preview())
    stale = _preview() | {"as_of": {"commit": "b" * 40, "status": "fresh"}}
    assert not await lazy._check_preview(query, "org", "code-a", stale)
    assert not calls
    assert await lazy._check_preview(query, "org", "code-a", _preview()) == _PAIR
    assert calls == [(_COMMIT, tuple(_QUEUE))]
    denied = query.replace("follow", "follow without using")
    assert not await _select(_preview(), denied)


@pytest.mark.parametrize(
    "query",
    [
        "Please parse_message",
        "I am looking to a different source.",
        "Could you not find the client?",
        "Please please locate the client.",
        "I am looking to find_us",
        "Can you find.client",
        "Could you FindClient",
        "Please find " + ("x" * 245),
        "Please find\nExtra lines",
        "Please find a named naïve client",
    ],
)
def test_request_openings_cannot_shorten_other_inputs(query: str) -> None:
    from loom.file_intent import command_text

    assert command_text(query) == query


@pytest.mark.parametrize("command", ["trace", "describe", "follow"])
def test_request_openings_cannot_promote_a_destination_after_a_trace(command: str) -> None:
    sources = {"src/ledger.py": "def ledger(): pass\n", "src/handler.py": "def persist(): pass\n"}
    catalog = _catalog(sources)
    query = f"I’m trying to {command} the batch exporter that writes to the ledger."
    for local in (
        catalog,
        catalog.with_sources(sources, expected_commit=_COMMIT),
        catalog.defer_sources(lambda *_: sources, expected_commit=_COMMIT),
    ):
        assert local is not None
        assert not local.shortlist(query, expected_commit=_COMMIT)


@pytest.mark.parametrize("subject", ["tests for", "callers of", "documentation for"])
def test_request_openings_cannot_authorize_a_new_linked_answer(subject: str) -> None:
    sources = {
        "src/writer.py": "def record_order(): pass\n",
        "src/reader.py": "def load_order(): pass\n",
        "src/sync.py": "def do_it(): return record_order(load_order())\n",
    }
    catalog = _catalog(sources)
    query = f"I’d like to find the {subject} record_order and load_order."
    for local in (
        catalog,
        catalog.with_sources(sources, expected_commit=_COMMIT),
        catalog.defer_sources(lambda *_: sources, expected_commit=_COMMIT),
    ):
        assert local is not None
        assert not local.shortlist(query, expected_commit=_COMMIT)


@pytest.mark.parametrize(
    ("stem", "target", "opening"),
    [("store", "storefront", "Please"), ("graph", "graphics", "Can you")],
)
def test_request_openings_cannot_turn_the_command_verb_into_a_declaration(
    stem: str, target: str, opening: str
) -> None:
    sources = {f"src/{stem}.py": "def find(): pass\n", "src/handler.py": f"def {target}(): pass\n"}
    catalog = _catalog(sources)
    query = f"{opening} find {target}"
    for local in (
        catalog,
        catalog.with_sources(sources, expected_commit=_COMMIT),
        catalog.defer_sources(lambda *_: sources, expected_commit=_COMMIT),
    ):
        assert local is not None
        assert not local.shortlist(query, expected_commit=_COMMIT)


_DENIAL = (
    "I can read the stream buffer directly in a reader, but doing the same thing in a worker throws. "
    "Point me to the check in readFrame that disallows the worker's read."
)


@pytest.mark.parametrize(
    "ask",
    [
        "Point me to the check in readFrame that disallows the worker's read.",
        "Show me the guard in readFrame that prevents the worker's read.",
        "Find the check in readFrame that blocks the worker's read.",
        _CHECKED,
    ],
)
def test_a_repeat_can_name_the_context_and_action_in_the_requested_check(ask):
    query = _DENIAL.partition(". ")[0] + ". " + ask
    view = _guarded_reader(action='throw new Error("Cannot read the stream buffer in a worker")')
    assert not view.catalog.shortlist(query, expected_commit=_COMMIT)
    assert view.catalog.source_paths_for(query, expected_commit=_COMMIT)
    assert not view.shortlist(query, expected_commit="c" * 40)
    assert view.shortlist(query, expected_commit=_COMMIT) == ("src/stream.ts",)


@pytest.mark.parametrize(
    "before,after",
    [
        ("worker's read", "reader's read"),
        ("worker's read", "worker's write"),
        ("worker's read", "worker's direct read"),
        ("worker's read", "other worker's read"),
        ("disallows", "allows"),
        ("disallows", "does not prevent"),
        ("check", "test"),
        ("readFrame", "writeFrame"),
        ("in a worker throws", "in a builder throws"),
        ("in a reader", "in a worker"),
        ("same thing", "opposite"),
        ("same thing", "same thing twice"),
        ("stream buffer", "stream limit"),
        ("throws", "succeeds"),
        ("throws", "never throws"),
        ("worker's read.", "worker's read and list its callers."),
    ],
)
def test_a_contrast_cannot_switch_the_failed_actor_or_operation(before, after):
    view = _guarded_reader(action='throw new Error("Cannot read the stream buffer in a worker")')
    assert before in _DENIAL
    assert not view.shortlist(_DENIAL.replace(before, after), expected_commit=_COMMIT)


def test_a_comment_can_repeat_a_request_without_implementing_the_check() -> None:
    view = _guarded_reader(
        action='throw new Error("Cannot read the stream buffer in a worker")',
        extra="// Point to the check that disallows the worker's read of the same thing.\n",
    )
    plain = _DENIAL.partition(". ")[0] + ". " + _CHECKED
    a = file_sources._source_query(_DENIAL, view.catalog)
    b = file_sources._source_query(plain, view.catalog)
    assert a and b and a.parts == b.parts
    for query in (_DENIAL, plain):
        assert view.shortlist(query, expected_commit=_COMMIT) == ("src/stream.ts",)
    for wrong in ("read the file", "write the stream buffer"):
        altered = _guarded_reader(action=f'throw new Error("Cannot {wrong} in a worker")')
        assert not altered.shortlist(_DENIAL, expected_commit=_COMMIT)


@pytest.mark.parametrize(
    ("object_name", "actor", "message"),
    [
        ("stream state", "worker", "Cannot read the stream stats in a worker"),
        ("stream buffer", "cache", "Cannot read the stream buffer while caching"),
        ("stream buffer", "store", "Cannot read the stream buffer while storing"),
        ("stream buffer", "worker", "Cannot read the stream buffers in a worker"),
        ("stream buffer", "worker", "Cannot read the stream buffer in workers"),
    ],
)
def test_an_error_requires_the_named_action_object_and_context(object_name, actor, message):
    query = _DENIAL.replace("worker", actor).replace("stream buffer", object_name)
    view = _guarded_reader(action=f'throw new Error("{message}")')
    assert not view.shortlist(query, expected_commit=_COMMIT)


_INLINE_DENIAL = (
    "Point me to the guard in readFrame that lets a reader read the stream buffer "
    "but throws if a worker attempts the same direct read."
)


def _inline_guard(query, expected=()):
    for deferred in (False, True):
        view = _guarded_reader(
            action='throw new Error("Cannot read the stream buffer in a worker")', deferred=deferred
        )
        assert view.shortlist(query, expected_commit=_COMMIT) == expected


def test_one_sentence_can_name_the_successful_actor_and_the_denied_action():
    _inline_guard(_INLINE_DENIAL, ("src/stream.ts",))
    _inline_guard(
        _INLINE_DENIAL.replace("guard", "check").replace("same direct", "same"), ("src/stream.ts",)
    )


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("a reader", "a worker"),
        ("a worker", "a reader"),
        ("a worker", "a manager"),
        ("readFrame", "writeFrame"),
        ("direct read", "direct write"),
        ("direct read", "indirect read"),
        ("stream buffer", "output buffer"),
        ("reader read", "reader write"),
        ("throws if", "passes if"),
        ("throws if", "never throws if"),
        ("lets", "blocks"),
        ("read.", "read and logs it."),
    ],
)
def test_a_guard_must_agree_with_both_actors_and_the_repeated_action(before, after):
    _inline_guard(_INLINE_DENIAL.replace(before, after))


@pytest.mark.parametrize("actor", ["manager", "frame", "open", "readers"])
def test_a_word_from_a_comment_or_the_guard_name_does_not_identify_a_caller(actor):
    query = _INLINE_DENIAL.replace("a reader", "a " + actor)
    for deferred in (False, True):
        view = _guarded_reader(
            action='throw new Error("Cannot read the stream buffer in a worker")',
            note=" // never allow a manager to read",
            deferred=deferred,
        )
        assert not view.shortlist(query, expected_commit=_COMMIT)
