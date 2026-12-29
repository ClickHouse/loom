"""Check the receiver of each call, the assembled result and the codec's final step."""

from __future__ import annotations

from dataclasses import replace

import pytest

from tests.unit.test_sdk_file_handoffs import _REV, _catalog, _check

_PAIR = ("lib/message.py", "lib/convert.py")
_SOURCE = {
    _PAIR[0]: """\
from .convert import Stream
class Packet:
    @property
    def label(self):
        reader = Stream(encoding=self.encoding or "utf-8")
        return reader.decode(self.data) + reader.flush()
""",
    _PAIR[1]: """\
import codecs
class Stream:
    def __init__(self, encoding):
        self.component = codecs.getincrementaldecoder(encoding)(errors="replace")
    def decode(self, chunk):
        return self.component.decode(chunk)
    def flush(self):
        return self.component.decode(b"", True)
""",
    "lib/more.py": """\
class Other:
    def decode(self, data): return str(data)
    def flush(self): return ""
""",
}
_LINKS = ((0, 1, 1, 0), (0, 1, 1, 2), (0, 1, 1, 3), (0, 1, 2, 1), (0, 1, 2, 2))
_QUERY = (
    "Where is the decoder's final output added to the label, and where is its error policy chosen?"
)
_REPORT = "A buffered packet ends halfway through a UTF-8 character and the label ends with a replacement character. "
_CACHE = """\
        if not hasattr(self, "_saved"):
            data = self.data
            if not data:
                self._saved = ""
            else:
                reader = Stream("utf-8")
                self._saved = "".join([reader.decode(self.data), reader.flush()])
        return self._saved
"""


def _cached() -> dict[str, str]:
    prefix = _SOURCE[_PAIR[0]].partition("        reader =")[0]
    return {**_SOURCE, _PAIR[0]: prefix + _CACHE}


@pytest.mark.parametrize(
    "query",
    [
        _QUERY,
        _REPORT + _QUERY,
        "An incomplete UTF8 character produces a replacement character in the label. " + _QUERY,
        "Where is the decoder’s remaining output appended to the label and where is the decoder's error handling configured?",
    ],
)
def test_the_imported_type_resolves_identical_method_names(query: str) -> None:
    for sources in (_SOURCE, _cached()):
        _check(sources, query, _PAIR, links=_LINKS)


def test_reported_outcome_depends_on_the_policy() -> None:
    for policy in ("ignore", "strict"):
        sources = {path: text.replace('"replace"', f'"{policy}"') for path, text in _SOURCE.items()}
        _check(sources, _QUERY, _PAIR, links=_LINKS)
        _check(sources, _REPORT + _QUERY, (), links=_LINKS)


@pytest.mark.parametrize(
    "old,new",
    [
        ("packet", "envelope"),
        ("UTF-8", "UTF-16"),
        ("policy", "format"),
        ("label ends", "header ends"),
        ("to the label", "to the body"),
        ("replacement character", "question mark"),
        ("added", "discarded"),
        ("decoder's", "encoder's"),
        ("chosen?", "chosen and where is that tested?"),
    ],
)
def test_a_conflicting_example_cannot_select_the_decoder(old: str, new: str) -> None:
    query = (_REPORT + _QUERY).replace(old, new)
    assert query != _REPORT + _QUERY
    _check(_SOURCE, query, (), links=_LINKS)


@pytest.mark.parametrize(
    "old,new",
    [
        ("reader.flush()", "second.flush()"),
        ("reader.decode(self.data) + reader.flush()", "reader.flush() + reader.decode(self.data)"),
        ("reader.flush()", '""'),
        ("reader.decode(self.data)", "reader.decode(b'')"),
        ("self.encoding or", "self.default or"),
        ("reader = Stream", "reader = Other"),
        ("from .convert", "from .more"),
        ("@property", "@other"),
        ("return reader", "reader = Other()\n        return reader"),
        ("import codecs", "import custom as codecs"),
        ("import codecs", "import codecs\ncodecs = alternate"),
        ("getincrementaldecoder(encoding)", 'getincrementaldecoder("ascii")'),
        ("component.decode(chunk)", "component.decode(data)"),
        ("component.decode(b", "other.decode(b"),
        ('b"", True', 'b"", False'),
        ('b"", True', 'b"x", True'),
        ('"replace"', "errors"),
        ("class Stream:", "class Stream(Base):"),
        (
            "    def decode(self, chunk):",
            "    component = property(hook)\n    def decode(self, chunk):",
        ),
    ],
)
def test_sources_must_connect_the_same_decoder_to_the_returned_value(old: str, new: str) -> None:
    sources = {path: text.replace(old, new) for path, text in _SOURCE.items()}
    assert sources != _SOURCE
    _check(sources, _REPORT + _QUERY, (), links=_LINKS)


@pytest.mark.parametrize(
    "old,new",
    [
        ('"_saved"', '"_other"'),
        ("if not data", "if data"),
        ("if not hasattr", "if hasattr"),
        ('self._saved = "".join', 'self.other = "".join'),
        ("return self._saved", "return self.data"),
        ("decode(self.data)", "decode(self.metadata)"),
        ("reader.flush()", "reader.close()"),
    ],
)
def test_the_cache_must_return_the_complete_selected_output(old: str, new: str) -> None:
    sources = {path: text.replace(old, new) for path, text in _cached().items()}
    assert sources != _cached()
    _check(sources, _REPORT + _QUERY, (), links=_LINKS)


@pytest.mark.parametrize("i", [0, 1, 2])
def test_the_receiver_requires_all_three_directed_calls(i: int) -> None:
    _check(_SOURCE, _QUERY, (), links=_LINKS[:i] + _LINKS[i + 1 :])


@pytest.mark.parametrize(
    "write",
    [
        "Stream.flush = other",
        "setattr(Stream,'decode',trap)",
        "Stream.component = property(getter)",
        "codecs.getincrementaldecoder = test",
    ],
)
def test_replacing_a_method_or_field_invalidates_the_proof(write: str) -> None:
    for path in _PAIR:
        _check({**_SOURCE, path: _SOURCE[path] + write + "\n"}, _QUERY, (), links=_LINKS)


def test_an_unqualified_property_needs_a_unique_match() -> None:
    sources = {**_SOURCE, "lib/mail.py": _SOURCE[_PAIR[0]].replace("Packet", "Parcel")}
    links = (*_LINKS, (3, 1, 1, 0), (3, 1, 1, 2), (3, 1, 1, 3))
    _check(sources, _QUERY, (), links=links)
    _check(sources, _REPORT + _QUERY, _PAIR, links=links)


def test_restoring_a_packet_does_not_override_the_decoder() -> None:
    extra = "    def restore(self, key, value): setattr(self, key, value)\n"
    _check({**_SOURCE, _PAIR[0]: _SOURCE[_PAIR[0]] + extra}, _REPORT + _QUERY, _PAIR, links=_LINKS)
    _check({**_SOURCE, _PAIR[1]: _SOURCE[_PAIR[1]] + extra}, _REPORT + _QUERY, (), links=_LINKS)


def test_attribute_hooks_cannot_replace_the_property_result() -> None:
    extra = "    def __getattribute__(self, key): return other\n"
    _check({**_SOURCE, _PAIR[0]: _SOURCE[_PAIR[0]] + extra}, _QUERY, (), links=_LINKS)


@pytest.mark.parametrize(
    "replacement",
    [
        "    encoding = 'latin-1'\n",
        "    @property\n    def encoding(self): return 'latin-1' if self.flag else 'ascii'\n",
        "    @property\n    def encoding(self): return 'latin-1'\n",
        "    def __init__(self): self.encoding = 'latin-1'\n",
    ],
)
def test_an_unreachable_fallback_cannot_explain_the_report(replacement: str) -> None:
    sources = {**_SOURCE, _PAIR[0]: _SOURCE[_PAIR[0]] + replacement}
    _check(sources, _REPORT + _QUERY, (), links=_LINKS)
    _check(sources, _QUERY, _PAIR, links=_LINKS)


def test_the_empty_cache_cannot_be_the_input_or_already_initialized() -> None:
    sources = _cached()
    text = sources[_PAIR[0]]
    for altered in (
        text.replace("self.data", "self._saved"),
        text + "    def __init__(self): self._saved='ready'\n",
    ):
        _check({**sources, _PAIR[0]: altered}, _QUERY, (), links=_LINKS)


def test_invalid_codec_literal_does_not_prevent_other_catalog_reads() -> None:
    text = _SOURCE[_PAIR[0]].replace("utf-8", r"\udcff")
    _check({**_SOURCE, _PAIR[0]: text}, _QUERY, (), links=_LINKS)


@pytest.mark.parametrize("role", ["caller", "target"])
def test_an_extra_span_cannot_supply_an_unlinked_method(role: str) -> None:
    catalog = _catalog(_SOURCE, links=_LINKS)
    links = list(catalog._links)
    row = links[2].caller if role == "caller" else links[2].target
    changed = replace(row, start=row.start + 1)
    links[2] = (
        replace(links[2], caller=changed) if role == "caller" else replace(links[2], target=changed)
    )
    table = dict(catalog._owners)
    table[row.name] = (*table[row.name], changed)
    altered = replace(catalog, _owners=table, _links=tuple(links))
    eager = altered.with_sources(_SOURCE, expected_commit=_REV)
    lazy = altered.defer_sources(lambda rev, paths: _SOURCE, expected_commit=_REV)
    assert eager and lazy
    for target in (eager, lazy):
        assert not target.shortlist(_QUERY, expected_commit=_REV)


@pytest.mark.parametrize(
    "assignment",
    [
        "    encoding = None\n",
        "    def __init__(self, encoding=None): self.encoding = encoding\n",
        "    encoding = 'ascii'\n",
    ],
)
def test_ambiguous_results_cannot_be_resolved_by_an_unreported_codec(assignment: str) -> None:
    sources = {**_SOURCE, "lib/mail.py": _SOURCE[_PAIR[0]].replace("Packet", "Parcel") + assignment}
    links = (*_LINKS, (3, 1, 1, 0), (3, 1, 1, 2), (3, 1, 1, 3))
    _check(sources, _QUERY, (), links=links)
    _check(sources, _REPORT + _QUERY, _PAIR, links=links)


@pytest.mark.parametrize("assignment", ["    encoding = None\n", "    encoding: str | None = ''\n"])
def test_an_empty_declared_encoding_uses_the_fallback(assignment: str) -> None:
    sources = {**_SOURCE, _PAIR[0]: _SOURCE[_PAIR[0]] + assignment}
    _check(sources, _REPORT + _QUERY, _PAIR, links=_LINKS)


def test_a_runtime_codec_remains_a_competing_source() -> None:
    other = _SOURCE[_PAIR[0]].replace("Packet", "Parcel").replace(' or "utf-8"', "")
    extra = "    def __init__(self, encoding): self.encoding = encoding\n"
    sources = {**_SOURCE, "lib/mail.py": other + extra}
    links = (*_LINKS, (3, 1, 1, 0), (3, 1, 1, 2), (3, 1, 1, 3))
    _check(sources, _QUERY, (), links=links)
    _check(
        sources,
        "A truncated UTF-8 character leaves a replacement character in the label. " + _QUERY,
        (),
        links=links,
    )
    _check(sources, _REPORT + _QUERY, _PAIR, links=links)
    _check({**_SOURCE, _PAIR[0]: other + extra}, _QUERY, _PAIR, links=_LINKS)


def test_a_preloaded_codec_can_skip_the_fallback_in_a_getter() -> None:
    extra = """
    def __init__(self):
        self._encoding = 'latin-1'
    @property
    def encoding(self):
        if self._encoding is None:
            self._encoding = 'utf-8'
        return self._encoding
"""
    sources = {**_SOURCE, _PAIR[0]: _SOURCE[_PAIR[0]] + extra}
    _check(sources, _REPORT + _QUERY, (), links=_LINKS)
    _check(sources, _QUERY, _PAIR, links=_LINKS)
