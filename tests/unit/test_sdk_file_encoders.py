"""An encoder must test the reported inputs in an order that explains the result."""

from __future__ import annotations

import sys
from unittest.mock import Mock

import pytest

from tests.unit.test_sdk_file_handoffs import _REV, _catalog, _check

_SOURCE = """def encode_xml(xml):
    return xml

def encode_json(json):
    return json

def encode_text(text):
    return text

def encode_message(text=None, json=None, xml=None):
    if text is not None:
        return encode_text(text)
    elif xml is not None:
        return encode_xml(xml)
    elif json is not None:
        return encode_json(json)
    return None
"""
_PATH = "lib/writer.py"
_FILES = {_PATH: _SOURCE, "lib/other.py": "def display_message(): pass\n"}
_REPORT = "Our message arrived as XML even though we supplied both JSON and XML. "
_ACTION = "Which branch chooses the body to encode?"
_ASK = _REPORT + _ACTION


@pytest.mark.parametrize(
    "query",
    [
        _ASK,
        _ASK.replace("JSON and XML", "XML and JSON"),
        _ASK.replace(
            "branch chooses the body to encode", "function selects the input that gets encoded"
        ),
        "My sample message came back as plain text although I provided both XML and plain text. "
        + _ACTION,
        "I passed JSON and XML for a message but only got the XML back. Which branch decides which value to encode?",
        "We set both plain text and XML for a mock message and received plain text. " + _ACTION,
    ],
)
def test_precedence_comes_from_the_branches_not_the_parameter_order(query: str) -> None:
    _check(_FILES, query, (_PATH,), links=())


@pytest.mark.parametrize(
    "old,new",
    [
        ("xml is not None", "xml"),
        ("return None", "encode_xml: object"),
        ("return None", "yield None"),
        ("return None", "return (encode_xml := None)"),
        ("return None", "encode_xml = encode_text\n    return None"),
        ("return None", "from .other import encode_xml\n    return None"),
        ("xml is not None", "xml is None"),
        ("encode_xml(xml)\n    elif", "encode_xml(json)\n    elif"),
        ("encode_json(json)\n    return None", "encode_text(json)\n    return None"),
        ("if text is not None:", "if json is not None:"),
        ("elif xml", "elif text"),
        ("json=None", "json=False"),
        ("if text", "xml = None\n    if text"),
        ("return encode_xml(xml)", "encode_xml(xml)"),
        ("return encode_text(text)", "return encode_text(text, strict=True)"),
        ("def encode_message", "@wrap\ndef encode_message"),
        ("def encode_json", "@wrap\ndef encode_json"),
        ("def encode_message", "encode_xml=encode_json\ndef encode_message"),
        ("def encode_message", "def encode_message(xml): pass\ndef encode_message"),
    ],
)
def test_check_argument_and_call_must_agree(old: str, new: str) -> None:
    assert old in _SOURCE
    _check({**_FILES, _PATH: _SOURCE.replace(old, new)}, _ASK, (), links=())


@pytest.mark.parametrize(
    "query",
    [
        _ASK.replace("arrived as XML", "arrived as JSON"),
        _ASK.replace("arrived as XML", "arrived as text"),
        _ASK.replace("JSON and XML", "XML and XML"),
        _ASK.replace("message", "envelope"),
        _ASK.replace("JSON and", "HTML and"),
        _ASK.replace("encode?", "encode in the sample module?"),
        _ASK.replace("to encode", "to log"),
        _ASK + " Where is the caller?",
    ],
)
def test_other_subjects_results_and_extra_questions_do_not_qualify(query: str) -> None:
    _check(_FILES, query, (), links=())


def test_ineligible_encoder_groups_do_not_require_a_checkout() -> None:
    extra = "".join(f"def encode_extra{i}(value): return value\n" for i in range(61))
    for sources in (
        {**_FILES, _PATH: _SOURCE + extra},
        {**_FILES, _PATH: _SOURCE.replace("def encode_json", "def pack_json")},
        {**_FILES, "lib/duplicate.py": _SOURCE},
        {
            **_FILES,
            _PATH: _SOURCE.replace(
                "def encode_xml(xml):\n    return xml",
                "class Wrapper:\n    def encode_xml(self,xml): return xml",
            ),
        },
        {**_FILES, "lib/duplicate.py": "def encode_xml(xml): return xml\n"},
    ):
        catalog = _catalog(sources, ())
        reader = Mock(side_effect=AssertionError)
        lazy = catalog.defer_sources(reader, expected_commit=_REV)
        assert lazy and not lazy.shortlist(_ASK, expected_commit=_REV)
        reader.assert_not_called()


def test_stale_helper_bounds_do_not_confirm_precedence() -> None:
    catalog = _catalog(_FILES, ())
    # Move the helper alone. The dispatch function must still match the index.
    shifted = "\n" + _SOURCE.replace("return xml\n\n", "return xml\n", 1)
    local = catalog.with_sources({**_FILES, _PATH: shifted}, expected_commit=_REV)
    assert local
    assert not local.shortlist(_ASK, expected_commit=_REV)


def test_a_matching_function_name_cannot_verify_the_first_input() -> None:
    query = "We set both plain text and XML for a mock message and received plain text. " + _ACTION
    files = {**_FILES, _PATH: _SOURCE.replace("if text is not None:", "if text is None:")}
    assert _catalog(files, ()).shortlist(query, expected_commit=_REV) == (_PATH,)
    _check(files, query, (), links=())


@pytest.mark.skipif(sys.version_info < (3, 12), reason="type parameter syntax")
def test_a_type_parameter_can_hide_an_encoder() -> None:
    source = _SOURCE.replace("def encode_message(", "def encode_message[encode_xml](")
    _check({**_FILES, _PATH: source}, _ASK, (), links=())


def test_a_class_body_can_redirect_a_module_encoder() -> None:
    source = _SOURCE + "\nclass Options:\n    global encode_xml\n    encode_xml = encode_json\n"
    _check({**_FILES, _PATH: source}, _ASK, (), links=())


@pytest.mark.parametrize("signature", ["*, xml", "xml, another", "xml, *, other", ""])
def test_the_encoder_call_must_fit_the_helper_signature(signature: str) -> None:
    source = _SOURCE.replace("def encode_xml(xml):", f"def encode_xml({signature}):")
    _check({**_FILES, _PATH: source}, _ASK, (), links=())


def test_an_optional_encoder_setting_is_not_a_missing_argument() -> None:
    source = _SOURCE.replace("def encode_xml(xml):", "def encode_xml(xml, /, *, pretty=False):")
    _check({**_FILES, _PATH: source}, _ASK, (_PATH,), links=())


def test_annotation_receivers_can_rebind_a_helper() -> None:
    source = _SOURCE + "\n(encode_xml := encode_json).field: int\n"
    _check({**_FILES, _PATH: source}, _ASK, (), links=())


def test_an_unused_global_does_not_redirect_the_requested_helpers() -> None:
    source = (
        _SOURCE
        + "\ndef encode_csv(v): return v\ndef configure():\n    global encode_csv\n    encode_csv = encode_json\n"
    )
    _check({**_FILES, _PATH: source}, _ASK, (_PATH,), links=())
