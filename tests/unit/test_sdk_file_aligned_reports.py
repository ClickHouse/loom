"""Evidence about the failure and the response must agree in executable source."""

from __future__ import annotations

from unittest.mock import Mock

import pytest
from loom import file_passage_terms as terms
from loom.file_sources import _digest

from tests.unit.test_sdk_file_sources import _COMMIT, _catalog

_OWNER = "src/pipeline.py"
_OBS = "After a network interruption the stream resumes with a broken frame."
_ASK = "Where does the decoder skip damaged frames and recover the next complete frame?"
_STEP = "Where does the decoder recover the next complete frame before accepting more input?"
_IMPL = (
    "def consume(network_stream):\n"
    "    for frame in network_stream.resume_after_interruption():\n"
    "        if frame.broken or frame.damaged:\n"
    "            continue\n"
    "        yield decoder.recover_next_complete_frame(frame)\n"
)
_TEXT = {
    _OWNER: _IMPL,
    "src/audit.py": "def log_bad_frame(frame):\n    return frame.describe()\n",
    "src/cache.py": "def clear():\n    return cache.clear()\n",
    "src/upload.py": "def upload(stream):\n    return send(stream.read())\n",
    "src/socket.py": "def open_socket():\n    return network.socket()\n",
}


def _path(files: dict[str, str], ask: str = _STEP, obs: str = _OBS) -> str:
    docs, _ = terms.build(_catalog(files), files, _digest)
    return terms.colocated(docs, obs, ask, _digest)


@pytest.mark.parametrize(
    "observation",
    [
        _OBS,
        "After bypassing the cache the stream resumes with a broken frame.",
        "After disregarding the warning the stream resumes with a broken frame.",
    ],
)
def test_ignoring_a_bad_input_is_an_action_with_a_subject(observation: str) -> None:
    q = observation + " " + _ASK
    catalog = _catalog(_TEXT)
    read = Mock(return_value=_TEXT)
    deferred = catalog.defer_sources(read, expected_commit=_COMMIT)
    eager = catalog.with_sources(_TEXT, expected_commit=_COMMIT)
    assert deferred and eager
    assert deferred.shortlist(q, expected_commit=_COMMIT) == (_OWNER,)
    assert eager.shortlist(q, expected_commit=_COMMIT) == (_OWNER,)
    read.assert_called_once_with(_COMMIT, tuple(_TEXT))


def test_runtime_type_choice_is_a_behavior() -> None:
    files = {
        **_TEXT,
        _OWNER: _IMPL.replace(
            "yield decoder.recover_next_complete_frame(frame)",
            "yield decoder.choose_specific_class(frame)",
        ),
    }
    query = _OBS + " How does the decoder pick the most specific class when the frame arrives?"
    catalog = _catalog(files)
    view = catalog.with_sources(files, expected_commit=_COMMIT)
    assert view and view.shortlist(query, expected_commit=_COMMIT) == (_OWNER,)


def test_repetition_cannot_replace_a_common_passage() -> None:
    assert _path(_TEXT) == _OWNER
    split = _IMPL.replace("        yield", "\n" * 24 + "        yield")
    assert not _path({**_TEXT, _OWNER: split}, ask="How does the decoder recover complete inputs?")


def test_comments_and_declarations_alone_cannot_answer() -> None:
    assert not _path({**_TEXT, _OWNER: "def marker(): return 0\n# " + _OBS + "\n# " + _STEP + "\n"})
    assert not _path(
        {**_TEXT, _OWNER: "def decoder_recover_complete_broken_network_frame(): pass\n"}
    )


def test_near_duplicate_bodies_leave_the_choice_to_search() -> None:
    assert not _path({**_TEXT, "src/duplicate.py": _IMPL})
    assert not _path({**_TEXT, "src/duplicate.py": _IMPL.replace("network_stream", "stream")})


def test_the_same_subject_is_insufficient() -> None:
    assert not _path(
        _TEXT,
        "Where does the network stream store its archived frame?",
        "A broken frame interrupts the whole network stream.",
    )


@pytest.mark.parametrize(
    "ask",
    [
        "Skip the decoder. Where does the decoder recover each frame?",
        "Where does the decoder skip damaged frames in the tests?",
        "Where does the decoder skip damaged frames except in the archive?",
        "Where does the decoder skip damaged frames without reading this file?",
        "How does the decoder pick the most specific class and where is this class defined?",
        "How does the decoder pick the most specific class and use another method?",
    ],
)
def test_other_requests_do_not_enter_the_new_check(ask: str) -> None:
    from loom import file_sources

    assert not file_sources._aligned_question(_OBS + " " + ask)


def test_a_repeated_subject_needs_a_clear_operation_in_the_same_passage() -> None:
    assert (
        _path(_TEXT, "How does the decoder recover a broken frame?", "I have a broken frame.")
        == _OWNER
    )
    assert not _path(
        _TEXT, "How does the decoder discard a broken frame?", "I have a broken frame."
    )


def test_a_handoff_needs_multiple_checks_even_with_a_strong_first_step() -> None:
    from loom import file_sources

    q = (
        _OBS
        + " How does a broken frame lead to the loop that tries to recover the next complete frame?"
    )
    assert file_sources._report_question(q)
    assert not file_sources._aligned_question(q)
    catalog = _catalog(_TEXT).with_sources(_TEXT, expected_commit=_COMMIT)
    assert catalog and not catalog._aligned_path(q, file_sources._report_question(q))


def test_a_literal_cannot_supply_the_only_action_terms() -> None:
    body = _IMPL.replace(" or frame.damaged", "").replace(
        "yield decoder.recover_next_complete_frame(frame)",
        'log("decoder recover next complete frame")',
    )
    files = {**_TEXT, _OWNER: body}
    assert not _path(files, ask=_ASK)
    eager = _catalog(files).with_sources(files, expected_commit=_COMMIT)
    assert eager and not eager.shortlist(_OBS + " " + _ASK, expected_commit=_COMMIT)


@pytest.mark.parametrize(
    "value",
    [
        "frame",
        "'recover next complete frame'",
        "'skip damaged frames and recover the next complete frame'",
    ],
)
@pytest.mark.parametrize("competing", [True, False])
def test_a_logger_cannot_supply_the_action(value: str, competing: bool) -> None:
    files = {
        **_TEXT,
        _OWNER: (
            "def audit(network_stream, decoder):\n"
            "    for frame in network_stream.resume_after_interruption():\n"
            "        if frame.broken or frame.damaged:\n"
            f"            decoder.log({value})\n"
        ),
        "src/restart.py": (
            "def consume(frames, decoder):\n"
            "    for frame in frames:\n"
            "        if frame.damaged:\n"
            "            continue\n"
            "        yield decoder.recover_next_complete_frame(frame)\n"
        ),
    }
    if not competing:
        del files["src/restart.py"]
    query = _OBS + " " + _ASK
    catalog = _catalog(files)
    eager = catalog.with_sources(files, expected_commit=_COMMIT)
    deferred = catalog.defer_sources(lambda *_: files, expected_commit=_COMMIT)
    assert eager and not eager.shortlist(query, expected_commit=_COMMIT)
    assert deferred and not deferred.shortlist(query, expected_commit=_COMMIT)


@pytest.mark.parametrize(
    "extra",
    [
        ", and leave out the pipeline",
        ", search only in upload",
        ", only in upload",
        ", and work only on upload",
    ],
)
def test_a_qualified_question_cannot_invite_a_global_read(extra: str) -> None:
    query = _OBS + " " + _ASK[:-1] + extra + "?"
    catalog = _catalog(_TEXT)
    read = Mock(return_value=_TEXT)
    deferred = catalog.defer_sources(read, expected_commit=_COMMIT)
    eager = catalog.with_sources(_TEXT, expected_commit=_COMMIT)
    assert deferred and not deferred.shortlist(query, expected_commit=_COMMIT)
    read.assert_not_called()
    assert eager and not eager.shortlist(query, expected_commit=_COMMIT)


def test_a_later_return_cannot_make_a_stub_executable() -> None:
    stub = "def decoder_recover_complete_broken_network_frame(): pass\n"
    files = {**_TEXT, _OWNER: stub + "\n" * 24 + "def unrelated(): return 0\n"}
    assert not _path(files)
    eager = _catalog(files).with_sources(files, expected_commit=_COMMIT)
    assert eager and not eager.shortlist(_OBS + " " + _ASK, expected_commit=_COMMIT)


@pytest.mark.parametrize(
    "prefix",
    [
        "Please leave out the pipeline.",
        "Only inspect relay.",
        "Search only in transport.",
        "Ignoring the pipeline.",
        "Skipping the pipeline.",
        "Outside of the pipeline.",
        "Limited to transport.",
        "Apart from the pipeline.",
        "Please look only under transport.",
        "Please consider only transport.",
        "Please work exclusively in transport.",
        "We want only transport.",
        "Strictly within transport.",
        "Strictly in transport.",
        "Please keep this to transport.",
        "Please open the relay first.",
    ],
)
def test_restrictions_before_the_observation_prevent_a_cold_read(prefix: str) -> None:
    q = " ".join((prefix, _OBS, _ASK))
    catalog = _catalog(_TEXT)
    read = Mock(return_value=_TEXT)
    deferred = catalog.defer_sources(read, expected_commit=_COMMIT)
    assert deferred and not deferred.shortlist(q, expected_commit=_COMMIT)
    read.assert_not_called()
    assert not catalog.source_paths_for(q, expected_commit=_COMMIT)


@pytest.mark.parametrize(
    "extra",
    [
        "limited to upload",
        "restricted to upload",
        "and restrict the answer to upload",
        "skipping the pipeline",
        "ignoring the pipeline",
        "outside the pipeline",
        "exclusively in transport",
        "considering only transport",
        "but only transport",
        "apart from the pipeline",
        "other than pipeline",
    ],
)
def test_exclusions_inside_the_question_limit_what_may_be_read(extra: str) -> None:
    test_a_qualified_question_cannot_invite_a_global_read(", " + extra)


@pytest.mark.parametrize("value", ["frame", "'recover next complete frame'"])
@pytest.mark.parametrize(
    "actor",
    [
        "the decoder",
        "our decoder",
        "my decoder",
        "the stream decoder",
        "our network stream decoder",
    ],
)
@pytest.mark.parametrize(
    "ask",
    [
        _ASK,
        "How does the decoder pick the most specific class when the frame arrives?",
        "Where does the decoder recover the complete frame after a failure?",
    ],
)
def test_the_actor_cannot_be_the_only_action_word(value: str, actor: str, ask: str) -> None:
    body = (
        "def audit(network_stream, decoder):\n    for frame in network_stream.resume_after_interruption():\n        if frame.broken:\n            decoder.log("
        + value
        + ")\n"
    )
    files = {**_TEXT, _OWNER: body}
    q = _OBS + " " + ask.replace("the decoder", actor)
    catalog = _catalog(files)
    eager = catalog.with_sources(files, expected_commit=_COMMIT)
    deferred = catalog.defer_sources(lambda *_: files, expected_commit=_COMMIT)
    assert eager and not eager.shortlist(q, expected_commit=_COMMIT)
    assert deferred and not deferred.shortlist(q, expected_commit=_COMMIT)


@pytest.mark.parametrize("name", ["match", "case", "panic", "defer", "switch"])
def test_an_identifier_is_not_a_control_statement(name: str) -> None:
    files = {
        **_TEXT,
        _OWNER: f"def recover_next_complete_frame(decoder, network_stream, {name}):\n    pass\n",
    }
    assert not _path(files, ask=_ASK)
    eager = _catalog(files).with_sources(files, expected_commit=_COMMIT)
    assert eager and not eager.shortlist(_OBS + " " + _ASK, expected_commit=_COMMIT)


@pytest.mark.parametrize(
    ("ext", "body"),
    [
        ("js", "function recoverNextCompleteFrame(decoder, networkStream, {return: finish}) {}"),
        ("js", "function recoverNextCompleteFrame(decoder, networkStream, $return) {}"),
        ("js", "function recoverNextCompleteFrame(decoder, networkStream) {decoder.return();}"),
        (
            "ts",
            "function recoverNextCompleteFrame(decoder: Decoder, networkStream: { return(): void }): void {}",
        ),
        (
            "rs",
            "fn recover_next_complete_frame(decoder: usize, network_stream: usize, r#match: usize) {}",
        ),
        (
            "ts",
            "function recoverNextCompleteFrame(decoder: Decoder, networkStream: { return /* optional */ (): void }): void {}",
        ),
        (
            "js",
            "function recoverNextCompleteFrame(decoder, networkStream) { const opts = {return /* note */: decoder}; }",
        ),
        (
            "js",
            "function recoverNextCompleteFrame(decoder, networkStream) { const opts = {return\n : decoder}; }",
        ),
        (
            "rs",
            "fn recover_next_complete_frame(decoder: usize, network_stream: usize) { stringify!(if); }",
        ),
    ],
)
def test_keyword_in_a_name_cannot_activate_the_window(ext: str, body: str) -> None:
    files = dict(_TEXT)
    del files[_OWNER]
    files["src/pipeline." + ext] = body + "\n"
    eager = _catalog(files).with_sources(files, expected_commit=_COMMIT)
    assert eager and not eager.shortlist(_OBS + " " + _ASK, expected_commit=_COMMIT)


def test_a_java_condition_can_supply_control_but_a_parameter_cannot() -> None:
    owner = "src/Pipeline.java"
    files = {p: v for p, v in _TEXT.items() if p != _OWNER}
    body = "class Pipeline { void recoverNextCompleteFrame(int decoder, int networkStream, int $return) { %s } }\n"
    assert not _path({**files, owner: body % ""}, ask=_ASK)
    assert (
        _path(
            {**files, owner: body % "if (networkStream > 0) recover(decoder, networkStream);"},
            ask=_ASK,
        )
        == owner
    )


@pytest.mark.parametrize(
    "prefix",
    [
        "Keep the search within transport.",
        "Keep all searches within transport.",
        "Keep your searches under transport.",
        "Keep this to transport.",
        "Keep all work in transport.",
        "Confine it to transport.",
        "Limit this to transport.",
        "Keep your search to transport.",
        "Within transport and nowhere else.",
        "Please consider only transport.",
        "We want to stay within the transport layer.",
    ],
)
@pytest.mark.parametrize("ask", [_ASK, _STEP])
def test_a_search_limit_precedes_all_report_rankers(prefix: str, ask: str) -> None:
    q = " ".join((prefix, _OBS, ask))
    catalog = _catalog(_TEXT)
    read = Mock(return_value=_TEXT)
    deferred = catalog.defer_sources(read, expected_commit=_COMMIT)
    eager = catalog.with_sources(_TEXT, expected_commit=_COMMIT)
    assert deferred and not deferred.shortlist(q, expected_commit=_COMMIT)
    read.assert_not_called()
    assert eager and not eager.shortlist(q, expected_commit=_COMMIT)


def test_executable_action_can_repeat_the_observation() -> None:
    query = "After a network interruption, the decoder tries to recover the next complete frame. Where does it recover the next complete frame?"
    catalog = _catalog(_TEXT)
    eager = catalog.with_sources(_TEXT, expected_commit=_COMMIT)
    deferred = catalog.defer_sources(lambda *_: _TEXT, expected_commit=_COMMIT)
    assert eager and eager.shortlist(query, expected_commit=_COMMIT) == (_OWNER,)
    assert deferred and deferred.shortlist(query, expected_commit=_COMMIT) == (_OWNER,)


@pytest.mark.parametrize(("field", "expected"), [("next_complete", (_OWNER,)), ("broken", ())])
def test_a_repeated_return_needs_evidence_beyond_the_subject_and_object(
    field: str, expected: tuple[str, ...]
) -> None:
    query = (
        "After a network interruption the decoder returns the next complete frame. "
        "Where does the decoder return the next complete frame?"
    )
    body = (
        "def decoder(network_stream):\n"
        "    for frame in network_stream.resume_after_interruption():\n"
        f"        if frame.{field}:\n"
        "            return frame\n"
    )
    files = {**_TEXT, _OWNER: body}
    catalog = _catalog(files)
    eager = catalog.with_sources(files, expected_commit=_COMMIT)
    deferred = catalog.defer_sources(lambda *_: files, expected_commit=_COMMIT)
    assert eager and eager.shortlist(query, expected_commit=_COMMIT) == expected
    assert deferred and deferred.shortlist(query, expected_commit=_COMMIT) == expected


@pytest.mark.parametrize(
    "observation",
    [
        'After a network interruption a broken frame on the stream prints "Please retry".',
        "A network stream resumes strictly after a broken frame.",
        "Within seconds of a network interruption the stream resumes with a broken frame.",
        "The stream used to work under load before the network interruption broke a frame.",
    ],
)
@pytest.mark.parametrize("ask", [_STEP, _ASK])
def test_modifiers_in_an_observation_do_not_limit_the_search(observation: str, ask: str) -> None:
    files = {
        **_TEXT,
        _OWNER: _IMPL.replace("continue", 'print("Please retry")\n            continue'),
    }
    query = observation + " " + ask
    catalog = _catalog(files)
    eager = catalog.with_sources(files, expected_commit=_COMMIT)
    deferred = catalog.defer_sources(lambda *_: files, expected_commit=_COMMIT)
    assert catalog.source_paths_for(query, expected_commit=_COMMIT) == tuple(files)
    assert eager and eager.shortlist(query, expected_commit=_COMMIT) == (_OWNER,)
    assert deferred and deferred.shortlist(query, expected_commit=_COMMIT) == (_OWNER,)


def test_location_of_a_symptom_is_not_a_search_directive() -> None:
    from loom import file_passages

    query = "Inside Row.parse the decoder drops a frame. What check fails, and when is the frame marked?"
    assert not file_passages.restricted_report(query)
    report = _OBS + " After the connection recovers, " + _ASK.lower()
    assert file_passages.aligned_report(report, _ASK.lower()[:-1])


def test_contrasting_counts_does_not_restrict_the_catalog() -> None:
    from loom import file_passages

    counts = "The table has four rows but only two headings. What does Grid use for the last row?"
    assert not file_passages.restricted_report(counts)
    limit = "The table is failing, but only within the export module. Where is it created?"
    assert file_passages.restricted_report(limit)


@pytest.mark.parametrize("suffix", ["to resolve the issue", "to match the new format"])
def test_a_purpose_clause_cannot_replace_the_primary_action(suffix: str) -> None:
    query = f"{_OBS} Where does the decoder recover the next complete frame {suffix}?"
    catalog = _catalog(_TEXT)
    eager = catalog.with_sources(_TEXT, expected_commit=_COMMIT)
    deferred = catalog.defer_sources(lambda *_: _TEXT, expected_commit=_COMMIT)
    assert eager and eager.shortlist(query, expected_commit=_COMMIT) == (_OWNER,)
    assert deferred and deferred.shortlist(query, expected_commit=_COMMIT) == (_OWNER,)


@pytest.mark.parametrize(
    "body",
    [
        "if event.broken:\n            decoder.log(event.badge)",
        "if event.broken:\n            decoder.log(event.badge)\n            return",
        "if event.broken:\n            decoder.log(event.badge, event.badge)",
    ],
)
def test_an_attribute_in_a_logger_does_not_establish_the_action(body: str) -> None:
    files = {
        **_TEXT,
        _OWNER: (
            "def audit(network_stream, decoder):\n"
            "    for event in network_stream.resume_after_interruption():\n"
            f"        {body}\n"
        ),
    }
    query = _OBS + " Where does the decoder skip badge processing?"
    eager = _catalog(files).with_sources(files, expected_commit=_COMMIT)
    assert eager and not eager.shortlist(query, expected_commit=_COMMIT)


@pytest.mark.parametrize("transfer", ["yield", "return"])
def test_repeated_operands_are_checked_after_the_first_conditional(transfer: str) -> None:
    body = (
        "def consume(network_stream, decoder):\n"
        "    for frame in network_stream.resume_after_interruption():\n"
        "        if frame.broken:\n"
        "            continue\n"
        "        for segment in frame:\n"
        f"            {transfer} decoder.decode(segment)\n"
    )
    question = "Where does the decoder handle the segments?"
    assert _path({**_TEXT, _OWNER: body}, question, _OBS) == _OWNER


@pytest.mark.parametrize("end", ["return", "return None", "return False", "return 0"])
def test_a_noop_return_does_not_confirm_the_processing_step(end: str) -> None:
    files = {
        **_TEXT,
        _OWNER: (
            "def audit(network_stream, decoder):\n"
            "    for event in network_stream.resume_after_interruption():\n"
            "        if event.broken and event.badge:\n"
            "            decoder.log(event.badge)\n"
            f"    {end}\n"
        ),
        "src/process.py": (
            "def route(event, decoder):\n"
            "    if event.broken:\n"
            "        return\n"
            "    decoder.process_badge(event.badge)\n"
        ),
    }
    query = _OBS + " Where does the decoder skip badge processing?"
    catalog = _catalog(files)
    eager = catalog.with_sources(files, expected_commit=_COMMIT)
    deferred = catalog.defer_sources(lambda *_: files, expected_commit=_COMMIT)
    assert eager and not eager.shortlist(query, expected_commit=_COMMIT)
    assert deferred and not deferred.shortlist(query, expected_commit=_COMMIT)
