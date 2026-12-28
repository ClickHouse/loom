"""Follow one imported value through a form field or a multipart filename."""

from __future__ import annotations

from unittest.mock import Mock

import pytest

from tests.unit.test_sdk_file_handoffs import _REV, _catalog, _check

_WRITER = "parcel/writer.py"
_VALUES = "parcel/values.py"
_PAIR = (_VALUES, _WRITER)
_FORM = {
    _WRITER: """\
from urllib.parse import urlencode
from .values import as_text

def pack_form(payload):
    fields = []
    for label, entries in payload.items():
        if isinstance(entries, (tuple, list)):
            fields.extend([(label, as_text(entry)) for entry in entries])
        else:
            fields.append((label, as_text(entries)))
    wire = urlencode(fields, doseq=True).encode("utf-8")
    return len(wire), Stream(wire)
""",
    _VALUES: """\
def as_text(item):
    if item is None:
        return ""
    if item is False:
        return "false"
    if item is True:
        return "true"
    return str(item)
""",
}
_REPEAT = (
    "The form body contains ready=false&ready=true&ready=. "
    "Where are booleans and nulls converted to strings, "
    "and how does the form encoder repeat the key for each item?"
)
_LINK = ((0, 1, 1, 0),)
_UPLOAD = {
    _WRITER: """\
from fields import UploadField, encode_multipart
from .values import infer_name

class Upload:
    @staticmethod
    def encode_parts(sources):
        parts = []
        for field, item in sources.items():
            if isinstance(item, (list, tuple)):
                title, content = item
            else:
                title = infer_name(item) or field
                content = item
            if content is None:
                continue
            part = UploadField(name=field, filename=title, data=content)
            part.make_multipart()
            parts.append(part)
        return encode_multipart(parts)
""",
    _VALUES: """\
import os

def infer_name(stream):
    path = getattr(stream, "name", None)
    if path and isinstance(path, str):
        return os.path.basename(path)
""",
}
_NAME = (
    "My multipart upload has just a filename although the file object has a path in its name. "
    "How is the filename derived from the file object, "
    "and where is it passed as the part's filename?"
)


def test_each_input_keeps_its_key_through_encoding() -> None:
    _check(_FORM, _REPEAT, _PAIR)


def test_the_name_flows_from_the_object_into_the_part() -> None:
    _check(_UPLOAD, _NAME, _PAIR, links=_LINK)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ('return ""', 'return "None"'),
        ('return "true"', 'return "false"'),
        ("item is True", "other is True"),
        ("item is False", "item is 0"),
        ("entry in entries", "entry in payload"),
        ("entry in entries", "entry in entries if entry"),
        ("label, as_text(entry)", "entry, as_text(entry)"),
        ("as_text(entry)", "as_text(entries)"),
        ("fields.extend", "elsewhere.extend"),
        ("entries, (tuple, list)", "entries, tuple"),
        ("from urllib.parse", "from codecs"),
        ("urlencode(fields", "urlencode(payload"),
        ("Stream(wire)", "Stream(payload)"),
        ("def pack_form", "list = tuple\ndef pack_form"),
        ("def as_text", "as_text = other\ndef as_text"),
        ("payload):", "payload, as_text):"),
        ("from .values", "from .other"),
    ],
)
def test_a_repeated_field_needs_the_same_key_and_conversion(old: str, new: str) -> None:
    assert any(old in src for src in _FORM.values())
    _check({k: src.replace(old, new) for k, src in _FORM.items()}, _REPEAT, ())


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ('"name"', '"title"'),
        ("getattr(stream", "getattr(other"),
        ("basename(path)", "basename(another)"),
        ("basename(path)", "dirname(path)"),
        ("if path and", "if False and"),
        ("import os", "import storage as os"),
        ("import os", "import os\nos.path.basename = fake"),
        ("from .values", "from .external"),
        ("class Upload", "staticmethod = other\nclass Upload"),
        ("@staticmethod", "@classmethod"),
        ("infer_name(item)", "infer_name(field)"),
        ("infer_name(item) or field", "field or infer_name(item)"),
        ("content = item\n            if content", "title = item\n            if content"),
        ("name=field", "name=item"),
        ("filename=title", "filename=field"),
        ("filename=title", "label=title"),
        ("part.make_multipart", "other.make_multipart"),
        ("parts = []", "infer_name = replacement\n        parts = []"),
        ("parts = []", "return None\n        parts = []"),
        ("parts = []", "UploadField = replacement\n        parts = []"),
    ],
)
def test_only_the_inferred_name_reaches_the_filename_argument(old: str, new: str) -> None:
    assert any(old in src for src in _UPLOAD.values())
    changed = {k: src.replace(old, new) for k, src in _UPLOAD.items()}
    _check(changed, _NAME, (), links=_LINK)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("ready=true", "hidden=true"),
        ("ready=false", "ready=0"),
        ("ready=.", "ready=null."),
        ("form body", "JSON body"),
        ("booleans", "numbers"),
        ("repeat the key", "remove the key"),
        ("repeat the key", "never repeat the key"),
        ("for each item", "in tests"),
        ("the key", "the key under billing"),
        ("The form", "Find the form"),
    ],
)
def test_conflicting_reports_or_requests_do_not_read_the_checkout(old: str, new: str) -> None:
    read = Mock(return_value=_FORM)
    source = _catalog(_FORM).defer_sources(read, expected_commit=_REV)
    assert source and old in _REPEAT
    assert source.shortlist(_REPEAT.replace(old, new), expected_commit=_REV) == ()
    read.assert_not_called()


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("file object has", "file object never has"),
        ("filename derived", "filename deleted"),
        ("the file object,", "the file object under billing,"),
        ("part's filename", "part's size"),
        ("as the part's filename", "as the part's filename in tests"),
        ("multipart", "archive"),
    ],
)
def test_name_questions_need_the_source_and_destination(old: str, new: str) -> None:
    assert old in _NAME
    _check(_UPLOAD, _NAME.replace(old, new), (), links=_LINK)


@pytest.mark.parametrize("links", [(), ((1, 0, 0, 0),)])
def test_the_index_confirms_the_direction(links: tuple[tuple[int, int, int, int], ...]) -> None:
    _check(_FORM, _REPEAT, (), links=links)


def test_two_matching_encoders_leave_the_choice_to_live_search() -> None:
    files = {**_FORM, "parcel/transport.py": _FORM[_WRITER]}
    _check(files, _REPEAT, (), links=((0, 0, 1, 0), (2, 0, 1, 0)))


def test_a_sequence_example_and_an_early_return_chain() -> None:
    source = {
        _WRITER: _FORM[_WRITER]
        .replace(
            "[(label, as_text(entry)) for entry in entries]",
            "(label, as_text(entry)) for entry in entries",
        )
        .replace(
            'wire = urlencode(fields, doseq=True).encode("utf-8")\n    return len(wire), Stream(wire)',
            "return urlencode(fields)",
        ),
        _VALUES: _FORM[_VALUES]
        .replace("    if item is F", "    elif item is F")
        .replace("    if item is T", "    elif item is T"),
    }
    query = (
        "My form sends a sequence of options as option=&option=false&option=true. "
        "How do nulls and booleans get their string values, "
        "and where does the form encoder use them to repeat the same field key?"
    )
    _check(source, query, _PAIR)
    _check(source, query.partition(". ")[2], _PAIR)


def test_a_normalized_collection_with_an_explicit_filename_alternative() -> None:
    source = {
        _WRITER: (
            "from .pairs import to_pairs\n"
            + _UPLOAD[_WRITER]
            .replace(
                "for field, item in sources.items():",
                "sources = to_pairs(sources or {})\n"
                "        for field, item in sources:\n"
                "            kind = None",
            )
            .replace(
                "return encode_multipart(parts)",
                "body, media = encode_multipart(parts)\n        return body, media",
            )
        ),
        _VALUES: (
            "from .strings import str, basestring\n"
            + _UPLOAD[_VALUES].replace(
                "isinstance(path, str)",
                'isinstance(path, basestring) and path[0] != "[" and path[-1] != "]"',
            )
        ),
    }
    query = (
        "Our multipart request includes only a basename while a file object contains directories in its name. "
        "Where is the name inferred from that object and how does it become the field’s filename?"
    )
    _check(source, query, _PAIR, links=_LINK)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("if content is None", "if content is not None"),
        ("content = item\n            if content", "content = None\n            if content"),
        ("if content is None", "if missing is None"),
        ("part.make_multipart()", 'part.make_multipart(filename="new")'),
        ("parts = []", "if not False: return []\n        parts = []"),
        ("import os", "import os\nimport builtins\nbuiltins.getattr = replacement"),
        ("import os", "import os\nstr = replacement"),
        ("parts.append(part)", "parts.append(other)"),
        ("return encode_multipart(parts)", "return encode_multipart(sources)"),
        ("@staticmethod", "staticmethod = wrapper\n    @staticmethod"),
        ("@staticmethod", "@wrapper\n    @staticmethod"),
        ("def infer_name", "from hidden import *\ndef infer_name"),
        ("def infer_name", "@wrapper\ndef infer_name"),
        ("class Upload", "class Side:\n    global infer_name\n    infer_name = fake\nclass Upload"),
        ("def infer_name", "import re as os\ndef infer_name"),
        ("for field, item", "for field, field"),
    ],
)
def test_an_import_or_result_must_survive_the_call_path(old: str, new: str) -> None:
    assert any(old in src for src in _UPLOAD.values())
    changed = {k: src.replace(old, new) for k, src in _UPLOAD.items()}
    _check(changed, _NAME, (), links=_LINK)


def test_an_inner_loop_can_append_one_pair_per_input() -> None:
    src = _FORM[_WRITER].replace(
        "fields.extend([(label, as_text(entry)) for entry in entries])",
        "for entry in entries:\n                fields.append((label, as_text(entry)))",
    )
    _check({**_FORM, _WRITER: src}, _REPEAT, _PAIR)
    _check({**_FORM, _WRITER: src.replace("in entries:", "in payload:")}, _REPEAT, ())


def test_a_basename_call_can_read_the_attribute_directly() -> None:
    query = (
        "How is the filename inferred from the file object, "
        "and where does it become the multipart part's filename?"
    )
    source = {
        **_UPLOAD,
        _VALUES: "import os\ndef infer_name(file): return os.path.basename(file.name)\n",
    }
    _check(source, query, _PAIR, links=_LINK)
    _check(
        {**source, _VALUES: source[_VALUES].replace("file.name", "other.name")},
        query,
        (),
        links=_LINK,
    )


@pytest.mark.parametrize("path", [_WRITER, _VALUES])
def test_same_size_input_with_a_shifted_declaration_is_stale(path: str) -> None:
    indexed = {**_FORM, path: _FORM[path] + "\n"}
    shifted = {**_FORM, path: "\n" + _FORM[path]}
    catalog = _catalog(indexed)
    eager = catalog.with_sources(shifted, expected_commit=_REV)
    deferred = catalog.defer_sources(lambda *_: shifted, expected_commit=_REV)
    assert eager and deferred
    for local in (eager, deferred):
        assert local.shortlist(_REPEAT, expected_commit=_REV) == ()


def test_a_second_owner_of_the_conversion_is_ambiguous() -> None:
    _check({**_FORM, "parcel/archive.py": _FORM[_VALUES]}, _REPEAT, ())


def test_both_declarations_share_the_handoff_budget() -> None:
    padding = "    #" + "-" * (192 * 1024) + "\n"
    sources = {path: text.replace("    ", padding + "    ", 1) for path, text in _FORM.items()}
    _check(sources, _REPEAT, ())


@pytest.mark.parametrize(
    ("path", "change"),
    [
        (_WRITER, "from . import values as v\nv.getattr = read"),
        (_WRITER, "from . import values as v\nv.str = bytes"),
        (_VALUES, "from . import writer as w\nw.Upload = other"),
        (_VALUES, "from . import writer as w\nw.Upload.encode_parts = other"),
    ],
)
def test_both_modules_can_redirect_a_dependency(path: str, change: str) -> None:
    _check({**_UPLOAD, path: _UPLOAD[path] + change + "\n"}, _NAME, (), links=_LINK)


def test_the_report_can_describe_the_source_path_first() -> None:
    query = (
        "The file object's name contains a full path but the multipart upload shows just the basename. "
        "Where is the filename extracted from the object, and where is it used as the field's filename?"
    )
    _check(_UPLOAD, query, _PAIR, links=_LINK)
    _check(_UPLOAD, query.replace("a full path", "a version"), (), links=_LINK)


@pytest.mark.parametrize(
    "before",
    [
        "if isinstance(sources, object): raise ValueError",
        "for key in list(sources): del sources[key]",
        "other = sources",
        "remaining = sources.clear()",
        "for key in sources: sources.pop(key)",
    ],
)
def test_validation_must_leave_the_upload_input_available(before: str) -> None:
    code = _UPLOAD[_WRITER].replace("parts = []", before + "\n        parts = []")
    _check({**_UPLOAD, _WRITER: code}, _NAME, (), links=_LINK)


def test_a_separate_form_field_loop_can_precede_the_upload() -> None:
    code = (
        _UPLOAD[_WRITER]
        .replace("(sources):", "(sources, fields):")
        .replace(
            "parts = []",
            "if not sources: raise ValueError\n        elif isinstance(fields, str): raise ValueError\n"
            "        parts = []\n        for key, entry in fields: parts.append((key,entry))",
        )
    )
    _check({**_UPLOAD, _WRITER: code}, _NAME, _PAIR, links=_LINK)
    _check(
        {**_UPLOAD, _WRITER: code.replace("parts.append((key,entry))", "sources.clear()")},
        _NAME,
        (),
        links=_LINK,
    )


def test_an_instance_path_does_not_replace_the_path_module() -> None:
    extra = "\nclass Record:\n    def __init__(self, path): self.path = path\n"
    _check({**_UPLOAD, _VALUES: _UPLOAD[_VALUES] + extra}, _NAME, _PAIR, links=_LINK)
    for change in (
        "import os as files\nfiles.path = other",
        "paths = os.path\npaths.basename = new",
    ):
        _check(
            {**_UPLOAD, _VALUES: _UPLOAD[_VALUES] + extra + change + "\n"}, _NAME, (), links=_LINK
        )


def test_a_plain_form_encoder_does_not_use_the_static_method_decorator() -> None:
    _check({**_FORM, _WRITER: "staticmethod = other\n" + _FORM[_WRITER]}, _REPEAT, _PAIR)


@pytest.mark.parametrize("name", ["str", "bytes", "basestring"])
def test_a_replaced_text_type_cannot_validate_the_upload_input(name: str) -> None:
    code = _UPLOAD[_WRITER].replace(
        "parts = []", f"if isinstance(sources, {name}): raise ValueError\n        parts = []"
    )
    for setup in (f"{name} = object\n", f"from . import writer as w\nw.{name} = object\n"):
        _check({**_UPLOAD, _WRITER: setup + code}, _NAME, (), links=_LINK)
    prefix = "from .strings import basestring\n" if name == "basestring" else ""
    _check({**_UPLOAD, _WRITER: prefix + code}, _NAME, _PAIR, links=_LINK)


_SENT = (
    "After I encode my form data, the sequence of items is sent as item=&item=true&item=false. "
    "How are booleans and nulls converted to text, and where does the form encoder "
    "map those values into repeated occurrences of a single key?"
)
_OBJECT_FIRST = (
    "The name of our file object includes a full path, but the multipart receiver sees just the filename. "
    "How is a name inferred from the file object, and where is it used as the filename for that field?"
)


@pytest.mark.parametrize(
    "lead",
    [
        "When we submit our form, a list of items comes out",
        "After we send the form body the sequence of items appears",
    ],
)
def test_the_report_can_start_with_either_the_form_or_its_submission(lead: str) -> None:
    question = lead + " as " + _SENT.partition(" as ")[2]
    _check(_FORM, question, _PAIR)
    _check(_FORM, question.replace("map those values", "turn those strings"), _PAIR)
    _check(_FORM, question, (), links=())


@pytest.mark.parametrize("subject", ["The name on my file object", "The name of a file object"])
def test_a_report_can_name_the_source_first(subject: str) -> None:
    question = _OBJECT_FIRST.replace("The name of our file object", subject)
    _check(_UPLOAD, question, _PAIR, links=_LINK)
    _check(_UPLOAD, question.replace("for that field", "of the part"), _PAIR, links=_LINK)
    _check(_UPLOAD, question, (), links=())


@pytest.mark.parametrize(
    "old,new",
    [
        ("items", "states"),
        ("item=true", "new=true"),
        ("item=&", "item=none&"),
        ("single key", "different key"),
        ("those values", "the keys"),
        ("I encode", "I discard"),
        ("key?", "key in another module?"),
    ],
)
def test_a_submission_needs_one_repeated_key_and_the_reported_values(old: str, new: str) -> None:
    read = Mock(side_effect=AssertionError)
    local = _catalog(_FORM).defer_sources(read, expected_commit=_REV)
    assert old in _SENT and local
    assert local.shortlist(_SENT.replace(old, new, 1), expected_commit=_REV) == ()
    read.assert_not_called()


@pytest.mark.parametrize(
    "old,new",
    [
        ("name of", "type of"),
        ("file object includes", "file object excludes"),
        ("for that field", "for the sender"),
        ("filename for", "size for"),
        ("inferred", "ignored"),
        ("file object, and", "part, and"),
    ],
)
def test_a_received_filename_must_come_from_the_specified_object(old: str, new: str) -> None:
    assert old in _OBJECT_FIRST
    _check(_UPLOAD, _OBJECT_FIRST.replace(old, new), (), links=_LINK)


def test_the_two_reports_match_with_the_required_calls() -> None:
    _check(_FORM, _SENT, _PAIR)
    _check(_UPLOAD, _OBJECT_FIRST, _PAIR, links=_LINK)


@pytest.mark.parametrize("count", ["per list item", "for every element", "for each value"])
def test_a_key_repeats_across_items_only(count: str) -> None:
    start = _SENT.partition("map those values")[0]
    _check(_FORM, start + f"repeat the same field key {count}?", _PAIR)
    multiple = start + "map those values into multiple copies of one key"
    _check(_FORM, multiple + "?", _PAIR)
    _check(_FORM, multiple + f" {count}?", ())
