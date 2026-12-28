"""A catalog can use a witnessed link to corroborate the other requested endpoint."""

from __future__ import annotations

from typing import Any

import pytest
from loom.file_catalog import FileCatalog, from_files

_HEAD = "f" * 40
_QUESTION = "Where does send_batch use the packet encoder and where is it implemented?"


def _entry(path: str, name: str, *links: list[Any], kind: str = "function") -> dict[str, Any]:
    return {
        "path": path,
        "loc": 6,
        "indexed_commit": _HEAD,
        "declarations": [
            {
                "name": name,
                "qualified_name": path.rsplit(".", 1)[0].replace("/", ".") + "::" + name,
                "kind": kind,
                "start_line": 2,
                "end_line": 4,
                "tier": "treesitter",
            }
        ],
        "links": list(links),
    }


def _catalog(*files: dict[str, Any]) -> FileCatalog:
    result = from_files(
        "org",
        "code-lib",
        {
            "files": list(files),
            "total": len(files),
            "truncated": False,
            "as_of": {"commit": _HEAD, "status": "fresh", "stale": False},
        },
        include_links=True,
    )
    assert result is not None
    return result


def _entries() -> tuple[dict[str, Any], dict[str, Any]]:
    return (
        _entry("lib/send.py", "send_batch", [0, 1, 0, "calls"]),
        _entry("lib/frame.py", "packet_encoder"),
    )


def test_one_named_endpoint_and_a_second_topic_can_identify_a_pair():
    first, second = _entries()
    catalog = _catalog(first, second)
    first["links"][0][1] = -1
    second["declarations"][0]["name"] = "mutated"
    assert catalog.shortlist(_QUESTION, expected_commit=_HEAD) == ("lib/send.py", "lib/frame.py")
    assert not catalog.shortlist(_QUESTION, expected_commit="a" * 40)
    assert catalog.shortlist("send_batch", expected_commit=_HEAD) == ("lib/send.py",)


@pytest.mark.parametrize(
    ("query", "target"),
    [
        ("Trace packet.encoder.send_batch", "packet_encoder"),
        ("Trace packet::encoder::send_batch", "packet_encoder"),
        ("Trace send_batch to packet.encoder.send_batch", "packet_encoder"),
        ("Trace packet.encoder.send_batch to send_batch", "packet_encoder"),
        ("Trace send_batch to packet::encoder::send_batch", "packet_encoder"),
        ("Trace packet::encoder::send_batch to send_batch", "packet_encoder"),
        ("Trace send_batch(packet, encoder)", "packet_encoder"),
        ("Trace send_batch(packet, encoder(load()))", "packet_encoder"),
        ("Trace send_batch(packet, encoder(load())", "packet_encoder"),
        ("Trace send_batch(')', packet, encoder)", "packet_encoder"),
        ("Trace send_batch to the packet encoder it might have called", "packet_encoder"),
        ("Trace send_batch to a packet", "trace_packet"),
        ("Find both send_batch and a packet", "find_packet"),
        ("Which files implement send_batch and a packet?", "packet_files"),
    ],
)
def test_a_qualifier_or_command_word_cannot_confirm_the_other_endpoint(query, target):
    catalog = _catalog(
        _entry("packet/encoder.py", "send_batch", [0, 1, 0, "calls"]),
        _entry("lib/frame.py", target),
    )
    assert not catalog.shortlist(query, expected_commit=_HEAD)


@pytest.mark.parametrize("mutual", [False, True])
def test_file_pair_order_follows_the_questions_even_for_mutual_calls(mutual):
    first, second = _entries()
    if mutual:
        second["links"].append([0, 0, 0, "calls"])
    catalog = _catalog(first, second)
    query = "Where is the packet encoder defined and where does send_batch invoke it?"
    assert catalog.shortlist(query, expected_commit=_HEAD) == ("lib/frame.py", "lib/send.py")
    assert catalog.shortlist(_QUESTION, expected_commit=_HEAD) == ("lib/send.py", "lib/frame.py")


def test_a_verb_can_describe_the_named_callers_action():
    caller, _ = _entries()
    catalog = _catalog(caller, _entry("lib/reader.py", "find_packet"))
    query = "How does send_batch find the next packet? Show both files."
    assert catalog.shortlist(query, expected_commit=_HEAD) == ("lib/send.py", "lib/reader.py")
    assert not catalog.shortlist("Trace send_batch and find a packet", expected_commit=_HEAD)


def test_repeated_words_outside_a_qualifier_can_identify_the_other_endpoint():
    catalog = _catalog(
        _entry("packet/encoder.py", "send_batch", [0, 1, 0, "calls"]),
        _entry("lib/frame.py", "packet_encoder"),
    )
    query = "Trace packet.encoder.send_batch to the packet encoder"
    assert catalog.shortlist(query, expected_commit=_HEAD) == ("packet/encoder.py", "lib/frame.py")


def test_a_matching_filename_must_not_hide_a_linked_pair():
    catalog = _catalog(
        _entry("src/persist.ts", "persist", [0, 1, 0, "calls"]),
        _entry("src/queue.ts", "releaseLocks"),
    )
    query = "Where does persist handle an exception, then where are the locks released?"
    assert catalog.shortlist(query, expected_commit=_HEAD) == ("src/persist.ts", "src/queue.ts")


def test_two_questions_can_identify_a_named_caller_and_callee_without_underscores():
    catalog = _catalog(
        _entry("src/batch.ts", "persist", [0, 1, 0, "calls"]),
        _entry("src/queue.ts", "releaseLocks"),
    )
    query = "Where does persist handle an exception and where are the locks released?"
    assert catalog.shortlist(query, expected_commit=_HEAD) == ("src/batch.ts", "src/queue.ts")
    assert not catalog.shortlist(
        "Where does persist run and where are locks?", expected_commit=_HEAD
    )
    assert not catalog.shortlist(
        "Where does persist release locks and where are logs?", expected_commit=_HEAD
    )


@pytest.mark.parametrize(
    "query",
    [
        "Why does send_batch need a packet encoder?",
        "Trace send_batch to an encoder",
        "Trace unknown_task to a packet encoder",
        "Trace send_batch to a packet encoder via missing_step",
        "Find tests for both send_batch and the packet encoder",
        _QUESTION + " Where do errors go?",
    ],
)
def test_weak_unrelated_or_incomplete_support_abstains(query: str):
    assert not _catalog(*_entries()).shortlist(query, expected_commit=_HEAD)


@pytest.mark.parametrize(
    "link",
    [
        None,
        "0:1:0",
        [0, 1, 0],
        [0, 1, 0, "reads"],
        [0, 1, 0, "calls", 1],
        [-1, 1, 0, "calls"],
        [0, -1, 0, "calls"],
        [0, 1, -1, "calls"],
        [0, 0, 0, "calls"],
        [1, 1, 0, "calls"],
        [0, 2, 0, "calls"],
        [False, 1, 0, "calls"],
        [0, True, 0, "calls"],
        [0, 1, 0.0, "calls"],
        [0, 1, 1, "calls"],
        [0, 1, 0, ["calls"]],
        [0, 1, 0, "inherits"],
    ],
)
def test_a_malformed_or_duplicate_link_discards_only_link_suggestions(link: Any):
    first, second = _entries()
    first["links"].append(link)
    catalog = _catalog(first, second)
    assert not catalog.shortlist(_QUESTION, expected_commit=_HEAD)
    assert catalog.shortlist("send_batch", expected_commit=_HEAD) == ("lib/send.py",)


@pytest.mark.parametrize("issue", ["one", "both", "tier", "kind", "duplicate", "many"])
def test_optional_evidence_needs_a_complete_bounded_graph(issue: str):
    first, second = _entries()
    if issue == "one":
        del second["links"]
    elif issue == "both":
        del first["links"]
        del second["links"]
    elif issue == "tier":
        second["declarations"][0]["tier"] = "scip"
    elif issue == "kind":
        first["declarations"][0]["kind"] = "class"
    elif issue == "many":
        first["links"] *= 4097
    else:
        first["links"] *= 2
    catalog = _catalog(first, second)
    assert not catalog.shortlist(_QUESTION, expected_commit=_HEAD)
    assert catalog.shortlist("send_batch", expected_commit=_HEAD) == ("lib/send.py",)


def test_ambiguous_named_owner_or_other_endpoint_needs_a_live_lookup():
    first, second = _entries()
    for name in ("send_batch", "packet_encoder"):
        other = _entry("lib/other.py", name)
        assert not _catalog(first, second, other).shortlist(_QUESTION, expected_commit=_HEAD)
    other = _entry("lib/other.py", "PacketEncoder", kind="class")
    first["links"].append([0, 2, 0, "calls"])
    assert not _catalog(first, second, other).shortlist(_QUESTION, expected_commit=_HEAD)


def test_a_test_file_cannot_supply_the_other_endpoint():
    first, _ = _entries()
    other = _entry("tests/test_send.py", "packet_encoder")
    assert not _catalog(first, other).shortlist(_QUESTION, expected_commit=_HEAD)


def test_a_link_uses_original_positions_across_ignored_files_and_test_rows():
    first, second = _entries()
    first["links"][0][1] = 2
    catalog = _catalog(first, _entry("tests/test_send.py", "test_send"), second)
    assert catalog.shortlist(_QUESTION, expected_commit=_HEAD) == ("lib/send.py", "lib/frame.py")


@pytest.mark.parametrize(
    "query",
    [
        "Where does send_batch use the packet encoder and where do logs go?",
        "Where is the queue and where does send_batch use the packet encoder?",
        "Trace both send_batch and the packet encoder in the tutorials",
    ],
)
def test_clues_on_only_one_side_do_not_settle_an_unrelated_request(query: str):
    assert not _catalog(*_entries()).shortlist(query, expected_commit=_HEAD)


def _java_entries() -> tuple[dict[str, Any], dict[str, Any]]:
    caller = _entry("src/Sender.java", "sendBatch", [0, 1, 0, "calls"])
    target = _entry("src/Codec.java", "encode", kind="function")
    caller["declarations"][0]["qualified_name"] = "src.Sender::Sender.Client.sendBatch"
    target["declarations"][0]["qualified_name"] = "src.Codec::Codec.PacketEncoder.encode"
    return caller, target


def test_java_calls_keep_nested_owners_separate_from_the_module():
    caller, target = _java_entries()
    catalog = _catalog(caller, target)
    expected = ("src/Sender.java", "src/Codec.java")
    assert (
        catalog.shortlist(_QUESTION.replace("send_batch", "sendBatch"), expected_commit=_HEAD)
        == expected
    )
    assert not catalog.shortlist(
        "Trace sendBatch to the codec packet it calls", expected_commit=_HEAD
    )
    target["declarations"][0].update(
        name="encodePacket", qualified_name="src.Codec::Codec$Inner.encodePacket"
    )
    assert (
        _catalog(caller, target).shortlist(
            "Trace sendBatch to the encode packet it calls", expected_commit=_HEAD
        )
        == expected
    )


@pytest.mark.parametrize(
    "qualified",
    [
        "src.Codec::Codec.PacketEncoder.write",
        "src.Missing::Codec.PacketEncoder.encode",
        "src.Codec::Codec..PacketEncoder.encode",
        "src.Codec::Codec.Packet Encoder.encode",
        "src.Codec::Codec::PacketEncoder.encode",
        "src.Codec::Codec.PacketEncoder.encode.",
    ],
)
def test_malformed_java_name_discards_the_link_section(qualified: str):
    caller, target = _java_entries()
    target["declarations"][0]["qualified_name"] = qualified
    first, second = _entries()
    first["links"][0][1] = 3
    catalog = _catalog(caller, target, first, second)
    assert not catalog.shortlist(_QUESTION, expected_commit=_HEAD)
    assert catalog.shortlist("send_batch", expected_commit=_HEAD) == ("lib/send.py",)


def test_nested_java_class_link_survives_alongside_a_python_call():
    caller = _entry("src/Reports.java", "CsvExport", [0, 1, 0, "inherits"], kind="class")
    caller["declarations"][0]["qualified_name"] = "src.Reports::Reports.CsvExport"
    target = _entry("src/RecordWriter.java", "RecordWriter", kind="class")
    first, second = _entries()
    first["links"][0][1] = 3
    catalog = _catalog(caller, target, first, second)
    assert catalog.shortlist(
        "Trace CsvExport to its record writer base class", expected_commit=_HEAD
    ) == ("src/Reports.java", "src/RecordWriter.java")
    assert catalog.shortlist(_QUESTION, expected_commit=_HEAD) == ("lib/send.py", "lib/frame.py")


def test_dotted_method_names_need_a_java_declaration():
    caller, target = _entries()
    target["declarations"][0]["qualified_name"] = "lib.frame::Frame.packet_encoder"
    assert not _catalog(caller, target).shortlist(_QUESTION, expected_commit=_HEAD)


def test_conflicting_declaration_identity_cannot_supply_a_second_endpoint():
    first, second = _entries()
    second["declarations"][0]["name"] = "plain"
    assert not _catalog(first, second).shortlist(_QUESTION, expected_commit=_HEAD)


def test_a_type_relationship_needs_an_inheritance_question():
    first = _entry("pkg/export.py", "CsvExport", [0, 1, 0, "inherits"], kind="class")
    second = _entry("pkg/base.py", "RecordWriter", kind="class")
    catalog = _catalog(first, second)
    query = "Trace CsvExport to its record writer base class"
    assert catalog.shortlist(query, expected_commit=_HEAD) == ("pkg/export.py", "pkg/base.py")
    assert not catalog.shortlist(
        "Trace CsvExport to the record writer it calls", expected_commit=_HEAD
    )


def test_global_type_names_are_valid_alongside_qualified_names():
    first, second = _entries()
    derived = _entry("src/export.h", "CsvExport", [0, 3, 0, "inherits"], kind="class")
    base = _entry("src/base.h", "RecordWriter", kind="class")
    for row in (derived, base):
        declaration = row["declarations"][0]
        declaration["qualified_name"] = declaration["name"]
    catalog = _catalog(first, second, derived, base)
    assert catalog.shortlist(_QUESTION, expected_commit=_HEAD) == ("lib/send.py", "lib/frame.py")
    query = "Trace CsvExport to its record writer base class"
    assert catalog.shortlist(query, expected_commit=_HEAD) == ("src/export.h", "src/base.h")


def test_an_inheritance_target_cannot_be_a_function():
    catalog = _catalog(
        _entry("lib/export.py", "CsvExport", [0, 1, 0, "inherits"], kind="class"),
        _entry("lib/base.py", "RecordWriter"),
    )
    query = "Trace CsvExport to its record writer base class"
    assert not catalog.shortlist(query, expected_commit=_HEAD)


def test_a_call_does_not_establish_inheritance():
    assert not _catalog(*_entries()).shortlist(
        "Trace send_batch to its packet encoder base class", expected_commit=_HEAD
    )


def test_one_inflected_word_cannot_prove_both_parts_of_an_identifier():
    first, _ = _entries()
    second = _entry("lib/clean.py", "released_release")
    query = "Where does send_batch run and where are records released?"
    assert not _catalog(first, second).shortlist(query, expected_commit=_HEAD)


@pytest.mark.asyncio
async def test_only_an_explicit_request_uses_links():
    from unittest.mock import AsyncMock, Mock, call

    from loom.code import CodeClient

    agent = Mock(org="org")
    agent.transport.post = AsyncMock(
        return_value={
            "files": list(_entries()),
            "total": 2,
            "truncated": False,
            "as_of": {"commit": _HEAD, "status": "fresh", "stale": False},
        }
    )
    client = CodeClient(agent)
    plain = await client.file_catalog(namespace="code-lib")
    assert plain and not plain.shortlist(_QUESTION, expected_commit=_HEAD)
    linked = await client.file_catalog(namespace="code-lib", include_links=True)
    assert linked and linked.shortlist(_QUESTION, expected_commit=_HEAD) == (
        "lib/send.py",
        "lib/frame.py",
    )
    request = dict(org="org", namespace="code-lib", glob="**", limit=500, include_declarations=True)
    assert agent.transport.post.await_args_list == [
        call("/v1/code.files", request),
        call("/v1/code.files", {**request, "include_links": True}),
    ]


@pytest.mark.parametrize(
    ("query", "reverse"),
    [
        ("Where does send_batch call the packet encoder and where is it implemented?", False),
        ("Where is the packet encoder and where does send_batch invoke it?", False),
        ("Trace send_batch to the packet encoder it calls", False),
        ("Trace the packet encoder called by send_batch", False),
        ("Trace the call from send_batch to the packet encoder", False),
        ("Trace the call to the packet encoder from send_batch", False),
        ("Trace the call to send_batch from the packet encoder", True),
        ("Trace the call from the packet encoder to send_batch", True),
        ("Where is send_batch defined and where does the packet encoder call it?", True),
        ("Where is send_batch defined and where does it call the packet encoder?", False),
        ("Where is send_batch defined and where is it invoked by the packet encoder?", True),
        ("Where is send_batch defined and where is the packet encoder invoked by it?", False),
        ("Trace send_batch and its caller, the packet encoder", True),
        ("Where is send_batch called by the packet encoder and where is it defined?", True),
    ],
)
@pytest.mark.parametrize(
    "spelling", ["send_batch", "`send_batch`", "send_batch()", "`send_batch()`", "send_batch(rows)"]
)
def test_explicit_call_direction_must_agree_with_the_edge(query, reverse, spelling):
    query = query.replace("send_batch", spelling)
    first, second = _entries()
    forward = _catalog(first, second)
    first["links"] = []
    second["links"] = [[0, 0, 0, "calls"]]
    backward = _catalog(first, second)
    valid, invalid = (backward, forward) if reverse else (forward, backward)
    assert valid.shortlist(query, expected_commit=_HEAD)
    assert not invalid.shortlist(query, expected_commit=_HEAD)


def test_a_subclass_cannot_answer_a_base_class_question():
    base = _entry("lib/a.py", "CsvExport", kind="class")
    child = _entry("lib/b.py", "RecordWriter", [0, 0, 0, "inherits"], kind="class")
    catalog = _catalog(base, child)
    assert not catalog.shortlist(
        "Trace CsvExport to its record writer base class", expected_commit=_HEAD
    )
    assert catalog.shortlist(
        "Trace CsvExport to its record writer subclass", expected_commit=_HEAD
    ) == ("lib/a.py", "lib/b.py")


def test_two_explicit_owners_in_one_file_cannot_be_split_across_clauses():
    first, second = _entries()
    first["declarations"].append(_entry(first["path"], "write_entry")["declarations"][0])
    catalog = _catalog(first, second)
    query = "Where is send_batch defined and where does write_entry handle the packet encoder?"
    assert not catalog.shortlist(query, expected_commit=_HEAD)


_DELEGATION = (
    "A malformed packet sent to PublishFrames leaves the stream in an error state. "
    "Where does dispatch delegate packet validation, and which helper returns the decoding error?"
)
_PUBLISH = """// PublishFrames dispatches a packet.
func (s *Stream) PublishFrames(b []byte) {
    s.frames, s.err = unpack(b)
}
"""
_UNPACK = """// unpack validates a packet.
func unpack(b []byte) ([]Frame, error) {
    frames, err := wire.DecodeFrames(b)
    if err != nil {
        return nil, err
    }
    return frames, nil
}
"""


def _delegation_files(
    caller: str = _PUBLISH, helper: str = _UNPACK
) -> tuple[list[dict[str, Any]], dict[str, str]]:
    files = [
        _entry("stream.go", "PublishFrames", [0, 1, 0, "calls"]),
        _entry("wire.go", "unpack"),
    ]
    sources = {"stream.go": caller, "wire.go": helper}
    for file, name in zip(files, ("Stream::PublishFrames", "unpack"), strict=True):
        source = sources[file["path"]]
        loc = source.count("\n") + 1
        file.update(size_bytes=len(source.encode()), loc=loc)
        file["declarations"][0].update(
            qualified_name="/.stream::" + name, start_line=2, end_line=loc - 1
        )
    return files, sources


@pytest.mark.parametrize(
    "query",
    [
        _DELEGATION,
        "Where does Stream.PublishFrames delegate frame validation and what function propagates the decode error?",
    ],
)
def test_a_delegated_error_needs_the_link_and_both_function_bodies(query: str):
    files, sources = _delegation_files()
    catalog = _catalog(*files)
    eager = catalog.with_sources(sources, expected_commit=_HEAD)
    reads = []

    def read(commit: str, paths: tuple[str, ...]) -> dict[str, str]:
        reads.append((commit, paths))
        return sources

    deferred = catalog.defer_sources(read, expected_commit=_HEAD)
    assert eager and deferred
    assert not catalog.shortlist(query, expected_commit=_HEAD)
    assert catalog.source_paths_for(query, expected_commit=_HEAD) == tuple(sources)
    for client in (eager, deferred):
        assert not client.shortlist(query, expected_commit="a" * 40)
        assert client.shortlist(query, expected_commit=_HEAD) == ("stream.go", "wire.go")
    assert reads == [(_HEAD, tuple(sources))]


@pytest.mark.parametrize("receiver", ["Reader", "Writer"])
def test_a_method_call_must_bind_to_the_receiver_that_returns_the_error(receiver: str):
    caller = _PUBLISH.replace("b []byte", f"r *{receiver}, b []byte").replace(
        "unpack(b)", "r.unpack(b)\n    _, _ = report(s.err)"
    )
    helper = _UNPACK.replace("func unpack", "func (r *Reader) unpack").replace(
        "wire.DecodeFrames", "frameDecodeFunc"
    )
    files, sources = _delegation_files(caller, helper)
    files[1]["declarations"][0]["qualified_name"] = "/.stream::Reader::unpack"
    local = _catalog(*files).with_sources(sources, expected_commit=_HEAD)
    assert local
    expected = ("stream.go", "wire.go") if receiver == "Reader" else ()
    assert local.shortlist(_DELEGATION, expected_commit=_HEAD) == expected
    assert not local.shortlist(_DELEGATION.replace("decoding", "frame"), expected_commit=_HEAD)


def test_an_oversized_listing_cannot_trigger_reads_for_delegation():
    files, sources = _delegation_files()
    blank = "\n" * 65_536
    extra = _entry("empty.go", "empty")
    extra.update(loc=len(blank) + 1, size_bytes=len(blank), declarations=[])
    files.append(extra)
    sources["empty.go"] = blank
    catalog = _catalog(*files)
    assert catalog.source_paths
    assert not catalog.source_paths_for(_DELEGATION, expected_commit=_HEAD)
    local = catalog.with_sources(sources, expected_commit=_HEAD)
    assert local and not local.shortlist(_DELEGATION, expected_commit=_HEAD)


@pytest.mark.parametrize(
    "query",
    [
        _DELEGATION.replace("decoding", "encoding"),
        _DELEGATION.replace("decoding", "frame"),
        _DELEGATION.replace("sent to", "sent from"),
        _DELEGATION.replace("sent to", "unrelated to"),
        _DELEGATION.replace("malformed", "valid"),
        _DELEGATION.replace("stream", "warehouse"),
        _DELEGATION.replace("error state", "successful state"),
        _DELEGATION.replace("error state", "error state while flushing"),
        _DELEGATION.replace("sent to", "provided by"),
        _DELEGATION.replace("dispatch", "billing"),
        _DELEGATION.replace("packet validation", "packet deletion"),
        _DELEGATION.replace("packet validation", "packet format"),
        _DELEGATION.replace("packet validation", "packet validation and logging"),
        _DELEGATION.replace("packet validation", "stream validation"),
        _DELEGATION.replace("error state", "error state and sends a receipt"),
        _DELEGATION.replace("packet", "invoice"),
        _DELEGATION.replace("packet validation", "invoice validation"),
        _DELEGATION.replace("delegate", "skip"),
        _DELEGATION.replace("delegate", "not delegate"),
        _DELEGATION.replace("which helper", "which test helper"),
        _DELEGATION.replace("which helper", "which caller"),
        _DELEGATION.replace("which helper", "which helper in BatchQueue"),
        _DELEGATION + " Where are the tests?",
        "Where does PublishFrames delegate validation?",
        "Where does PublishFrames delegate validation and decoding?",
        "Where does unpack delegate validation and which helper returns the decoding error?",
    ],
)
def test_a_direct_call_cannot_explain_a_different_delegation(query: str):
    files, sources = _delegation_files()
    local = _catalog(*files).with_sources(sources, expected_commit=_HEAD)
    assert local and not local.shortlist(query, expected_commit=_HEAD)


@pytest.mark.parametrize(
    ("caller", "helper"),
    [
        (_PUBLISH.replace("unpack(b)", "other(b)"), _UNPACK),
        (_PUBLISH.replace("unpack(b)", "other.unpack(b)"), _UNPACK),
        (_PUBLISH.replace("    s.frames", "    s.other, s.err = second(b)\n    s.frames"), _UNPACK),
        (_PUBLISH.replace("s.err", "_"), _UNPACK),
        (_PUBLISH, _UNPACK.replace("err != nil", "err == nil")),
        (_PUBLISH, _UNPACK.replace("frames, err :=", "if true {\n        frames, err :=")),
        (_PUBLISH, _UNPACK.replace("frames, err :=", "try := func() {\n        frames, err :=")),
        (_PUBLISH, _UNPACK.replace("unpack validates", "another validates")),
        (_PUBLISH, _UNPACK.replace("unpack validates", "unpack deletes")),
        (_PUBLISH, _UNPACK.replace("unpack validates", "unpack never validates")),
        (_PUBLISH, _UNPACK.replace("unpack validates", "unpack encodes or validates")),
        (_PUBLISH, _UNPACK.replace("unpack validates", "unpack handles code which validates")),
        (_PUBLISH, _UNPACK.replace("a packet.", "a packet format.").replace("validates", "reads")),
        (_PUBLISH, _UNPACK.replace("return nil, err", "return nil, other")),
        (_PUBLISH, _UNPACK.replace("wire.DecodeFrames", "wire.ValidateFrames // DecodeFrames")),
        (_PUBLISH, _UNPACK.replace("frames, err :=", "// frames, err :=")),
        (
            _PUBLISH,
            _UNPACK.replace("frames, err :=", "/* frames, err :=").replace(
                "return frames", "*/ return frames"
            ),
        ),
    ],
)
def test_a_delegated_error_cannot_come_from_a_comment_or_a_different_value(caller, helper):
    files, sources = _delegation_files(caller, helper)
    local = _catalog(*files).with_sources(sources, expected_commit=_HEAD)
    assert local and not local.shortlist(_DELEGATION, expected_commit=_HEAD)


@pytest.mark.parametrize("case", ["bare", "tier", "short", "owner", "nested", "package"])
def test_a_call_requires_a_qualified_owner_and_complete_parser_spans(case: str):
    files, sources = _delegation_files()
    caller, target = [f["declarations"][0] for f in files]
    if case == "bare":
        caller["qualified_name"] = "PublishFrames"
    elif case == "tier":
        target["tier"] = "scip"
    elif case == "short":
        target["end_line"] -= 1
    elif case == "owner":
        caller["qualified_name"] = "/.stream::Other::PublishFrames"
    elif case == "nested":
        target["qualified_name"] = "/.stream::Receiver::unpack"
    else:
        target["qualified_name"] = "/.other::unpack"
    catalog = _catalog(*files)
    if case == "bare":
        assert not catalog.source_paths_for(_DELEGATION, expected_commit=_HEAD)
    assert not catalog.source_paths_for(_DELEGATION, expected_commit="0" * 40)
    local = catalog.with_sources(sources, expected_commit=_HEAD)
    assert local and not local.shortlist(_DELEGATION, expected_commit=_HEAD)


@pytest.mark.parametrize("case", ["absent", "reverse", "multiple", "same_name", "same_target"])
def test_unresolved_or_competing_delegation_does_not_even_plan_a_source_read(case: str):
    files, sources = _delegation_files()
    if case in ("absent", "reverse"):
        files[0]["links"] = []
        if case == "reverse":
            files[1]["links"] = [[0, 0, 0, "calls"]]
    else:
        extra = _delegation_files()[0][0 if case == "same_name" else 1]
        other = extra["path"]
        extra.update(path="other.go", links=[])
        files.append(extra)
        sources["other.go"] = sources[other]
        if case == "multiple":
            extra["declarations"][0].update(qualified_name="/.stream::send", name="send")
            files[0]["links"].append([0, 2, 0, "calls"])
    catalog = _catalog(*files)
    assert not catalog.source_paths_for(_DELEGATION, expected_commit=_HEAD)
    local = catalog.with_sources(sources, expected_commit=_HEAD)
    assert local and not local.shortlist(_DELEGATION, expected_commit=_HEAD)


@pytest.mark.parametrize(
    "second",
    [
        "s.other, s.err = second(b) // also parse",
        "s.other, s.err = second(trim(b))",
        "s.other,s.err=second(b)",
        "if x,err := second(b); err != nil { return }",
        "x, err := load(b); _ = x",
        "s.other, s.err =\n         second(b)",
        "s.other,\n         s.err = second(b)",
        "s.err = second(b)",
    ],
)
def test_other_error_assignments_cannot_hide_behind_their_right_hand_side(second):
    files, sources = _delegation_files(
        _PUBLISH.replace("    s.frames", f"    {second}\n    s.frames")
    )
    local = _catalog(*files).with_sources(sources, expected_commit=_HEAD)
    assert local and not local.shortlist(_DELEGATION, expected_commit=_HEAD)


@pytest.mark.parametrize("old", ["packet", "dispatch"])
def test_the_caller_supplies_the_context_instead_of_an_unrelated_method(old):
    files, sources = _delegation_files(_PUBLISH + "func (s *Stream) BillInvoice() {}\n")
    rows = files[0]["declarations"]
    rows[0]["end_line"] = 4
    rows.append(
        dict(
            rows[0],
            name="BillInvoice",
            qualified_name="/.stream::Stream::BillInvoice",
            start_line=5,
            end_line=5,
        )
    )
    local = _catalog(*files).with_sources(sources, expected_commit=_HEAD)
    assert local and not local.shortlist(_DELEGATION.replace(old, "invoice"), expected_commit=_HEAD)


def test_an_ignored_result_does_not_compete_with_the_observed_error():
    files, sources = _delegation_files(
        _PUBLISH.replace("    s.frames", "    s.last, _ = previous(b)\n    s.frames")
    )
    local = _catalog(*files).with_sources(sources, expected_commit=_HEAD)
    assert local and local.shortlist(_DELEGATION, expected_commit=_HEAD) == ("stream.go", "wire.go")


@pytest.mark.parametrize(
    "description",
    [
        "returns packets without validation",
        "returns no validation errors",
        "returns packet validation failures",
        "skips packet validation",
    ],
)
def test_only_a_positive_action_on_the_helper_counts(description):
    files, sources = _delegation_files(helper=_UNPACK.replace("validates a packet", description))
    local = _catalog(*files).with_sources(sources, expected_commit=_HEAD)
    assert local and not local.shortlist(_DELEGATION, expected_commit=_HEAD)


@pytest.mark.parametrize(
    "outcome",
    ["prevents a stream failure", "clears the stream error", "leaves the stream with no error"],
)
def test_a_failure_in_the_helper_does_not_establish_recovery(outcome):
    files, sources = _delegation_files()
    local = _catalog(*files).with_sources(sources, expected_commit=_HEAD)
    assert local and not local.shortlist(
        _DELEGATION.replace("leaves the stream in an error state", outcome), expected_commit=_HEAD
    )


@pytest.mark.parametrize(
    "before",
    [
        "_, _ = unpack(b)\n    unpack := s.fallback",
        "_, _ = unpack(b)\n    var unpack decoder",
        "_, _ = unpack(b)\n    const unpack = other",
    ],
)
def test_a_shadowed_helper_may_have_a_different_error(before):
    files, sources = _delegation_files(
        _PUBLISH.replace("    s.frames", f"    {before}\n    s.frames")
    )
    local = _catalog(*files).with_sources(sources, expected_commit=_HEAD)
    assert local and not local.shortlist(_DELEGATION, expected_commit=_HEAD)


def test_the_call_that_returns_the_error_must_be_on_the_same_receiver():
    caller = _PUBLISH.replace("b []byte", "r *Reader, w *Writer, b []byte").replace(
        "    s.frames, s.err = unpack(b)",
        "    _, _ = r.unpack(b)\n    if r := w; r != nil {\n        s.frames, s.err = r.unpack(b)\n    }",
    )
    files, sources = _delegation_files(
        caller, _UNPACK.replace("func unpack", "func (r *Reader) unpack")
    )
    files[1]["declarations"][0]["qualified_name"] = "/.stream::Reader::unpack"
    local = _catalog(*files).with_sources(sources, expected_commit=_HEAD)
    assert local and not local.shortlist(_DELEGATION, expected_commit=_HEAD)


@pytest.mark.parametrize(
    "action, expected",
    [
        ("return s.addRule(r)", True),
        ("return s.addRule(newRule(r))", True),
        ("r, _ = previous(b)\n    return s.addRule(r)", False),
        ("other, _ = previous(b)\n    return s.addRule(r)", True),
        (
            "if s.err != nil {\n        var r []Frame\n        return s.addRule(r)\n    }\n    return s",
            False,
        ),
        ("if s.err != nil {\n        return s\n    }\n    return s.addRule(r)", True),
        ("return s.addRule(oldRule)", False),
        ("return s.deleteRule(r)", False),
        ("return s.addRule(oldRule) // s.addRule(r)", False),
    ],
)
def test_registering_a_pattern_requires_adding_the_returned_value(action, expected):
    caller = (
        "// LoadRules accepts a regex.\n"
        "func (s *Stream) LoadRules(b []byte) *Stream {\n"
        "    var r []Frame\n"
        "    r, s.err = unpack(b)\n"
        f"    {action}\n"
        "}\n"
    )
    files, sources = _delegation_files(caller)
    files[0]["declarations"][0].update(
        name="LoadRules", qualified_name="/.stream::Stream::LoadRules"
    )
    local = _catalog(*files).with_sources(sources, expected_commit=_HEAD)
    assert local
    q = (
        "A bad pattern given to LoadRules. Where does registration delegate pattern validation "
        "and what function returns a decoding error?"
    )
    assert local.shortlist(q, expected_commit=_HEAD) == (
        ("stream.go", "wire.go") if expected else ()
    )


@pytest.mark.parametrize(
    "question",
    [
        "Find the tests for send_batch and packet_encoder.",
        "Find the caller of send_batch and packet_encoder.",
        "Find the callers of send_batch and packet_encoder.",
        "Locate the documentation for send_batch and packet_encoder.",
        "Who calls send_batch and packet_encoder?",
        "Show me the examples for send_batch and packet_encoder.",
        "Where are send_batch and packet_encoder used?",
        "Show me references to send_batch and packet_encoder.",
        "Which function invokes send_batch and packet_encoder?",
        "Find the callers of packet_encoder and send_batch.",
        "Where are both send_batch and packet_encoder tested?",
    ],
)
def test_naming_an_operation_and_its_helper_does_not_find_other_artifacts(question: str) -> None:
    catalog = _catalog(*_entries())
    assert not catalog.shortlist(question, expected_commit=_HEAD)


@pytest.mark.parametrize(
    "question",
    [
        "Find the send_batch and packet_encoder implementations.",
        "Trace send_batch to packet_encoder.",
        "Where does send_batch invoke packet_encoder?",
        "Which files define send_batch and packet_encoder?",
        "Show the caller send_batch and its callee packet_encoder.",
        "Show send_batch, the caller of packet_encoder.",
        "Find send_batch and its helper packet_encoder.",
        "Trace send_batch to packet_encoder, its callee.",
    ],
)
def test_a_named_call_can_still_identify_both_endpoints(question: str) -> None:
    catalog = _catalog(*_entries())
    assert catalog.shortlist(question, expected_commit=_HEAD) == ("lib/send.py", "lib/frame.py")


@pytest.mark.parametrize(
    "question",
    [
        "The documentation is outdated. Where are send_batch and packet_encoder implemented?",
        "Where are send_batch and packet_encoder defined? I saw them used together.",
        "Our tests don't build. Find the declarations of send_batch and packet_encoder.",
        "Find send_batch and packet_encoder. The examples don't work.",
    ],
)
def test_the_requested_files_are_distinct_from_a_problem_report(question: str) -> None:
    catalog = _catalog(*_entries())
    assert catalog.shortlist(question, expected_commit=_HEAD) == ("lib/send.py", "lib/frame.py")


def test_a_named_caller_can_have_two_named_callees() -> None:
    a, b = _entries()
    a["links"].append([0, 2, 0, "calls"])
    catalog = _catalog(a, b, _entry("lib/log.py", "log_result"))
    query = "Find send_batch, the caller of packet_encoder and log_result."
    assert catalog.shortlist(query, expected_commit=_HEAD) == (
        "lib/send.py",
        "lib/frame.py",
        "lib/log.py",
    )


@pytest.mark.parametrize(
    "report,action,wants_files",
    [
        (
            "The tests call send_batch and packet_encoder.",
            "Where are send_batch and packet_encoder implemented?",
            True,
        ),
        (
            "The documentation names send_batch and packet_encoder.",
            "Please show me where they are defined.",
            True,
        ),
        ("I saw send_batch and packet_encoder.", "Where are their tests?", False),
        ("I saw send_batch and packet_encoder.", "Who calls them?", False),
        ("I saw send_batch and packet_encoder.", "Show me the documentation.", False),
        ("I use send_batch and packet_encoder.", "Find references to both.", False),
    ],
)
def test_the_request_sets_the_role_of_names_in_a_report(
    report: str, action: str, wants_files: bool
) -> None:
    catalog = _catalog(*_entries())
    query = f"{report} {action}"
    expected = ("lib/send.py", "lib/frame.py") if wants_files else ()
    assert catalog.shortlist(query, expected_commit=_HEAD) == expected
