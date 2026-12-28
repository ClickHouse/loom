"""The receiver and argument of a second call can confirm a cross-file result."""

from __future__ import annotations

import sys
from unittest.mock import Mock

import pytest

from tests.unit.test_sdk_file_handoffs import _REV, _catalog, _check

_RENDER = "lib/render.py"
_SCALE = "lib/scale.py"
_LINK = ((0, 1, 1, 0),)
_PAIR = (_SCALE, _RENDER)
_FILES = {
    _RENDER: """\
from .scale import calculate_scale

class Thumbnail:
    def show(self, image):
        scale = calculate_scale(image)
        return image.resize(scale)
""",
    _SCALE: """\
def calculate_scale(image):
    return image.width / image.height
""",
    "lib/export.py": "def export_thumbnail(image): return image.copy()\n",
}
_QUERY = (
    "The thumbnail image looks small. Where does the thumbnail calculate the scale, "
    "and where does it use that scale to resize the image?"
)


def test_the_result_is_an_argument_on_the_original_input() -> None:
    _check(_FILES, _QUERY, _PAIR, links=_LINK)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("calculate_scale(image)", "calculate_scale(other)"),
        ("resize(scale)", "resize(fallback)"),
        ("resize(scale)", "convert(scale)"),
        ("image.resize", "another.resize"),
        ("return image.resize", "scale = 1\n        return image.resize"),
        ("return image.resize", "return image\n        return image.resize"),
        ("scale = calculate", "calculate_scale = other\n        scale = calculate"),
        ("scale = calculate", "def local():\n            scale = calculate"),
        ("from .scale", "from .remote"),
        ("from .scale", "from ..scale"),
        ("class Thumbnail", "from shadow import *\nclass Thumbnail"),
        ("class Thumbnail", "calculate_scale = fake\nclass Thumbnail"),
    ],
)
def test_a_link_and_matching_words_cannot_replace_the_argument(old: str, new: str) -> None:
    assert old in _FILES[_RENDER]
    changed = {**_FILES, _RENDER: _FILES[_RENDER].replace(old, new)}
    _check(changed, _QUERY, (), links=_LINK)


@pytest.mark.parametrize(
    "replacement",
    [
        "return None",
        "return 3",
        "return image",
        "return int(False and image.width)",
        "return int(1 < 0 < image.height)",
        "return other.width / other.height",
        "raise NotImplementedError",
        "pass",
        "def inner(): return image.width",
    ],
)
def test_the_helper_needs_a_result_from_the_input(replacement: str) -> None:
    changed = {
        **_FILES,
        _SCALE: _FILES[_SCALE].replace("return image.width / image.height", replacement),
    }
    _check(changed, _QUERY, (), links=_LINK)


@pytest.mark.parametrize("links", [(), ((1, 0, 0, 1),), ((0, 1, 2, 0),)])
def test_the_index_has_to_confirm_the_call(links: tuple[tuple[int, int, int, int], ...]) -> None:
    _check(_FILES, _QUERY, (), links=links)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("calculate", "delete"),
        ("scale,", "angle,"),
        ("that scale", "that offset"),
        ("resize", "rotate"),
        ("the image?", "the widget?"),
        ("The thumbnail image looks small.", "Find the thumbnail image."),
        ("The thumbnail image looks small.", "The video playback is slow."),
        ("The thumbnail image looks small.", "The thumbnail image on another branch looks small."),
        ("resize the image?", "resize the image and rotate the canvas?"),
        ("the image?", "the image without changing the width?"),
        ("calculate the scale", "never calculate the scale"),
        ("calculate the scale", "calculate the scale in tests"),
    ],
)
def test_a_conflicting_action_or_operand_prevents_a_match(old: str, new: str) -> None:
    assert old in _QUERY
    _check(_FILES, _QUERY.replace(old, new), (), links=_LINK)


def test_an_unrelated_pair_does_not_read_the_checkout() -> None:
    read = Mock(return_value=_FILES)
    catalog = _catalog(_FILES, links=_LINK)
    lazy = catalog.defer_sources(read, expected_commit=_REV)
    assert lazy
    query = "The invoice is too small. Where does the service compute the fee, and where does it use that fee to update the bill?"
    assert not lazy.shortlist(query, expected_commit=_REV)
    read.assert_not_called()


_BLOB = {
    "lib/read.py": """\
from .detect import detect_text_encoding

class TextRecord:
    def read(self):
        if not self.encoding and self.content:
            enc = detect_text_encoding(self.content)
            if enc is not None:
                return self.content.decode(enc)
        return ""
""",
    "lib/detect.py": """\
import codecs

def detect_text_encoding(raw):
    head = raw[:4]
    if head[:2] in (codecs.BOM_UTF16_BE, codecs.BOM_UTF16_LE):
        return "utf-16"
    if head[::2] == b'\\0\\0':
        return "utf-16-be"
    return None
""",
}
_READ = (
    "A text record uses big-endian UTF-16 with no encoding set and no byte order mark. "
    "Where does the client infer the byte order and where does it use that guess to decode the body?"
)


@pytest.mark.parametrize("width", [16, 32])
def test_an_inferred_codec_can_name_the_origin_of_the_argument(width: int) -> None:
    files = {k: s.replace("16", str(width)) for k, s in _BLOB.items()}
    if width == 32:
        files["lib/detect.py"] = (
            files["lib/detect.py"]
            .replace("head[:2]", "head[:4]")
            .replace("head[::2]", "head[:3]")
            .replace(r"b'\0\0'", r"b'\0\0\0'")
        )
    _check(files, _READ.replace("16", str(width)), tuple(reversed(files)), links=_LINK)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("big-endian", "little-endian"),
        ("16", "32"),
        ("big-endian", "mixed-endian"),
        ("mark", "header"),
        ("no encoding set", "encoding set"),
        ("no byte order mark", "a byte order mark"),
        ("text record", "log entry"),
        ("text record", "JPEG record"),
        ("decode", "encode"),
        ("the body", "the header"),
        ("it use", "it never use"),
        ("to decode", "to discard"),
    ],
)
def test_the_format_and_missing_values_are_constraints(old: str, new: str) -> None:
    assert old in _READ
    _check(_BLOB, _READ.replace(old, new), (), links=_LINK)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("if not self.encoding", "if self.encoding"),
        ("if not self.encoding", "if not self.headers"),
        ("return self.content.decode(enc)", "return self.content.decode('utf-8')"),
        ("return self.content.decode(enc)", "return self.title.decode(enc)"),
        (
            "return self.content.decode(enc)",
            "enc = 'utf-8'\n                return self.content.decode(enc)",
        ),
        ("return self.content.decode(enc)", "return self.content.encode(enc)"),
        ("raw[:4]", "unrelated[:4]"),
        ("if head[::2]", "if data[::2]"),
        ('return "utf-16-be"', "return None  # utf-16-be"),
        ("codecs.BOM_UTF16_BE", "codecs.BOM_UTF32_BE"),
        ("codecs.BOM_UTF16_LE", "head[:2]"),
        ("in (codecs.", "not in (codecs."),
        ("import codecs", "import fake as codecs"),
    ],
)
def test_the_caller_and_detector_must_both_supply_evidence(old: str, new: str) -> None:
    assert any(old in s for s in _BLOB.values())
    files = {k: s.replace(old, new) for k, s in _BLOB.items()}
    _check(files, _READ, (), links=_LINK)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("if not self.encoding and self.content", "if not self.encoding and False"),
        ("if not self.encoding and self.content", "if not self.encoding and self.title"),
        ("if not self.encoding and self.content", "if not self.encoding or self.content"),
        (
            "return self.content.decode(enc)",
            "try:\n                    return self.content.decode(enc)\n                finally:\n                    return None",
        ),
        ("self.content.decode(enc)", "self.content.decode(enc, errors='ignore')"),
    ],
)
def test_an_unrelated_condition_or_discarded_value_is_insufficient(old: str, new: str) -> None:
    files = {k: s.replace(old, new) for k, s in _BLOB.items()}
    _check(files, _READ, (), links=_LINK)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("calculate_scale", "calculate_scale2"),
        ("image.resize", "image.resize2"),
        ("scale =", "scale2 ="),
    ],
)
def test_numerals_cannot_vanish_from_an_operation(old: str, new: str) -> None:
    files = {k: s.replace(old, new) for k, s in _FILES.items()}
    _check(files, _QUERY, (), links=_LINK)


def test_ambiguous_consumers_are_left_for_live_search() -> None:
    files = {
        **_FILES,
        "lib/icons.py": _FILES[_RENDER].replace("class Thumbnail", "class ThumbnailGrid"),
    }
    _check(files, _QUERY, (), links=(*_LINK, (3, 1, 1, 0)))


@pytest.mark.parametrize(
    "modification",
    [
        "The thumbnail image under billing looks small.",
        "The thumbnail image is not changing.",
        "The thumbnail image fails before the release.",
        "The thumbnail image tests fail.",
    ],
)
def test_scope_and_negation_are_not_context(modification: str) -> None:
    _check(
        _FILES, _QUERY.replace("The thumbnail image looks small.", modification), (), links=_LINK
    )


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("image.resize", "image.can_resize"),
        ("image.resize", "image.get_resize"),
        ("calculate_scale", "can_calculate_scale"),
        ("image.width", "(yield image.width)"),
        (
            "class Thumbnail:",
            "class Thumbnail:\n    global calculate_scale\n    calculate_scale = lambda image: 1",
        ),
    ],
)
def test_all_parts_of_the_binding_and_operation_must_match(old: str, new: str) -> None:
    files = {k: s.replace(old, new) for k, s in _FILES.items()}
    _check(files, _QUERY, (), links=_LINK)


def test_a_package_can_hide_a_module_with_the_same_name() -> None:
    files = {**_FILES, "lib/scale/__init__.py": "calculate_scale = lambda image: 1\n"}
    _check(files, _QUERY, (), links=_LINK)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("self.content", "self.content2"),
        ("self.content", "self.get_content"),
        ("head[::2]", "head[1::2]"),
        ("head[:2]", "head[:1]"),
        ("head[::2] == b'\\0\\0'", "head[:2] == codecs.BOM_UTF16_BE"),
        ("head[::2] == b'\\0\\0'", "head[::2] == b'x'"),
        (
            "if head[::2] == b'\\0\\0':\n        return",
            "if False:\n        if head[::2] == b'\\0\\0':\n            return",
        ),
        (
            "if head[::2] == b'\\0\\0':\n        return",
            "if head:\n        def unused():\n            if head[::2] == b'\\0\\0':\n                return",
        ),
    ],
)
def test_only_matching_byte_positions_in_the_detector_count(old: str, new: str) -> None:
    assert any(old in s for s in _BLOB.values())
    files = {k: s.replace(old, new) for k, s in _BLOB.items()}
    _check(files, _READ, (), links=_LINK)


def test_a_count_of_nulls_can_guard_the_byte_order_check() -> None:
    files = dict(_BLOB)
    files["lib/detect.py"] = r"""import codecs
null = "\x00".encode("ascii")
pair = null * 2

def detect_text_encoding(raw):
    head = raw[:4]
    if head[:2] in (codecs.BOM_UTF16_BE, codecs.BOM_UTF16_LE):
        return "utf-16"
    count = head.count(null)
    if count == 2:
        if head[1::2] == pair:
            return "utf-16-le"
        if head[::2] == pair:
            return "utf-16-be"
    return None
"""
    _check(files, _READ, tuple(reversed(files)), links=_LINK)
    for old, new in [
        ("if count == 2:", 'if count == 2: return "utf-8"\n    if count == 2:'),
        ("count == 2", "count == 3"),
        ("null * 2", "null * 3"),
        ("head.count", "other.count"),
    ]:
        changed = {k: t.replace(old, new) for k, t in files.items()}
        _check(changed, _READ, (), links=_LINK)


@pytest.mark.skipif(sys.version_info < (3, 12), reason="type parameter syntax")
@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("def show(", "def show[calculate_scale]("),
        ("class Thumbnail:", "class Thumbnail[calculate_scale]:"),
        ("def read(", "def read[detect_text_encoding]("),
        ("def detect_text_encoding(", "def detect_text_encoding[codecs]("),
    ],
)
def test_a_type_parameter_can_hide_the_import(old: str, new: str) -> None:
    data, query = (_FILES, _QUERY) if "calculate_scale" in new else (_BLOB, _READ)
    assert any(old in s for s in data.values())
    _check({k: s.replace(old, new) for k, s in data.items()}, query, (), links=_LINK)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("return None", "yield None"),
        ("if head[::2]", "if True: return None\n    if head[::2]"),
        ("if head[::2]", "if False: yield None\n    if head[::2]"),
        ('return ""', "yield from []"),
    ],
)
def test_a_generator_or_prior_exit_cannot_supply_the_codec(old: str, new: str) -> None:
    assert any(old in s for s in _BLOB.values())
    _check({k: s.replace(old, new) for k, s in _BLOB.items()}, _READ, (), links=_LINK)


def test_a_nested_class_can_replace_the_module_constant() -> None:
    files = dict(_BLOB)
    files["lib/detect.py"] = "zero = b'\\0'\nzeros = zero * 2\n" + files["lib/detect.py"].replace(
        "b'\\0\\0'", "zeros"
    )
    _check(files, _READ, tuple(reversed(files)), links=_LINK)
    files["lib/detect.py"] += "class Change:\n    global zeros\n    zeros = b'xx'\n"
    _check(files, _READ, (), links=_LINK)


def test_a_longer_probe_must_not_be_hidden_by_a_shorter_prefix() -> None:
    files = dict(_BLOB)
    files["lib/detect.py"] = r"""import codecs

def detect_text_encoding(raw):
    head = raw[:4]
    if head in (codecs.BOM_UTF32_BE, codecs.BOM_UTF32_LE):
        return "utf-32"
    if head[::2] == b'\0\0':
        return "utf-16-be"
    if head[:3] == b'\0\0\0':
        return "utf-32-be"
    return None
"""
    _check(files, _READ.replace("16", "32"), (), links=_LINK)
