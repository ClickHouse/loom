"""A local file suggestion stays with one complete listing and one commit."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest
from loom.code import CodeClient
from loom.file_catalog import FileCatalog, from_files

_HEAD = "a" * 40


def _symbol(name: str, qualified: str = "", **changes: Any) -> dict[str, Any]:
    return {
        "name": name,
        "qualified_name": qualified or "pkg.reader::" + name,
        "kind": "function",
        "start_line": 2,
        "end_line": 6,
        "tier": "treesitter",
        **changes,
    }


def _file(path: str, *rows: Any) -> dict[str, Any]:
    return {"path": path, "loc": 7, "indexed_commit": "b" * 40, "declarations": list(rows)}


def _reply(*rows: Any) -> dict[str, Any]:
    return {
        "files": list(rows),
        "total": len(rows),
        "truncated": False,
        "as_of": {"commit": _HEAD, "status": "fresh", "stale": False},
        "trace_run_id": "trace",
    }


def _catalog(*rows: Any) -> FileCatalog:
    result = from_files("org", "code-a", _reply(*rows))
    assert result is not None
    return result


def test_type_and_property_tests_cannot_own_implementation_answers() -> None:
    def source(path: str, name: str) -> dict[str, Any]:
        return {**_file(path, _symbol(name)), "size_bytes": 122}

    catalog = _catalog(
        source("pkg/merge.test-d.ts", "mergeValues"),
        source("pkg/merge.spec-d.mts", "mergeValues"),
        source("pkg/merge.test-prop.ts", "mergeValues"),
        source("test-d/merge.ts", "mergeValues"),
        source("pkg/test-d/inputs/merge.tsx", "mergeValues"),
        source("pkg/test-d/merge.mts", "mergeValues"),
        source("pkg/test-d/merge.cts", "mergeValues"),
        source("pkg/merge.ts", "mergeValues"),
        source("pkg/merge.test-data.ts", "buildData"),
        source("pkg/test-d/driver.js", "runDriver"),
        source("pkg/contest-d/retry.ts", "retry"),
    )
    assert catalog.source_paths == (
        "pkg/merge.ts",
        "pkg/merge.test-data.ts",
        "pkg/test-d/driver.js",
        "pkg/contest-d/retry.ts",
    )
    assert catalog.shortlist("mergeValues", expected_commit=_HEAD) == ("pkg/merge.ts",)


@pytest.mark.asyncio
async def test_one_scoped_read_for_many_local_questions():
    answer = _reply(
        _file("pkg/reader.py", _symbol("read_frame")),
        _file("lib/writer.ts", _symbol("writeFrame", "lib.writer::writeFrame", tier="scip")),
        _file("tests/test_reader.py", _symbol("read_frame")),
        _file("lib/writer.d.ts", _symbol("writeFrame")),
        _file("assets/icon.png"),
    )
    agent = Mock(org="org")
    agent.transport.post = AsyncMock(return_value=answer)
    catalog = await CodeClient(agent).file_catalog(namespace="code-a")
    assert catalog is not None
    assert (catalog.org, catalog.namespace, catalog.commit, catalog.trace_run_id) == (
        "org",
        "code-a",
        _HEAD,
        "trace",
    )
    answer["files"][0]["declarations"][0]["name"] = "replaced"
    for query in ("read_frame", "reader.read_frame", "pkg.reader::read_frame"):
        assert catalog.shortlist(query, expected_commit=_HEAD) == ("pkg/reader.py",)
        assert not catalog.shortlist(query, expected_commit="b" * 40)
    assert catalog.shortlist("writeFrame", expected_commit=_HEAD) == ("lib/writer.ts",)
    assert catalog.shortlist("Where do writeFrame and read_frame meet?", expected_commit=_HEAD) == (
        "lib/writer.ts",
        "pkg/reader.py",
    )
    assert "reader.py" not in repr(catalog)
    agent.transport.post.assert_awaited_once_with(
        "/v1/code.files",
        {
            "org": "org",
            "namespace": "code-a",
            "glob": "**",
            "limit": 500,
            "include_declarations": True,
        },
    )


@pytest.mark.asyncio
async def test_lack_of_a_namespace_never_reads_the_default():
    agent = Mock(org="org")
    agent.transport.post = AsyncMock()
    for ns in ("", " ", "-", " code-a", "code-a "):
        with pytest.raises(ValueError, match="namespace"):
            await CodeClient(agent).file_catalog(namespace=ns)
    agent.transport.post.assert_not_awaited()


def test_overloads_on_one_file_and_conflicting_owners():
    left = _file(
        "reader.ts",
        _symbol("readFrame", "reader::readFrame"),
        _symbol("readFrame", "reader::readFrame", start_line=4),
    )
    assert _catalog(left).shortlist("readFrame", expected_commit=_HEAD) == ("reader.ts",)
    index = _catalog(left, _file("other.ts", _symbol("readFrame", "other::readFrame")))
    assert not index.shortlist("readFrame", expected_commit=_HEAD)
    assert not index.shortlist("ghost::readFrame", expected_commit=_HEAD)
    assert index.shortlist("other.readFrame", expected_commit=_HEAD) == ("other.ts",)
    assert not index.shortlist(
        "Where do readFrame and other.readFrame meet?", expected_commit=_HEAD
    )


@pytest.mark.parametrize(
    ("path", "name"),
    [
        ("reader.go", "/.stream::Reader::Read"),
        ("src/stream-reader.ts", "src.stream-reader::Read"),
        ("io-core/Reader.java", "io-core.Reader::Reader.Read"),
    ],
)
def test_stored_package_spelling_needs_one_file_at_the_expected_commit(path, name):
    row = _symbol("Read", name, kind="method")
    file = _file(path, row, {**row, "tier": "scip"})
    catalog = _catalog(file)
    assert catalog.shortlist(name, expected_commit=_HEAD) == (path,)
    assert not catalog.shortlist(name, expected_commit="b" * 40)
    assert not catalog.shortlist(name.lower(), expected_commit=_HEAD)
    assert not _catalog(file, _file("other.go", row)).shortlist(name, expected_commit=_HEAD)


@pytest.mark.parametrize("key", ["Item::Read", "Item.Read"])
def test_quoted_method_in_another_file_can_share_the_stored_name(key):
    scope = "src.io-core::Store::"
    name = scope + "Item::Read"
    nested = _file("src/io-core.ts", _symbol("Read", name, kind="method"))
    quoted = _file("src/io-core.js", _symbol(key, scope + key, kind="method"))
    for files in ((nested, quoted), (quoted, nested)):
        assert not _catalog(*files).shortlist(name, expected_commit=_HEAD)


def test_stored_package_never_guesses_a_suffix_or_another_separator():
    name = "src.io-core::Reader.Read"
    catalog = _catalog(_file("io.ts", _symbol("Read", name)))
    for query in ("io-core::Reader.Read", "src.io-core::Reader::Read", "src.io-core::Read"):
        assert not catalog.shortlist(query, expected_commit=_HEAD)
    rival = _file("rival.ts", _symbol("Read", "src.io-core::Reader::Read"))
    both = _catalog(_file("io.ts", _symbol("Read", name)), rival)
    assert not both.shortlist(name, expected_commit=_HEAD)


@pytest.mark.parametrize(
    "name", ["../io-core::Read", "/.bad path::Read", "src.io-core::(A, B)::Read"]
)
def test_unstructured_text_does_not_gain_a_package_match(name):
    catalog = _catalog(_file("io.ts", _symbol("Read", name)))
    assert not catalog.shortlist(name, expected_commit=_HEAD)


@pytest.mark.parametrize(
    "question",
    [
        "Where is read_frame defined?",
        "`read_frame`",
        "`ReadFrame`",
        "Where is read_frame() declared?",
        "Which file defines read_frame?",
        "What file implements ReadFrame?",
        "Show the definition of `read_frame`",
        "Locate the implementation of pkg.reader.read_frame.",
        "WHERE IS pkg.reader::read_frame IMPLEMENTED?",
    ],
)
def test_exact_definition_question_uses_the_unique_declaration_owner(question):
    reader = _file("pkg/reader.py", _symbol("read_frame"), _symbol("ReadFrame", tier="scip"))
    catalog = _catalog(reader, _file("lib/decode.py", _symbol("decode", "lib.decode::decode")))
    assert catalog.shortlist(question, expected_commit=_HEAD) == ("pkg/reader.py",)
    assert not catalog.shortlist(question, expected_commit="b" * 40)


def test_definition_questions_keep_the_qualified_name_and_case():
    reader = _file("pkg/reader.py", _symbol("read_frame"))
    other = _file("pkg/other.py", _symbol("read_frame", "pkg.other::read_frame"))
    catalog = _catalog(reader, other)
    assert not catalog.shortlist("Where is read_frame defined?", expected_commit=_HEAD)
    assert not catalog.shortlist("Where is pkg.reader.Read_frame defined?", expected_commit=_HEAD)
    question = "Which file declares pkg.reader::read_frame?"
    assert catalog.shortlist(question, expected_commit=_HEAD) == ("pkg/reader.py",)


def test_independent_definitions_keep_request_order_and_exact_spelling() -> None:
    catalog = _catalog(
        _file("img/layout.py", _symbol("Resize", "img.layout::Resize")),
        _file("img/axes.py", _symbol("Rotate", "img.axes::Rotate")),
        _file(
            "img/filters.ts", _symbol("PixelFilter", "img.filters::PixelFilter", kind="interface")
        ),
    )
    pair = "Where is Rotate defined? Show the implementation of `Resize()`."
    assert catalog.shortlist(pair, expected_commit=_HEAD) == ("img/axes.py", "img/layout.py")
    triple = pair + " Which file declares PixelFilter?"
    assert catalog.shortlist(triple, expected_commit=_HEAD) == (
        "img/axes.py",
        "img/layout.py",
        "img/filters.ts",
    )
    assert not catalog.shortlist(triple, expected_commit="b" * 40)
    assert not catalog.shortlist(triple.replace("Rotate", "ROtate"), expected_commit=_HEAD)


@pytest.mark.parametrize(
    "followup",
    [
        "Where is PixelFilter implemented?",
        "Which file implements PixelFilter.applyMask?",
        "Where is flip_axis defined? Which file declares Missing?",
        "Where is flip_axis defined? Which file defines rotate?",
        "Where is flip_axis defined? Show the declaration of Resize. Which file defines Missing?",
        "Where is flip_axis defined for overlays?",
        "Why does flip_axis run?",
        "Which file declares Resize?",
        "\nWhere is flip_axis defined?",
    ],
)
def test_independent_definitions_need_a_distinct_owner_for_every_request(followup: str) -> None:
    catalog = _catalog(
        _file(
            "img/layout.py",
            _symbol("resize_image", "img.layout::resize_image"),
            _symbol("Resize", "img.layout::Resize"),
        ),
        _file("img/axes.py", _symbol("flip_axis", "img.axes::flip_axis")),
        _file("img/rotate.py", _symbol("rotate", "img.rotate::rotate")),
        _file(
            "img/filters.ts",
            _symbol("PixelFilter", "img.filters::PixelFilter", kind="interface"),
            _symbol("applyMask", "img.filters::PixelFilter::applyMask"),
        ),
    )
    query = "Where is resize_image defined? " + followup
    assert not catalog.shortlist(query, expected_commit=_HEAD)


def test_independent_definitions_disambiguate_only_the_qualified_name() -> None:
    catalog = _catalog(
        _file("img/axes.py", _symbol("Rotate", "img.axes::Rotate")),
        _file("img/scene.py", _symbol("Rotate", "img.scene::Rotate")),
        _file("img/layout.py", _symbol("Resize", "img.layout::Resize")),
    )
    query = "Find the definition of img.axes::Rotate. Which file defines Resize?"
    assert catalog.shortlist(query, expected_commit=_HEAD) == ("img/axes.py", "img/layout.py")
    assert not catalog.shortlist(query.replace("img.axes::", ""), expected_commit=_HEAD)


@pytest.mark.parametrize(
    ("opening", "end"), [("Please show", "."), ("Can you show", "?"), ("Can you show me", "?")]
)
@pytest.mark.parametrize(
    ("requests", "expected"),
    [
        (
            ("implementation of Resize", "declaration of PixelFilter"),
            ("img/layout.py", "img/filters.ts"),
        ),
        (("definition of resize_image", "implementation of PixelFilter"), ()),
        (("definition of resize_image", "definition of flip_axis", "definition of rotate"), ()),
        (
            (
                "definition of resize_image for overlays",
                "implementation of PixelFilter for overlays",
            ),
            (),
        ),
    ],
)
def test_independent_definitions_keep_each_prefaced_request(
    opening: str, end: str, requests: tuple[str, ...], expected: tuple[str, ...]
) -> None:
    catalog = _catalog(
        _file(
            "img/layout.py",
            _symbol("Resize", "img.layout::Resize"),
            _symbol("resize_image", "img.layout::resize_image"),
        ),
        _file(
            "img/axes.py",
            _symbol("flip_axis", "img.axes::flip_axis"),
            _symbol("rotate", "img.axes::rotate"),
        ),
        _file("img/scene.py", _symbol("rotate", "img.scene::rotate")),
        _file(
            "img/filters.ts", _symbol("PixelFilter", "img.filters::PixelFilter", kind="interface")
        ),
    )
    query = " ".join(f"{opening} the {request}{end}" for request in requests)
    assert catalog.shortlist(query, expected_commit=_HEAD) == expected


@pytest.mark.parametrize(
    "query",
    [
        "Where is resize_image defined for overlays? Where is PixelFilter implemented for overlays?",
        "Where is resize_image defined, assuming overlays? Where is PixelFilter implemented, assuming overlays?",
        "Which file defines resize_image(data)? Which file implements PixelFilter(image)?",
        "Where is resize_image(data) defined? Where is PixelFilter(image) implemented?",
        "Where is `resize_image(data)` defined? Where is `PixelFilter(image)` implemented?",
        "Which file defines `resize_image(data)`? Which file implements `PixelFilter(image)`?",
        "Which file defines `resize_image(data)`? Which file defines `flip_axis(data)`? "
        "Which file defines `Missing(x)`?",
        "For overlays, where is resize_image defined? For overlays, where is PixelFilter implemented?",
        "Please, show me the definition of resize_image. Please, show me the implementation of PixelFilter.",
        "First: which file defines Missing(x)? Next: which file defines resize_image? "
        "Last: which file declares flip_axis?",
        "Step 1: which file defines resize_image(data)? Step 2: which file implements PixelFilter(image)?",
        "What module defines resize_image? Which class implements PixelFilter?",
        "What is the definition of resize_image? What is the implementation of PixelFilter?",
        "Locate resize_image in the editor. For overlays, give me the implementation of PixelFilter.",
        "I saw resize_image and PixelFilter defined together. Where are they implemented?",
        "Definition of resize_image. Implementation of PixelFilter.",
        "I want the definition of resize_image. I need the implementation of PixelFilter.",
        "Where does resize_image run? Implementation of PixelFilter.",
        "Where is resize_image defined and where is PixelFilter implemented?",
        "The module declares resize_image and flip_axis. Which file defines Missing(data)?",
        "Definition of Missing(x). Definition of resize_image. Definition of flip_axis.",
    ],
)
def test_definition_requests_with_extra_conditions_cannot_use_names_alone(query: str) -> None:
    catalog = _catalog(
        _file("img/layout.py", _symbol("resize_image", "img.layout::resize_image")),
        _file("img/axes.py", _symbol("flip_axis", "img.axes::flip_axis")),
        _file(
            "img/filters.ts", _symbol("PixelFilter", "img.filters::PixelFilter", kind="interface")
        ),
    )
    assert not catalog.shortlist(query, expected_commit=_HEAD)


@pytest.mark.parametrize(
    "query",
    [
        "I saw resize_image and flip_axis defined together. Where are they implemented?",
        "The definition of resize_image changed. Where does flip_axis run?",
        "Where does resize_image run? Where does flip_axis run?",
    ],
)
def test_a_report_or_prose_question_can_still_name_both_endpoints(query: str) -> None:
    catalog = _catalog(
        _file("img/layout.py", _symbol("resize_image", "img.layout::resize_image")),
        _file("img/axes.py", _symbol("flip_axis", "img.axes::flip_axis")),
    )
    assert catalog.shortlist(query, expected_commit=_HEAD) == ("img/layout.py", "img/axes.py")


@pytest.mark.parametrize("member", ["Query.where", "Query.find", "Query::where"])
def test_a_qualified_member_in_a_report_is_not_a_request(member: str) -> None:
    catalog = _catalog(
        _file(
            "pkg/query.py",
            _symbol("where", "pkg.query::Query::where", kind="method"),
            _symbol("find", "pkg.query::Query::find", kind="method"),
        ),
        _file("pkg/items.py", _symbol("select_items", "pkg.items::select_items")),
        _file("pkg/types.ts", _symbol("RowFilter", "pkg.types::RowFilter", kind="interface")),
    )
    query = f"The definition of {member} changed. Where does select_items run?"
    assert catalog.shortlist(query, expected_commit=_HEAD) == ("pkg/query.py", "pkg/items.py")
    query = f"The implementation of {member} changed. Where are {member} and RowFilter declared?"
    assert catalog.shortlist(query, expected_commit=_HEAD) == ("pkg/query.py", "pkg/types.ts")
    pair = f"Where is {member} defined? Where is RowFilter declared?"
    assert catalog.shortlist(pair, expected_commit=_HEAD) == ("pkg/query.py", "pkg/types.ts")
    assert not catalog.shortlist(pair.replace("declared", "implemented"), expected_commit=_HEAD)


@pytest.mark.parametrize(
    "query",
    [
        "Where are resize_image and implementation.PixelFilter declared?",
        "Where does resize_image run? Where does implementation.PixelFilter run?",
        "The implementation of resize_image changed. Where are resize_image and PixelFilter declared?",
    ],
)
def test_an_implementation_mention_outside_the_request_keeps_the_declaration(query: str) -> None:
    catalog = _catalog(
        _file("img/layout.py", _symbol("resize_image", "img.layout::resize_image")),
        _file(
            "img/filters.ts",
            _symbol("PixelFilter", "implementation::PixelFilter", kind="interface"),
        ),
    )
    assert catalog.shortlist(query, expected_commit=_HEAD) == ("img/layout.py", "img/filters.ts")


@pytest.mark.parametrize(
    "query",
    [
        "How does Synth.play change pitch? Locate the player call and bend_note implementation.",
        "For a PitchWheel with the bend_note option, find the controller and the implementation "
        "that shifts the tone.",
    ],
)
def test_an_implementation_can_describe_only_one_end_of_a_call(query: str) -> None:
    catalog = _catalog(
        _file(
            "music/synth.py",
            _symbol("play", "music.synth::Synth::play", kind="method"),
            _symbol("PitchWheel", "music.synth::PitchWheel", kind="class"),
        ),
        _file("music/notes.py", _symbol("bend_note", "music.notes::bend_note")),
    )
    assert catalog.shortlist(query, expected_commit=_HEAD) == ("music/synth.py", "music/notes.py")


@pytest.mark.parametrize(
    "question",
    [
        "Where is read_frame defined for retries?",
        "Where is read_frame defined and how does it work?",
        "Where is read_frame(buffer) defined?",
        "Which file defines `read_frame?",
        "Which file defines read_frame for client requests?",
        "Which file defines read?",
        "Where is the request defined?",
        "Who calls read_frame?",
        "Where is read_frame called?",
    ],
)
def test_a_reference_or_an_extra_condition_is_not_a_definition_lookup(question):
    reader = _file("pkg/reader.py", _symbol("read_frame"), _symbol("read"), _symbol("request"))
    assert not _catalog(reader).shortlist(question, expected_commit=_HEAD)


def test_a_module_function_and_a_member_with_a_common_verb():
    module = _file("pkg/reader.py", _symbol("read"))
    owner = _file("pkg/stream.py", _symbol("read", "pkg.stream::Stream::read"))
    assert _catalog(module, owner).shortlist("read", expected_commit=_HEAD) == ("pkg/reader.py",)
    assert not _catalog(owner).shortlist("read", expected_commit=_HEAD)
    other = _file("lib/compat.py", _symbol("read", "lib.compat::read"))
    assert not _catalog(module, owner, other).shortlist("read", expected_commit=_HEAD)


def test_a_module_and_its_declarations_must_agree_on_a_topic():
    file = _file("lib/streams.go", _symbol("OpenStream", "lib.io::OpenStream"))
    assert _catalog(file).shortlist("stream handling", expected_commit=_HEAD) == ("lib/streams.go",)
    weak = _file("lib/streams.go", _symbol("OpenFile"))
    assert not _catalog(weak).shortlist("stream handling", expected_commit=_HEAD)
    for competitor in ("other/streams.ts", "pkg/stream/events.go", "pkg/handlers.ts"):
        assert not _catalog(file, _file(competitor)).shortlist(
            "stream handling", expected_commit=_HEAD
        )


@pytest.mark.parametrize(
    "question",
    [
        "Which module validates a batch and stores its digest in the current ledger?",
        "What decodes a record and scans its header for ledger entries?",
        "Find the processor that normalizes records then sends them to the ledger.",
        "Find the reconciliation process that checks each ledger for duplicates.",
        "Locate the high-priority dispatch which sends records to a ledger.",
        "Which component prepares the output or appends it into an existing ledger?",
    ],
)
def test_a_destination_alone_cannot_establish_the_module(question: str) -> None:
    ledger = _file("pkg/ledger.py", _symbol("Ledger", "pkg.ledger::Ledger", kind="class"))
    catalog = _catalog(ledger, _file("pkg/events.py", _symbol("process")))
    assert catalog.shortlist(question, expected_commit=_HEAD) == ()


@pytest.mark.parametrize(
    "question",
    [
        "How does the ledger validate records and store them in the ledger?",
        "Which module validates a batch and updates the ledger in place?",
        "How do I write records to the ledger?",
        "Ledger and event handling",
        "Find the ledger formatter that accepts a payment.",
        "Which file declares Ledger?",
    ],
)
def test_a_direct_mention_can_still_identify_the_module(question: str) -> None:
    ledger = _file("pkg/ledger.py", _symbol("Ledger", "pkg.ledger::Ledger", kind="class"))
    catalog = _catalog(ledger, _file("pkg/writer.py", _symbol("process")))
    assert catalog.shortlist(question, expected_commit=_HEAD) == ("pkg/ledger.py",)


def test_a_declaration_can_support_the_subject_even_if_the_filename_comes_later():
    module = _file("pkg/ledger.py", _symbol("ledger"), _symbol("reconciliation"))
    query = "Find the reconciliation process that checks each ledger for duplicates."
    assert _catalog(module).shortlist(query, expected_commit=_HEAD) == ("pkg/ledger.py",)


@pytest.mark.parametrize(
    ("question", "supported"),
    [
        ("What checks the address and packs the parcel?", False),
        ("Who packs the parcel and checks the address?", False),
        ("What signs the payload and packs the parcel?", True),
        ("Who packs the parcel and the receipt?", True),
    ],
)
def test_a_filename_matching_one_verb_cannot_answer_both_actions(
    question: str, supported: bool
) -> None:
    module = _file("pkg/pack.py", _symbol("pack_payload"), _symbol("sign_payload"))
    catalog = _catalog(module, _file("pkg/queue.py", _symbol("submit")))
    query = "My outgoing parcel has no tracking number. " + question
    expected = ("pkg/pack.py",) if supported else ()
    assert catalog.shortlist(query, expected_commit=_HEAD) == expected


@pytest.mark.parametrize(
    ("name", "others", "expected"),
    [
        ("gallery", ("resize_thumbnails",), ()),
        ("gallery", ("resizeCachedThumbnails",), ()),
        ("gallery", ("resize", "thumbnails"), ("pkg/gallery.py",)),
        ("gallery", ("resize_resize",), ("pkg/gallery.py",)),
        ("gallery", ("where_resize",), ("pkg/gallery.py",)),
        ("gallery", ("does_resize",), ("pkg/gallery.py",)),
        ("gallery_cache", ("resize_thumbnails",), ("pkg/gallery.py",)),
    ],
)
def test_one_rival_declaration_can_explain_the_action(name, others, expected) -> None:
    subject = _file("pkg/gallery.py", _symbol(name))
    worker = _file("pkg/worker.py", *(_symbol(other) for other in others))
    question = "Where does the gallery resize thumbnails in the cache?"
    for files in ((subject, worker), (worker, subject)):
        assert _catalog(*files).shortlist(question, expected_commit=_HEAD) == expected


def test_another_filename_or_directory_can_be_the_more_specific_topic():
    parse = _file("lib/_paths.py", _symbol("Path"))
    for name in ("lib/pathparse.py", "lib/paths/util.py"):
        catalog = _catalog(parse, _file(name))
        assert not catalog.shortlist("path parsing", expected_commit=_HEAD)


@pytest.mark.parametrize(
    "query",
    [
        "",
        "a" * 257,
        "OpenStream\u0301",
        "unknown_name",
        "how streams work with UnknownMethod",
        "where does OpenStream call BuildIndex",
    ],
)
def test_missing_anchors_and_unbounded_questions_ask_the_live_index(query):
    file = _file("lib/streams.go", _symbol("OpenStream", "lib.io::OpenStream"))
    assert not _catalog(file).shortlist(query, expected_commit=_HEAD)


@pytest.mark.parametrize(
    "change",
    [
        {"org": "other"},
        {"namespace": "other"},
        {"as_of": {}},
        {"as_of": {"commit": _HEAD, "status": "behind"}},
        {"as_of": {"commit": "123", "status": "fresh"}},
        {"as_of": {"commit": "0" * 40, "status": "fresh"}},
        {"as_of": {"commit": _HEAD, "status": "fresh", "stale": True}},
        {"as_of": {"commit": _HEAD, "status": "fresh", "failing_tiers": ["scip"]}},
        {"not_covered": True},
        {"cut": {"next": "more"}},
        {"set_changed": True},
        {"ignored_args": ["path_prefix"]},
        {"namespaces_unread_count": 1},
        {"coverage": {"complete": False}},
        {"total": True},
        {"partial": True},
        {"truncated": True},
        {"truncated": None},
        {"total": 2},
        {"degraded": True},
        {"note": "uncertain"},
        {"epistemic": "partial"},
        {"fanout": True},
    ],
)
def test_incomplete_listing_has_no_directory(change):
    reply = _reply(_file("pkg/reader.py", _symbol("read_frame")))
    assert from_files("org", "code-a", {**reply, **change}) is None


@pytest.mark.parametrize(
    "change",
    [
        {"path": "../other.py"},
        {"path": "/outside.py"},
        {"indexed_commit": "unknown"},
        {"indexed_commit": "0" * 40},
        {"loc": False},
        {"declarations": None},
        {"declarations": [None]},
        {"declarations": [_symbol("a", start_line=True)]},
        {"declarations": [_symbol("a", end_line=10)]},
        {"declarations": [_symbol("a", tier="unknown")]},
        {"declarations": [_symbol("bad\nname")]},
        {"declarations": [_symbol("ok", qualified_name="")]},
    ],
)
def test_an_invalid_sibling_could_hide_another_owner(change):
    file = _file("lib/other.py", _symbol("read_frame"))
    first = _file("pkg/reader.py", _symbol("read_frame"))
    assert from_files("org", "code-a", _reply(first, {**file, **change})) is None


def test_missing_declarations_and_duplicate_paths_are_not_a_complete_catalog():
    file = _file("pkg/reader.py", _symbol("read_frame"))
    assert from_files("org", "code-a", _reply(file, file)) is None
    old = _file("sibling.py")
    del old["declarations"]
    assert from_files("org", "code-a", _reply(file, old)) is None
    assert from_files("org", "code-a", _reply(_file("empty.py"))) is None
    assert (
        from_files("org", "code-a", _reply(file, _file("large.py", *[_symbol("f")] * 8192))) is None
    )
    many = [_file(f"file{i}.py") for i in range(500)]
    assert from_files("org", "code-a", _reply(file, *many)) is None


@pytest.mark.asyncio
async def test_scoped_listing_does_not_accept_a_sibling_or_a_different_extension():
    matches = _file("lib/reader.go", _symbol("ReadFrame", "lib.io::ReadFrame"))
    agent = Mock(org="org")
    agent.transport.post = AsyncMock(
        side_effect=[
            _reply(matches),
            _reply(matches, _file("other/reader.go")),
            _reply(matches, _file("lib/reader.py")),
            _reply(matches, dict(_file("lib/other.go"), namespace="code-b")),
        ]
    )
    client = CodeClient(agent)

    async def load():
        return await client.file_catalog(namespace="code-a", path_prefix="lib/", extension=".go")

    index = await load()
    assert index is not None and index.path_prefix == "lib/" and index.extension == ".go"
    assert index.shortlist("ReadFrame", expected_commit=_HEAD) == ("lib/reader.go",)
    agent.transport.post.assert_awaited_once_with(
        "/v1/code.files",
        {
            "org": "org",
            "namespace": "code-a",
            "glob": "**/*.go",
            "limit": 500,
            "path_prefix": "lib/",
            "include_declarations": True,
        },
    )
    for _ in range(3):
        assert await load() is None


@pytest.mark.asyncio
async def test_invalid_extension_or_directory_cannot_broaden_the_scope():
    agent = Mock(org="org")
    agent.transport.post = AsyncMock()
    for ext, prefix in [
        ("go", ""),
        (".*", ""),
        (".{cpp,go}", ""),
        ("", "lib"),
        ("", "../"),
        ("", "/"),
    ]:
        with pytest.raises(ValueError):
            await CodeClient(agent).file_catalog(
                namespace="code-a", extension=ext, path_prefix=prefix
            )
    agent.transport.post.assert_not_awaited()


def test_two_actions_have_to_share_the_same_owner():
    start = _symbol("start", "app.jobs::Queue::start")
    stop = _symbol("stop", "app.jobs::Queue::stop")
    query = "how does a queue start and stop"
    owner = _file("app/jobs.py", start, stop)
    assert _catalog(owner).shortlist(query, expected_commit=_HEAD) == ("app/jobs.py",)
    split = _file("app/jobs.py", start, _symbol("stop", "app.jobs::Timer::stop"))
    assert not _catalog(split).shortlist(query, expected_commit=_HEAD)
    assert not _catalog(owner).shortlist("how do jobs start and stop", expected_commit=_HEAD)
    assert not _catalog(owner, _file("lib/alternate.py", start, stop)).shortlist(
        query, expected_commit=_HEAD
    )


def test_a_pair_preserves_word_order_and_modifiers():
    file = _file("lib/codec.ts", _symbol("readHeader", "lib.codec::readHeader"))
    assert _catalog(file).shortlist("how to read headers", expected_commit=_HEAD) == (
        "lib/codec.ts",
    )
    for query in ("header read", "read a header", "reader and header"):
        assert not _catalog(file).shortlist(query, expected_commit=_HEAD)
    longer = _file("lib/codec.ts", _symbol("readIDHeader", "lib.codec::readIDHeader"))
    assert not _catalog(longer).shortlist("read header", expected_commit=_HEAD)


def test_competing_modules_block_an_abbreviation():
    file = _file("lib/transport.py", _symbol("cert_verify"))
    query = "certificate verification"
    assert _catalog(file).shortlist(query, expected_commit=_HEAD) == ("lib/transport.py",)
    assert not _catalog(file, _file("lib/certificates.py")).shortlist(query, expected_commit=_HEAD)


def test_a_pair_of_topic_matches_needs_a_third_distinct_word():
    a = _symbol("build_frame_table")
    b = _symbol("verify_frame_length")
    query = "frame format with table and length"
    assert _catalog(_file("lib/codec.py", a, b)).shortlist(query, expected_commit=_HEAD) == (
        "lib/codec.py",
    )
    assert not _catalog(_file("lib/codec.py", a, a)).shortlist(query, expected_commit=_HEAD)
    assert not _catalog(_file("lib/codec.py", a), _file("lib/input.py", b)).shortlist(
        query, expected_commit=_HEAD
    )


def test_a_longer_name_elsewhere_can_own_the_same_phrase():
    owner = _file("lib/codec.py", _symbol("read_packet"))
    alternative = _file("lib/network.py", _symbol("can_read_packet"))
    assert not _catalog(owner, alternative).shortlist("read packet", expected_commit=_HEAD)


def test_a_type_name_can_be_more_specific_than_the_directory():
    item = _file(
        "src/errors.py", _symbol("ProtocolError", "src.errors::ProtocolError", kind="class")
    )
    base = _file("pkg/protocol/core.py", _symbol("connect"))
    q = "how are protocol errors handled"
    assert _catalog(item, base).shortlist(q, expected_commit=_HEAD) == ("src/errors.py",)
    other = _file("pkg/protocol.py", _symbol("connect"))
    assert not _catalog(item, other).shortlist(q, expected_commit=_HEAD)
    other = _file("pkg/extra.py", _symbol("make_protocol_error"))
    assert not _catalog(item, other).shortlist(q, expected_commit=_HEAD)


def test_a_repeated_method_must_have_a_single_owner():
    register = _symbol("register", "src.worker::Job::register")
    topic = "how are workers registered"
    start = _symbol("worker", "src.worker::Job::worker")
    named = _symbol("_run_worker", "src.worker::Job::_run_worker")
    item = _file("src/jobs.py", start, named)
    assert _catalog(item).shortlist(topic, expected_commit=_HEAD) == ("src/jobs.py",)
    assert not _catalog(_file("src/jobs.py", start, register)).shortlist(
        topic, expected_commit=_HEAD
    )
    other = _file("src/jobs.py", start, _symbol("_run_worker", "src.worker::Event::_run_worker"))
    assert not _catalog(other).shortlist(topic, expected_commit=_HEAD)
    assert not _catalog(item, _file("src/base.py", start)).shortlist(topic, expected_commit=_HEAD)


def test_overlapping_names_keep_the_order_of_whole_identifiers():
    parse = _file("pkg/parser.py", _symbol("read_frame_header", "pkg.parser::read_frame_header"))
    read = _file("pkg/reader.py", _symbol("read_frame"))
    cat = _catalog(parse, read)
    check = cat.shortlist
    assert check("Does read_frame_header call read_frame?", expected_commit=_HEAD) == (
        "pkg/parser.py",
        "pkg/reader.py",
    )
    assert check("Does read_frame call read_frame_header?", expected_commit=_HEAD) == (
        "pkg/reader.py",
        "pkg/parser.py",
    )
    assert check(
        "Can pkg.parser::read_frame_header use read_frame twice, then read_frame?",
        expected_commit=_HEAD,
    ) == ("pkg/parser.py", "pkg/reader.py")


def test_both_words_of_a_short_topic_must_have_evidence():
    owner = _file("src/billing.py", _symbol("TaxReceipt", "src.billing::TaxReceipt", kind="class"))
    catalog = _catalog(owner)
    for q in ("billing receipts", "receipt billing"):
        assert catalog.shortlist(q, expected_commit=_HEAD) == ("src/billing.py",)
    for q in ("billing", "billing event", "how billing uses receipts", "billing with"):
        assert not catalog.shortlist(q, expected_commit=_HEAD)
    for name in ("billing_receipts", "list_billing_receipts", "ReceiptForBilling"):
        alternative = _file("lib/tax.py", _symbol(name))
        assert not _catalog(owner, alternative).shortlist("billing receipts", expected_commit=_HEAD)
        assert not _catalog(owner, alternative).shortlist("receipt billing", expected_commit=_HEAD)
    for competitor in (
        "pkg/receipt.py",
        "pkg/receipt/core.ts",
        "pkg/billing.go",
        "pkg/list_billing_receipts.py",
    ):
        assert not _catalog(owner, _file(competitor)).shortlist(
            "billing receipts", expected_commit=_HEAD
        )


def _packet_methods(path: str, *methods: str, include_type: bool = True, owner: str = "Packet"):
    scope = path.rsplit(".", 1)[0].replace("/", ".") + "::" + owner
    rows = [_symbol(m, scope + "::" + m, kind="method") for m in methods]
    if include_type:
        rows.append(_symbol(owner, scope, kind="class"))
    return _file(path, *rows)


def test_variants_of_an_action_need_one_declared_type():
    query = "How does packet validation work?"
    methods = ("validHeader", "validLength", "validChecksum")
    parser = _packet_methods("lib/decode.py", *methods)
    assert _catalog(parser).shortlist(query, expected_commit=_HEAD) == ("lib/decode.py",)
    for item in (
        _packet_methods("lib/decode.py", *methods, include_type=False),
        _packet_methods("lib/decode.py", *methods[:2], methods[1]),
        _packet_methods("lib/decode.py", *methods[:2], "_valid_secret"),
        _packet_methods("lib/decode.py", *methods[:2], "validate_other"),
    ):
        assert not _catalog(item).shortlist(query, expected_commit=_HEAD)
    for competitor in (
        _packet_methods("lib/open.py", "valid_header", "valid_length", "valid_value"),
        _packet_methods("lib/other.py", "valid_name"),
        _file("lib/protect.py", _symbol("packet_validation")),
        _file("lib/protect.py", _symbol("run_packet_validation")),
        _file("lib/packet_validation.py"),
        _file("lib/packetValidation.ts"),
        _file("lib/packet_valid.py"),
        _file("lib/check.py", _symbol("is_packet_valid")),
        _file("lib/packet-validation.go"),
        _file("lib/validation.py"),
        _file("pkg/packet/process.py"),
    ):
        assert not _catalog(parser, competitor).shortlist(query, expected_commit=_HEAD)
    assert not _catalog(parser).shortlist("how a packet invalidates work", expected_commit=_HEAD)


def test_a_longer_name_must_cover_the_action_as_well_as_the_type():
    query = "How does packet validation work over streams?"
    parser = _packet_methods("lib/decode.py", "validHeader", "validLength", "validChecksum")
    other = _file("lib/remote.py", _symbol("read_packet_stream"))
    assert _catalog(parser, other).shortlist(query, expected_commit=_HEAD) == ("lib/decode.py",)
    rival = _file("lib/remote.py", _symbol("check_packet_stream_validation"))
    assert not _catalog(parser, rival).shortlist(query, expected_commit=_HEAD)


def test_a_short_module_name_also_counts_in_a_rival_declaration():
    api = _file("src/api.py", _symbol("fetchToken"))
    assert _catalog(api).shortlist("api token", expected_commit=_HEAD) == ("src/api.py",)
    for rival in (
        _file("lib/get_api_token.py"),
        _file("lib/fetch.py", _symbol("get_api_token")),
        _file("lib/fetch.py", _symbol("apiToken")),
    ):
        assert not _catalog(api, rival).shortlist("api token", expected_commit=_HEAD)


@pytest.mark.parametrize(
    "kind", ["class", "struct", "interface", "type", "trait", "record", "enum"]
)
@pytest.mark.parametrize("owner", ["Packet", "WorkPacket"])
def test_other_type_kinds_can_own_the_same_name(kind, owner):
    parser = _packet_methods(
        "lib/decode.py", "validHeader", "validLength", "validChecksum", owner=owner
    )
    duplicate = _file("lib/remote.ts", _symbol(owner, "pkg.remote::" + owner, kind=kind))
    query = f"How does {owner.lower()} validation work?"
    assert _catalog(parser).shortlist(query, expected_commit=_HEAD) == ("lib/decode.py",)
    assert not _catalog(parser, duplicate).shortlist(query, expected_commit=_HEAD)


@pytest.mark.parametrize("owner", ["Packet", "WorkPacket"])
@pytest.mark.parametrize("query", ["Is the {} valid?", "How does {} validation work?"])
def test_short_action_can_have_a_longer_rival(owner, query):
    parser = _packet_methods(
        "lib/decode.py", "validHeader", "validLength", "validChecksum", owner=owner
    )
    query = query.format(owner.lower())
    assert _catalog(parser).shortlist(query, expected_commit=_HEAD) == ("lib/decode.py",)
    for rival in (
        _file("lib/run_work_packet_validation.py"),
        _file("lib/service.py", _symbol("run_work_packet_validation")),
        _file("lib/service.go", _symbol("RunWorkPacketValidation")),
        _file("lib/service.py", _symbol("run_" + owner.lower() + "_validation")),
    ):
        assert not _catalog(parser, rival).shortlist(query, expected_commit=_HEAD)


@pytest.mark.parametrize(
    ("query", "path", "name"),
    [
        ("packet validation", "lib/validation.py", "send_packet"),
        ("packet valid", "lib/packet.py", "is_valid"),
    ],
)
def test_a_type_and_its_actions_can_compete_with_a_filename(query, path, name):
    parser = _packet_methods("lib/decode.py", "validHeader", "validLength", "validChecksum")
    module = _file(path, _symbol(name))
    assert _catalog(module).shortlist(query, expected_commit=_HEAD) == (path,)
    assert _catalog(parser).shortlist(query, expected_commit=_HEAD) == ("lib/decode.py",)
    for rows in ((parser, module), (module, parser)):
        assert not _catalog(*rows).shortlist(query, expected_commit=_HEAD)


def test_a_method_on_a_different_type_is_not_a_compound_name():
    parser = _packet_methods("lib/decode.py", "validHeader", "validLength", "validChecksum")
    other = _packet_methods("lib/imports.py", "valid", owner="PacketReader")
    query = "How does packet validation work?"
    assert _catalog(parser, other).shortlist(query, expected_commit=_HEAD) == ("lib/decode.py",)
    rival = _file("lib/imports.py", _symbol("PacketReaderValid"))
    assert not _catalog(parser, rival).shortlist(query, expected_commit=_HEAD)


def test_a_group_of_methods_does_not_hide_a_full_match_in_two_declarations():
    query = "How does packet validation work over streams?"
    parser = _packet_methods("lib/decode.py", "validHeader", "validLength", "validChecksum")
    rival = _file("lib/rpc.py", _symbol("read_packet_stream"), _symbol("write_validation_stream"))
    assert _catalog(rival).shortlist(query, expected_commit=_HEAD) == ("lib/rpc.py",)
    assert _catalog(parser).shortlist(query, expected_commit=_HEAD) == ("lib/decode.py",)
    for rows in ((parser, rival), (rival, parser)):
        assert not _catalog(*rows).shortlist(query, expected_commit=_HEAD)


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("Where does the stream list both files in the output?", ("lib/stream.py",)),
        ("What are the two files implementing the stream?", ()),
        ("Which single file defines read_frame and send_frame?", ()),
        ("Which 1 file defines read_frame and send_frame?", ()),
        ("Which two files handle the stream?", ()),
        ("Follow the stream. Where are those two methods defined?", ()),
        ("Which stream merges two files?", ("lib/stream.py",)),
        ("Which 2 files define read_frame and send_frame?", ("lib/parse.py", "lib/send.py")),
        ("Show the three files for read_frame and send_frame", ()),
        ("Which two files define read_frame, send_frame and open_frame?", ()),
    ],
)
def test_a_file_count_can_rule_out_a_topic_or_a_list_of_owners(query, expected):
    catalog = _catalog(
        _file("lib/stream.py", _symbol("Stream", "lib.stream::Stream", kind="class")),
        _file("lib/send.py", _symbol("send_frame", "lib.send::send_frame")),
        _file("lib/parse.py", _symbol("read_frame", "lib.parse::read_frame")),
        _file("lib/open.py", _symbol("open_frame", "lib.open::open_frame")),
    )
    assert catalog.shortlist(query, expected_commit=_HEAD) == expected


def test_each_location_question_needs_its_own_candidate():
    catalog = _catalog(
        _file("lib/stream.py", _symbol("Stream", "lib.stream::Stream", kind="class")),
        _file("lib/send.py", _symbol("send_frame", "lib.send::send_frame")),
        _file("lib/parse.py", _symbol("read_frame", "lib.parse::read_frame")),
    )
    assert catalog.shortlist("Where does the stream end?", expected_commit=_HEAD) == (
        "lib/stream.py",
    )
    question = "Where does the stream end and WHERE does cleanup run?"
    assert not catalog.shortlist(question, expected_commit=_HEAD)
    linked = "Where does read_frame run and where does send_frame enqueue it?"
    assert catalog.shortlist(linked, expected_commit=_HEAD) == ("lib/parse.py", "lib/send.py")
    assert not catalog.shortlist(linked + "\nWhere does the queue drain?", expected_commit=_HEAD)


@pytest.mark.parametrize(
    "question",
    [
        "How can a writer submit another message while pending updates stay ordered?",
        "How does the writer work when the queue is blocked?",
        "How does the writer work if the queue is blocked?",
        "How does the writer work whenever the queue is blocked?",
        "How can a writer submit a message without losing the previous one?",
        "Where is a writer invoked but recursion prevented?",
        "Where is a writer invoked and how do pending updates stay ordered?",
        "While pending updates stay ordered, how can a writer submit another message?",
        "Which module preserves pending updates instead of the writer?",
        "Which module preserves pending updates instead  of the writer?",
        "Which module preserves pending updates rather   than the writer?",
        "Where are the tests for the writer?",
        "Where is the writer documented?",
    ],
)
def test_a_filename_cannot_resolve_a_separate_condition(question):
    catalog = _catalog(
        _file("lib/writer.py", _symbol("Writer", "lib.writer::Writer", kind="class")),
        _file("lib/schedule.py", _symbol("enqueue", "lib.schedule::enqueue")),
    )
    assert not catalog.shortlist(question, expected_commit=_HEAD)
    assert catalog.shortlist("How does the writer work?", expected_commit=_HEAD) == (
        "lib/writer.py",
    )


def test_a_sql_keyword_is_not_an_extra_location_question():
    catalog = _catalog(
        _file("lib/filters.py", _symbol("Filters", "lib.filters::Filters", kind="class"))
    )
    query = "Where do filters build the SQL WHERE clause?"
    assert catalog.shortlist(query, expected_commit=_HEAD) == ("lib/filters.py",)


@pytest.mark.parametrize("kind", ["interface", "trait", "type", "class", "method"])
def test_a_declaration_cannot_settle_which_file_implements_a_contract(kind):
    api = _file("src/types.ts", _symbol("FrameReader", "types::FrameReader", kind=kind))
    concrete = _file("src/bytes.ts", _symbol("ByteReader", "bytes::ByteReader", kind="class"))
    catalog = _catalog(api, concrete)
    for query in (
        "FrameReader",
        "Where is FrameReader defined?",
        "Which file declares FrameReader?",
    ):
        assert catalog.shortlist(query, expected_commit=_HEAD) == ("src/types.ts",)
    for query in (
        "Which file implements FrameReader?",
        "Where is FrameReader implemented?",
        "Show the implementation of FrameReader",
    ):
        assert catalog.shortlist(query, expected_commit=_HEAD) == ()


@pytest.mark.parametrize("suffix", ["ts", "tsx", "mts", "cts"])
@pytest.mark.parametrize("tier", ["treesitter", "scip"])
def test_interface_signatures_cannot_supply_an_implementation_file(suffix: str, tier: str):
    path = f"src/api.{suffix}"
    api = _file(
        path,
        _symbol("readFrame", "src.api::IO::Reader::readFrame", tier=tier),
        _symbol("Reader", "src.api::IO::Reader", kind="interface"),
    )
    catalog = _catalog(api)
    for name in ("readFrame", "Reader.readFrame", "src.api::IO::Reader::readFrame"):
        assert catalog.shortlist(f"Where is {name} implemented?", expected_commit=_HEAD) == ()
        assert catalog.shortlist(f"Which file declares {name}?", expected_commit=_HEAD) == (path,)
        assert catalog.shortlist(name, expected_commit=_HEAD) == (path,)
    assert (
        catalog.shortlist("Show the implementation of Reader.readFrame", expected_commit=_HEAD)
        == ()
    )


def test_a_lowercase_implementation_request_checks_the_declarations_before_the_filename():
    contract = _file(
        "src/types/constructor.ts", _symbol("constructor", "types::constructor", kind="type")
    )
    first = _file("src/open.ts", _symbol("constructor", "open::Channel::constructor"))
    second = _file("src/io.ts", _symbol("constructor", "io::Reader::constructor"))
    catalog = _catalog(contract, first, second)
    assert not catalog.shortlist("Which file implements constructor?", expected_commit=_HEAD)
    assert not catalog.shortlist("Where is constructor implemented?", expected_commit=_HEAD)
    assert catalog.shortlist(
        "Where is Channel.constructor implemented?", expected_commit=_HEAD
    ) == ("src/open.ts",)


def test_a_folded_filename_does_not_implement_the_interface_it_declares():
    reader = _file("src/reader.ts", _symbol("Reader", "src.reader::Reader", kind="interface"))
    catalog = _catalog(reader)
    assert catalog.shortlist("Where is reader implemented?", expected_commit=_HEAD) == ()
    assert catalog.shortlist("Where is Reader defined?", expected_commit=_HEAD) == (
        "src/reader.ts",
    )


def test_a_lowercase_topic_can_still_refer_to_a_concrete_type():
    catalog = _catalog(_file("src/buffer.go", _symbol("buffer", "src::buffer", kind="struct")))
    assert catalog.shortlist("Where is buffer implemented?", expected_commit=_HEAD) == (
        "src/buffer.go",
    )


def test_a_contract_blocks_only_its_own_methods_at_the_same_path():
    contract = _symbol("Reader", "api::Reader", kind="interface")
    other = _symbol("readFrame", "binary::Reader::readFrame")
    query = "Which file implements Reader.readFrame?"
    together = _catalog(_file("api.ts", contract, other))
    apart = _catalog(
        _file("api.ts", contract),
        _file("binary.ts", _symbol("readFrame", "api::Reader::readFrame")),
    )
    assert together.shortlist(query, expected_commit=_HEAD) == ("api.ts",)
    assert apart.shortlist(query, expected_commit=_HEAD) == ("binary.ts",)


def test_implementation_in_a_qualified_name_does_not_change_a_definition_request():
    api = _file("src/api.ts", _symbol("Reader", "implementation::Reader", kind="interface"))
    query = "Which file declares implementation.Reader?"
    assert _catalog(api).shortlist(query, expected_commit=_HEAD) == ("src/api.ts",)


def _script(path="lib.ts"):
    return {
        **_file(path, _symbol("factory", "lib::factory")),
        "local_functions": {"total": 1, "spans": [[0, "readFrame", 3, 5]]},
    }


def _scoped(*files):
    catalog = from_files("org", "code-a", _reply(*files), include_links=True)
    assert catalog
    return catalog


@pytest.mark.parametrize(
    "query",
    [
        "factory.readFrame",
        "lib::factory::readFrame",
        "factory::readFrame",
        "Which file defines factory.readFrame?",
        "Where is factory.readFrame implemented?",
    ],
)
def test_nested_function_requires_a_qualified_name_and_an_explicit_link_request(query):
    script = _script()
    catalog = _scoped(script)
    assert catalog.shortlist(query, expected_commit=_HEAD) == ("lib.ts",)
    assert not catalog.shortlist(query, expected_commit="b" * 40)
    assert not _catalog(script).shortlist(query, expected_commit=_HEAD)
    assert "readFrame" not in catalog._owners
    assert not catalog._links
    for other in (
        "readFrame",
        "Where is readFrame implemented?",
        "other.readFrame",
        "factory.readframe",
    ):
        assert not catalog.shortlist(other, expected_commit=_HEAD)


def test_returned_method_keeps_its_place_and_a_competing_address_has_no_winner():
    script = {**_script(), "local_functions": {"total": 1, "spans": [[0, "open::readFrame", 3, 5]]}}
    catalog = _scoped(script)
    assert catalog.shortlist("factory.open.readFrame", expected_commit=_HEAD) == ("lib.ts",)
    assert not catalog.shortlist("factory.readFrame", expected_commit=_HEAD)
    quoted = _file("adapter.ts", _symbol("open::readFrame", "adapter::factory::open::readFrame"))
    assert not _scoped(script, quoted).shortlist("factory.open.readFrame", expected_commit=_HEAD)
    script["local_functions"]["total"] = 2
    other = {**_script("lib.js"), "local_functions": script["local_functions"]}
    catalog = _scoped(script, other)
    assert len(catalog._locals) == 2
    assert not catalog.shortlist("factory.open.readFrame", expected_commit=_HEAD)


@pytest.mark.parametrize(
    "bad",
    [
        None,
        "cut",
        [[0, "x"]],
        [[True, "readFrame", 3, 5]],
        [[1, "readFrame", 3, 5]],
        [[0, "readFrame", True, 5]],
        [[0, "readFrame", 1, 5]],
        [[0, "readFrame", 3, 7]],
        [[0, "readFrame", 4, 3]],
        [[0, "readFrame", 3, 4]] * 2,
        [[0, "a::", 3, 4]],
        [[0, "x" * 2050, 3, 4]],
        [[0, "readFrame", 3, 4]] * 8192,
    ],
)
def test_incomplete_or_invalid_scope_lists_cannot_leave_an_apparent_unique_match(bad):
    script = _script()
    count = 1 + (len(bad) if isinstance(bad, list) else 1)
    script["local_functions"]["total"] = count
    other = {**_script("lib.js"), "local_functions": {"total": count, "spans": bad}}
    catalog = _scoped(script, other)
    assert not catalog.shortlist("factory.readFrame", expected_commit=_HEAD)
    assert "factory" in catalog._owners


@pytest.mark.parametrize("change", ["missing", "tier", "key", "kind", "script", "overload"])
def test_unusable_scope_metadata_preserves_ordinary_owners(change):
    file = _script()
    owner = file["declarations"][0]
    if change == "missing":
        file.pop("local_functions")
    elif change == "tier":
        owner["tier"] = "scip"
    elif change == "key":
        owner["name"] = "another"
    elif change == "kind":
        owner["kind"] = "interface"
    elif change == "script":
        file["path"] = "lib.py"
    elif change == "overload":
        file["declarations"].append({**owner, "start_line": 1})
    catalog = _scoped(file)
    assert not catalog.shortlist("factory.readFrame", expected_commit=_HEAD)
    assert owner["name"] in catalog._owners


@pytest.mark.parametrize(
    "change", ["missing", "partial", "conflict", "negative", "bool", "malformed"]
)
def test_sparse_scope_counts_cover_all_returned_files(change):
    script = _script()
    script["local_functions"]["total"] = 2
    other = _script("other.ts")
    other["local_functions"] = {"total": 2, "spans": [[0, "writeFrame", 3, 5]]}
    assert _scoped(script, other).shortlist("factory.readFrame", expected_commit=_HEAD) == (
        "lib.ts",
    )
    if change == "missing":
        other.pop("local_functions")
    elif change == "partial":
        other["local_functions"].pop("spans")
    elif change == "malformed":
        other["local_functions"] = None
    else:
        other["local_functions"]["total"] = {"conflict": 3, "negative": -1, "bool": True}[change]
    assert not _scoped(script, other)._locals


@pytest.mark.parametrize("extension", [".vue", ".svelte", ".astro"])
def test_component_and_script_scopes_share_the_same_count(extension):
    script = _script()
    script["local_functions"]["total"] = 2
    component = _script("component" + extension)
    component["local_functions"] = {"total": 2, "spans": [[0, "paintFrame", 3, 5]]}
    component["declarations"][0]["qualified_name"] = "component::factory"
    catalog = _scoped(script, component)
    assert catalog.shortlist("factory.readFrame", expected_commit=_HEAD) == ("lib.ts",)
    assert catalog.shortlist("factory.paintFrame", expected_commit=_HEAD) == (component["path"],)
    component["local_functions"]["spans"][0][1] = "readFrame"
    both = _scoped(script, component)
    assert not both.shortlist("factory.readFrame", expected_commit=_HEAD)
    assert both.shortlist("component::factory::readFrame", expected_commit=_HEAD) == (
        component["path"],
    )


def test_partial_scopes_cannot_make_an_ordinary_qualified_match_unique():
    script = _script()
    public = _file(
        "other.ts",
        _symbol("readFrame", "other::factory::readFrame"),
        _symbol("sendFrame", "other::sendFrame"),
    )
    query = "factory.readFrame"
    assert _scoped(public).shortlist(query, expected_commit=_HEAD) == ("other.ts",)
    assert not _scoped(public, script).shortlist(query, expected_commit=_HEAD)
    script["local_functions"]["total"] = 2
    incomplete = _scoped(public, script)
    assert not incomplete.shortlist(query, expected_commit=_HEAD)
    assert not incomplete.shortlist("Which file defines factory.readFrame?", expected_commit=_HEAD)
    assert incomplete.shortlist("sendFrame", expected_commit=_HEAD) == ("other.ts",)


@pytest.mark.parametrize(
    "query",
    [
        "What code puts a space between the channel and the payload?",
        "Which routine separates the channel from the payload?",
        "How do we select the channel or the payload?",
        "How is the payload split into a channel and a header?",
        "Where does it read the channel then decode the payload?",
        "How do we open a channel with a payload?",
        "How does it convert the channel to a payload?",
        "How are the channel and the payload stored? I saw two entries.",
    ],
)
def test_a_method_suffix_cannot_supply_a_second_subject(query: str) -> None:
    members = _file(
        "lib/transit.py",
        _symbol("channel", "lib.transit::Pipe::channel"),
        _symbol("raw_channel", "lib.transit::Pipe::raw_channel"),
    )
    assert not _catalog(members).shortlist(query, expected_commit=_HEAD)


@pytest.mark.parametrize(
    "query",
    [
        "How are channels opened?",
        "How to open channels?",
        "I selected an entry and got a channel. Where is its identifier assigned?",
    ],
)
def test_a_single_topic_can_still_use_a_related_method(query: str) -> None:
    members = _file(
        "lib/transit.py",
        _symbol("channel", "lib.transit::Pipe::channel"),
        _symbol("raw_channel", "lib.transit::Pipe::raw_channel"),
    )
    assert _catalog(members).shortlist(query, expected_commit=_HEAD) == ("lib/transit.py",)


@pytest.mark.parametrize("verb", ["channel", "register"])
@pytest.mark.parametrize(
    "pattern",
    [
        "Where to {}?",
        "Show me how to {}.",
        "Where is the code to {}?",
        "Find the function to {}.",
        "What is the function to {}?",
        "Which method is used to {}?",
        "Where can I find the code to {}?",
        "Is there a way to {}?",
        "Can you tell me where to {}?",
        "Where does the code decide to {}?",
    ],
)
def test_an_infinitive_can_ask_about_a_single_operation(verb: str, pattern: str) -> None:
    member = f"lib.transit::Pipe::{verb}"
    related = "_do_" + verb
    module = _file(
        "lib/transit.py", _symbol(verb, member), _symbol(related, f"lib.transit::Pipe::{related}")
    )
    action = "open channels" if verb == "channel" else verb
    query = pattern.format(action)
    assert _catalog(module).shortlist(query, expected_commit=_HEAD) == ("lib/transit.py",)


def test_a_filename_and_declaration_for_one_object_only_count_once() -> None:
    module = _file("pkg/parcel.py", _symbol("pack_parcel"))
    catalog = _catalog(module, _file("pkg/queue.py", _symbol("submit")))
    query = (
        "My outgoing parcel has no tracking number. What checks the address and packs the parcel?"
    )
    assert not catalog.shortlist(query, expected_commit=_HEAD)
    supported = _file("pkg/parcel.py", _symbol("pack_parcel"), _symbol("check_address"))
    assert _catalog(supported).shortlist(query, expected_commit=_HEAD) == ("pkg/parcel.py",)
