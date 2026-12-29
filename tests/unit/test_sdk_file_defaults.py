"""A generic default connects two declarations only through a checked import."""

from typing import Any

import pytest
from loom.file_catalog import FileCatalog, from_files

_SHA = "a" * 40
_FIRST, _SECOND = "lib/process.ts", "lib/events.ts"
_GATE = """import type { Event, Packet } from './events'

export interface Relay<E extends Event = Packet> {
  <R extends E>(message: R): R
}
"""
_PACKET = """export type Event = { code: number }

export interface Packet extends Event {
  [key: string]: number
}
"""
_QUERY = (
    "How does the Relay signature keep the exact message type? "
    "Trace its default type argument to the declaration that allows extra fields of type number."
)
_INTRO = (
    "Walk me through the generic call signature of Relay with its defaults. "
    "How does it retain the exact message type? "
    "Follow the default type argument to the declaration permitting additional properties of type number."
)
_PRECISE = (
    "Why does the generic call signature for Relay preserve the precise type of the message "
    "I provide? Follow its default type argument to the definition which permits additional "
    "keys whose values have type number."
)


def _file(path: str, text: str, *rows: tuple[str, str, int, int]) -> dict[str, Any]:
    return {
        "path": path,
        "loc": text.count("\n") + 1,
        "indexed_commit": _SHA,
        "size_bytes": len(text.encode()),
        "declarations": [
            {
                "name": name,
                "qualified_name": path[:-3].replace("/", ".") + "::" + name,
                "kind": kind,
                "tier": "treesitter",
                "start_line": start,
                "end_line": end,
            }
            for name, kind, start, end in rows
        ],
    }


def _listing(files: list[dict[str, Any]]) -> FileCatalog:
    catalog = from_files(
        "org",
        "code-demo",
        {
            "files": files,
            "total": len(files),
            "truncated": False,
            "as_of": {"status": "fresh", "commit": _SHA},
        },
        extension=".ts",
    )
    assert catalog is not None
    return catalog


def _rows(first: str = _GATE, second: str = _PACKET) -> list[dict[str, Any]]:
    return [
        _file(_FIRST, first, ("Relay", "interface", 3, 5)),
        _file(_SECOND, second, ("Event", "type", 1, 1), ("Packet", "interface", 3, 5)),
    ]


@pytest.mark.parametrize(
    "query",
    [
        _QUERY,
        _PRECISE,
        _PRECISE.replace("whose values have type number", "with number values"),
        _PRECISE.replace("whose values have type number", "with values of type number"),
        "How does the default TypeScript signature of Relay retain the message type? "
        "Trace its default generic type argument to the declaration.",
        "How does Relay's call signature keep the type of the message I pass in? "
        "Trace its default type argument to the declaration that supports extra properties "
        "with values of type number.",
        "How does the Relay signature return the precise type of the argument? "
        "Follow its default type argument to its definition.",
        "Trace Relay's default type argument to the declaration that accepts other fields "
        "whose values are of type number.",
        "In TypeScript, why does the Relay signature return the same input type? "
        "Follow its default type argument to the definition.",
        "Trace Relay's default type argument to its declaration.",
        "Where are the Relay interface and its default type argument declared?",
    ],
)
def test_follow_the_default_from_the_call_signature_to_its_export(query: str) -> None:
    texts = {_FIRST: _GATE, _SECOND: _PACKET}
    catalog = _listing(_rows())
    assert not catalog.shortlist(query, expected_commit=_SHA)
    assert catalog.source_paths_for(query, expected_commit=_SHA) == tuple(texts)
    calls = []

    def read(commit: str, paths: tuple[str, ...]) -> dict[str, str]:
        calls.append((commit, paths))
        return texts

    local = catalog.defer_sources(read, expected_commit=_SHA)
    assert local is not None
    assert not local.shortlist(query, expected_commit="b" * 40)
    assert not calls
    for _ in range(2):
        assert local.shortlist(query, expected_commit=_SHA) == (_FIRST, _SECOND)
    assert calls == [(_SHA, tuple(texts))]


@pytest.mark.parametrize(
    "query",
    [
        _QUERY.replace("message", "response"),
        _QUERY.replace("number", "unknown"),
        _QUERY.replace("extra fields", "required properties"),
        _QUERY.replace("Relay", "relay"),
        _QUERY.replace("Relay", "Router"),
        _QUERY.replace("Relay", "Relay and Router"),
        _QUERY.replace("type argument", "constraint"),
        _QUERY.replace("type argument", "type parameter"),
        _QUERY.replace("type argument", "return type"),
        _QUERY.replace("its default", "its second default"),
        _QUERY.replace("its default type argument", "its default type argument Packet"),
        _QUERY.replace("its default", "its custom"),
        _QUERY.replace("the declaration", "the test"),
        _QUERY + " Then show the initializer.",
        "Where is the default type argument for Relay declared?",
    ],
)
def test_the_entire_request_must_describe_the_same_pair(query: str) -> None:
    texts = {_FIRST: _GATE, _SECOND: _PACKET}
    source = _listing(_rows()).with_sources(texts, expected_commit=_SHA)
    assert source is not None
    assert not source.shortlist(query, expected_commit=_SHA)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("message", "result"),
        ("message", "message or payload"),
        ("message I provide", "message it produces"),
        ("type of the message", "type of the response to the message"),
        ("preserve", "narrow"),
        ("for Relay", "for Relay and Packet"),
        ("for Relay", "for Packet"),
        ("generic", "generic overloaded"),
        ("its default", "Packet's default"),
        ("its default", "its first default"),
        ("type argument", "type constraint"),
        ("to the definition", "from the definition"),
        ("permits", "forbids"),
        ("additional keys", "required keys"),
        ("values", "keys"),
        ("type number", "type unknown"),
        ("type number", "type number or string"),
        ("type number", "type number and show its users"),
    ],
)
def test_the_roles_and_constraints_must_agree(old: str, new: str) -> None:
    source = _listing(_rows()).with_sources({_FIRST: _GATE, _SECOND: _PACKET}, expected_commit=_SHA)
    assert source is not None
    assert not source.shortlist(_PRECISE.replace(old, new), expected_commit=_SHA)


@pytest.mark.parametrize(
    ("query", "value"),
    [
        (_PRECISE.replace("whose values have type number", "of type boolean"), "boolean"),
        (_PRECISE.replace("whose values have type number", "with number"), "number"),
        (
            "Trace Relay's default type argument to the declaration that permits additional "
            "keys of type number.",
            "number",
        ),
    ],
)
def test_the_index_value_cannot_prove_a_key_type(query: str, value: str) -> None:
    packet = _PACKET.replace("number", value)
    texts = {_FIRST: _GATE, _SECOND: packet}
    catalog = _listing(_rows(_GATE, packet))
    eager = catalog.with_sources(texts, expected_commit=_SHA)
    deferred = catalog.defer_sources(lambda *_: texts, expected_commit=_SHA)
    assert eager and deferred
    assert not eager.shortlist(query, expected_commit=_SHA)
    assert not deferred.shortlist(query, expected_commit=_SHA)
    assert not catalog.source_paths_for(query, expected_commit=_SHA)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("./events", "./backup"),
        ("./events", "./events/index"),
        ("./events", "../events"),
        ("./events", "events"),
        ("./events", "./Events"),
        ("Event, Packet", "Event"),
        ("Event, Packet", "Event, Body as Packet"),
        ("import type", "// import type"),
        ("import type", "/* import type"),
        ("export interface Relay", "interface Relay"),
        ("= Packet", "= Event"),
        ("= Packet", "= Packet | null"),
        ("extends Event =", "extends Other ="),
        ("extends Event =", "extends Packet ="),
        ("E extends", "E, F extends"),
        ("R extends E", "R extends Event"),
        ("message: R", "message: Event"),
        ("): R", "): E"),
        ("export interface Packet", "interface Packet"),
        ("Packet extends Event", "Packet extends Other"),
        ("export type Event", "type Event"),
        ("[key: string]", "[key: number]"),
        ("[key: string]: number", "// [key: string]: number"),
    ],
)
def test_a_constraint_or_text_match_does_not_establish_the_default(old: str, new: str) -> None:
    a, b = _GATE.replace(old, new), _PACKET.replace(old, new)
    assert a != _GATE or b != _PACKET
    catalog = _listing(_rows(a, b))
    source = catalog.with_sources({_FIRST: a, _SECOND: b}, expected_commit=_SHA)
    assert source is not None
    assert not source.shortlist(_QUERY, expected_commit=_SHA)


@pytest.mark.parametrize("name", ["Event", "Packet", "Relay"])
def test_duplicate_declaration_withholds_the_pair(name: str) -> None:
    path = "lib/alternate.ts"
    text = f"export interface {name} {{}}"
    rows = [*_rows(), _file(path, text, (name, "interface", 1, 1))]
    source = _listing(rows).with_sources(
        {_FIRST: _GATE, _SECOND: _PACKET, path: text}, expected_commit=_SHA
    )
    assert source is not None
    assert not source.shortlist(_QUERY, expected_commit=_SHA)


@pytest.mark.parametrize("index", [0, 1])
@pytest.mark.parametrize(
    "mismatch",
    [
        {"start_line": 2},
        {"end_line": 6},
        {"qualified_name": "lib.nested::Relay"},
        {"tier": "scip"},
        {"kind": "type"},
    ],
)
def test_the_parser_must_place_both_exported_interfaces(
    index: int, mismatch: dict[str, Any]
) -> None:
    rows = _rows()
    rows[index]["declarations"][-1].update(mismatch)
    catalog = _listing(rows)
    if not ("start_line" in mismatch or "end_line" in mismatch):
        assert not catalog.source_paths_for(_QUERY, expected_commit=_SHA)
    local = catalog.with_sources({_FIRST: _GATE, _SECOND: _PACKET}, expected_commit=_SHA)
    assert local is not None
    assert not local.shortlist(_QUERY, expected_commit=_SHA)


@pytest.mark.parametrize(
    ("start", "end"),
    [
        ("/*/", "/**/"),
        ("namespace Nested {", "}"),
        ("const text = \x60", "\x60;"),
        ("import type { Packet } from './elsewhere'", ""),
    ],
)
def test_only_a_real_unambiguous_module_import_binds_the_default(start: str, end: str) -> None:
    first = start + "\n" + _GATE.replace("\n\n", f"\n{end}\n")
    rows = _rows(first)
    rows[0]["declarations"][0].update(start_line=4, end_line=6)
    local = _listing(rows).with_sources({_FIRST: first, _SECOND: _PACKET}, expected_commit=_SHA)
    assert local is not None
    assert not local.shortlist(_QUERY, expected_commit=_SHA)


def test_the_default_can_be_a_different_import_than_the_other_properties() -> None:
    origin = """import type { Message } from './events'
import { Receipt } from './audit'
export interface Mailbox<Content = Receipt> {
  input: Message
  output: Content
}
"""
    audit = "lib/audit.ts"
    texts = {
        _FIRST: origin,
        _SECOND: "export interface Message {}",
        audit: "export interface Receipt {}",
    }
    rows = [
        _file(_FIRST, origin, ("Mailbox", "interface", 3, 6)),
        _file(_SECOND, texts[_SECOND], ("Message", "interface", 1, 1)),
        _file(audit, texts[audit], ("Receipt", "interface", 1, 1)),
    ]
    local = _listing(rows).with_sources(texts, expected_commit=_SHA)
    assert local is not None
    assert local.shortlist(
        "Trace Mailbox's default type argument to its definition.", expected_commit=_SHA
    ) == (_FIRST, audit)
    assert not local.shortlist(
        "How does the Mailbox signature preserve the same input type? "
        "Trace its default type argument to the declaration.",
        expected_commit=_SHA,
    )


@pytest.mark.parametrize(
    "path,second",
    [
        (_FIRST, "export interface Relay<E extends Event = Packet> { (message: Packet): string }"),
        (_SECOND, "export interface Packet extends Event { weight: number }"),
    ],
)
def test_numbered_interface_declarations_also_compete_for_the_name(path, second):
    texts = {_FIRST: _GATE, _SECOND: _PACKET}
    texts[path] += second + "\n"
    rows = _rows(texts[_FIRST], texts[_SECOND])
    row = next(item for item in rows if item["path"] == path)
    first = row["declarations"][-1]
    row["declarations"].append(
        dict(
            first,
            name=first["name"] + "#2",
            qualified_name=first["qualified_name"] + "#2",
            start_line=6,
            end_line=6,
        )
    )
    catalog = _listing(rows)
    local = catalog.with_sources(texts, expected_commit=_SHA)
    assert local is not None
    assert not local.shortlist(_QUERY, expected_commit=_SHA)
    assert not catalog.source_paths_for(_QUERY, expected_commit=_SHA)


_IDENTITY_QUESTION = "How does Relay's signature keep the exact type of a message I give it?"
_BINDING = "Can you trace the default type argument back to its definition that permits extra fields of type number?"


def _decision(q: str, ok: bool) -> None:
    src = {_FIRST: _GATE, _SECOND: _PACKET}
    catalog = _listing(_rows())
    local = catalog.with_sources(src, expected_commit=_SHA)
    lazy = catalog.defer_sources(lambda *_: src, expected_commit=_SHA)
    assert local and lazy
    if ok:
        assert catalog.source_paths_for(q, expected_commit=_SHA)
    for pick in (local.shortlist, lazy.shortlist):
        assert not pick(q, expected_commit="f" * 40)
        assert pick(q, expected_commit=_SHA) == ((_FIRST, _SECOND) if ok else ())


@pytest.mark.parametrize(
    "trace",
    [
        _BINDING,
        _BINDING.replace("Can you ", "Could you please "),
        _BINDING.replace("Can you trace the", "Follow its").replace("back to", "to"),
        _BINDING.replace("Can you trace the", "I'd like to follow Relay’s"),
        _BINDING.replace("Can you trace the", "Please trace its").replace(
            "fields of type number", "properties whose values have type number"
        ),
    ],
)
@pytest.mark.parametrize("reversed_order", [True, False])
def test_signature_and_trace_bind_independently_of_presentation(trace, reversed_order):
    parts = (_IDENTITY_QUESTION, trace)
    _decision(" ".join(reversed(parts) if reversed_order else parts), True)


@pytest.mark.parametrize(
    "question",
    [
        "Why does the default signature of Relay preserve the message type I supply?",
        "How does the TypeScript call signature for Relay retain the message's original type?",
        "How does Relay’s signature return the precise type of the message I pass to it?",
        "How does the Relay signature preserve the concrete type of my message?",
        "Why does the Relay signature keep the original message type that I give it?",
    ],
)
def test_preserving_the_argument_binds_to_the_parameter(question):
    _decision(question + " " + _BINDING, True)


@pytest.mark.parametrize(
    "a,b",
    [
        ("give it", "receive"),
        ("give it", "return"),
        ("give it", "give Packet"),
        ("message", "payload"),
        ("signature", "other signature"),
        ("Can you trace", "Can you skip"),
        ("Can you trace", "Can you not trace"),
        ("trace the", "trace Example's"),
        ("the default", "the second default"),
        ("back to", "back from"),
        ("type number", "type string"),
        ("fields of", "keys of"),
        ("extra", "required"),
        ("permits", "rejects"),
        ("keep", "replace"),
        ("definition", "usage"),
        ("Can you", "Can you also compare Output and"),
        ("Relay's", "Packet’s"),
    ],
)
def test_other_requests_cannot_reuse_the_same_signature(a, b):
    pair = _IDENTITY_QUESTION + " " + _BINDING
    assert a in pair
    _decision(pair.replace(a, b), False)


@pytest.mark.parametrize(
    "q",
    [
        _IDENTITY_QUESTION,
        _BINDING,
        _IDENTITY_QUESTION + " " + _BINDING + " Which tests verify this?",
        _IDENTITY_QUESTION + " " + _BINDING + " I need the initializer too.",
        _IDENTITY_QUESTION + " " + _IDENTITY_QUESTION,
        _BINDING + " " + _BINDING,
        _BINDING.replace("the default", "my default"),
    ],
)
def test_every_request_must_be_bound_to_the_same_interface(q):
    _decision(q, False)


@pytest.mark.parametrize("name", ["a", "an", "the", "my", "exact", "same"])
@pytest.mark.parametrize("role", ["the type of {}", "{}"])
def test_single_parameter_names_survive_article_and_identity_parsing(name: str, role: str) -> None:
    gate = _GATE.replace("message", name)
    catalog = _listing(_rows(gate))
    local = catalog.with_sources({_FIRST: gate, _SECOND: _PACKET}, expected_commit=_SHA)
    assert local
    query = _QUERY.replace("the exact message type", role.format(name))
    assert local.shortlist(query, expected_commit=_SHA) == (_FIRST, _SECOND)


_INFER = (
    "How does TypeScript know the exact message type I get back from Relay "
    "when I use its default signature?"
)
_DEFAULT_ROUTE = (
    "Show how the default type argument leads to the declaration allowing additional "
    "properties of type number."
)


@pytest.mark.parametrize(
    "question",
    [
        _INFER,
        _INFER.replace("know", "infer").replace("message type", "type of the message"),
        _INFER.replace("exact", "specific").replace("default signature", "default call signature"),
        _IDENTITY_QUESTION,
    ],
)
@pytest.mark.parametrize(
    "request_text",
    [
        _DEFAULT_ROUTE,
        _DEFAULT_ROUTE.replace("the default", "Relay’s default").replace(
            "allowing", "that permits"
        ),
        _BINDING,
    ],
)
def test_bind_the_returned_argument_and_default_declaration(question, request_text):
    _decision(question + " " + request_text, True)
    _decision(request_text + " " + question, True)


@pytest.mark.parametrize(
    "part,replacement",
    [
        ("message type", "payload type"),
        ("message type", "message"),
        ("message type", "message type you supply"),
        ("the exact message type", "the message implementation"),
        ("leads to", "to"),
        ("Show how", "Trace"),
        ("get back", "send"),
        ("get back", "do not get back"),
        ("TypeScript", "Relay"),
        ("Relay", "Relay and Box"),
        ("Relay", "Queue"),
        ("default signature", "other signature"),
        ("default signature", "default implementation"),
        ("the default type", "Queue's default type"),
        ("leads to", "is different from"),
        ("leads to", "does not lead to"),
        ("declaration", "caller"),
        ("additional properties", "additional keys"),
        ("additional", "required"),
        ("number", "unknown"),
        ("allowing", "rejecting"),
        ("Show how", "Do not show how"),
    ],
)
def test_the_returned_argument_cannot_change_its_owner_or_direction(part, replacement):
    request = _INFER + " " + _DEFAULT_ROUTE
    assert part in request
    _decision(request.replace(part, replacement), False)


@pytest.mark.parametrize("params", ["this: R", "this: R, ...input: unknown[]"])
@pytest.mark.parametrize("description", ["argument", "input", "parameter", "value"])
def test_an_explicit_receiver_is_not_a_returned_argument(params, description):
    body = _GATE.replace("message: R", params)
    assert body != _GATE
    catalog = _listing(_rows(body))
    data = {_FIRST: body, _SECOND: _PACKET}
    q = _INFER.replace("message", description) + " " + _DEFAULT_ROUTE
    for view in (
        catalog.with_sources(data, expected_commit=_SHA),
        catalog.defer_sources(lambda *_: data, expected_commit=_SHA),
    ):
        assert view
        assert not view.shortlist(q, expected_commit=_SHA)
        assert not view.shortlist(_QUERY.replace("message", description), expected_commit=_SHA)
        assert view.shortlist(
            "Trace Relay's default type argument to its definition.", expected_commit=_SHA
        ) == (_FIRST, _SECOND)


def _intro(query: str, expected: tuple[str, ...] = ()) -> None:
    texts = {_FIRST: _GATE, _SECOND: _PACKET}
    catalog = _listing(_rows())
    for view in (
        catalog.with_sources(texts, expected_commit=_SHA),
        catalog.defer_sources(lambda *_: texts, expected_commit=_SHA),
    ):
        assert view
        assert not view.shortlist(query, expected_commit="b" * 40)
        assert view.shortlist(query, expected_commit=_SHA) == expected


def test_a_signature_can_supply_the_owner_of_the_next_two_requests():
    _intro(_INTRO, (_FIRST, _SECOND))
    _intro(
        _INTRO.replace("Walk me through", "Explain").replace("it retain", "Relay preserve"),
        (_FIRST, _SECOND),
    )


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("of Relay", "of Packet"),
        ("of Relay", "of Relay and Packet"),
        ("it retain", "Packet retain"),
        ("exact message", "exact reply"),
        ("retain", "replace"),
        ("with its defaults", "without defaults"),
        ("the default type argument", "Packet's default type argument"),
        ("properties", "keys"),
        ("permitting", "excluding"),
        ("type number", "type unknown"),
        ("type number.", "type number. Show me the runtime too."),
    ],
)
def test_a_parameter_and_the_following_trace_have_the_same_subject(before, after):
    _intro(_INTRO.replace(before, after))
