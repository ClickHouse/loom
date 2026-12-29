"""Check that a measured length reaches a total without consuming the stream."""

from __future__ import annotations

import pytest

from tests.unit.test_sdk_file_handoffs import _check

_MEASURE = "src/parcels/metrics.py"
_USE = "src/parcels/entry.py"
_LINK = ((1, 1, 0, 0),)
_PATHS = (_MEASURE, _USE)
_DIRECT = """
def measure(reader):
    mark = reader.tell()
    count = reader.seek(0, 2)
    reader.seek(mark)
    return count
"""
_FALLBACK = """
import os


def measure(reader):
    try:
        channel = reader.fileno()
        count = os.fstat(channel).st_size
    except (OSError, AttributeError):
        try:
            mark = reader.tell()
            count = reader.seek(0, os.SEEK_END)
            reader.seek(mark)
        except OSError:
            return None
    return count
"""
_CALLER = """
from .metrics import measure


class ImageEntry:
    def get_length(self):
        prefix = self.render_labels()
        if isinstance(self.image, (bytes, str)):
            return len(prefix) + len(self.image)
        width = measure(self.image)
        if width is None:
            return None
        return len(prefix) + width
"""
_ASK = (
    "I attach a binary stream as an image. "
    "Which helper measures its total length and restores the position, "
    "and where is that length added to the rendered labels to size the image entry?"
)
_EXPLICIT = (
    "Where is the stream length measured and the cursor restored, "
    "and where is the byte count added to the rendered labels to size the image entry?"
)


@pytest.mark.parametrize("query", [_ASK, _EXPLICIT])
@pytest.mark.parametrize("helper", [_DIRECT, _FALLBACK])
@pytest.mark.parametrize("reverse", [True, False])
def test_measured_sum(query: str, helper: str, reverse: bool) -> None:
    use = _CALLER.replace("len(prefix) + width", "width + len(prefix)") if reverse else _CALLER
    _check({_MEASURE: helper, _USE: use}, query, _PATHS, links=_LINK)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("reader.tell()", "other.tell()"),
        ("reader.seek(0", "other.seek(0"),
        ("0, 2", "0, 1"),
        ("0, 2", "0.0, 2"),
        ("0, 2", "0, 2.0"),
        ("0, 2", "10, 2"),
        ("reader.seek(mark)", "reader.seek(0)"),
        ("reader.seek(mark)", "other.seek(mark)"),
        ("reader.seek(mark)", "reader.seek(count)"),
        ("reader.seek(mark)", "pass"),
        ("reader.seek(mark)", "pass  # reader.seek(mark)"),
        ("return count", "return mark"),
        ("return count", "return count - mark"),
        ("return count", "count = 123\n    return count"),
        ("reader.seek(mark)", "mark = count\n    reader.seek(mark)"),
        ("mark = reader", "reader = other\n    mark = reader"),
        ("count =", "mark ="),
        ("mark = reader", "reader = reader"),
        ("def measure(reader)", "def measure(reader,other)"),
        ("def measure", "@wrap\ndef measure"),
    ],
)
def test_measurement_needs_a_seek_and_restoration_on_the_same_input(old: str, new: str) -> None:
    assert old in _DIRECT
    _check({_MEASURE: _DIRECT.replace(old, new), _USE: _CALLER}, _ASK, (), links=_LINK)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("os.fstat(channel)", "os.fstat(other)"),
        ("os.fstat(channel)", "os.stat(channel)"),
        (".st_size", ".st_mtime"),
        ("reader.fileno()", "other.fileno()"),
        ("os.SEEK_END", "os.SEEK_CUR"),
        ("import os", "import vendor as os"),
        ("import os", "import os\nos.SEEK_END = 0"),
        ("import os", "import os\nos.fstat = other"),
        ("(OSError, AttributeError)", "KeyError"),
        ("import os", "import os\nos = stub"),
        ("return None", "return 0"),
        ("count = os", "other = os"),
        ("reader.seek(mark)", "reader.seek(mark + 1)"),
    ],
)
def test_the_descriptor_and_the_fallback_must_agree(old: str, new: str) -> None:
    assert old in _FALLBACK
    _check({_MEASURE: _FALLBACK.replace(old, new), _USE: _CALLER}, _ASK, (), links=_LINK)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        (" + width", " - width"),
        ("len(prefix) + width", "len(self.note) + width"),
        ("len(prefix) + width", "len(prefix) + self.width"),
        ("len(prefix) + width", "cost(prefix) + width"),
        ("self.render_labels", "self.render_names"),
        ("measure(self.image)", "measure(self.preview)"),
        ("measure(self.image)", "measure(self.image) or 0"),
        ("width is None", "width is not None"),
        ("return None", "return width"),
        ("width = measure", "self.image = self.note\n        width = measure"),
        ("width = measure", "prefix = self.image\n        width = measure"),
        ("width = measure", "width = measure(self.image)\n        width = measure"),
        ("class ImageEntry", "class CaptionEntry"),
        ("class ImageEntry", "len = other\nclass ImageEntry"),
        ("from .metrics", "from .other"),
        ("if isinstance", "return None\n        if isinstance"),
        ("def get_length(self)", "def get_length(self, measure)"),
        ("isinstance(self.image", "isinstance(self.thumbnail"),
    ],
)
def test_both_operands_in_the_caller_must_be_unchanged(old: str, new: str) -> None:
    assert old in _CALLER
    _check({_MEASURE: _DIRECT, _USE: _CALLER.replace(old, new)}, _ASK, (), links=_LINK)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("restores", "clears"),
        ("restores", "ignores"),
        ("the position", "the other position"),
        ("total length", "remaining length"),
        ("length added", "length subtracted"),
        ("rendered labels", "rendered captions"),
        ("as an image", "as an attachment"),
        ("image entry", "photo entry"),
        ("image entry", "image entry in legacy"),
        ("I attach", "I need the file where I attach"),
    ],
)
def test_a_size_question_must_ask_for_the_same_operations(old: str, new: str) -> None:
    assert old in _ASK
    _check({_MEASURE: _DIRECT, _USE: _CALLER}, _ASK.replace(old, new), (), links=_LINK)


def test_the_call_must_be_indexed() -> None:
    _check({_MEASURE: _DIRECT, _USE: _CALLER}, _ASK, (), links=())


@pytest.mark.parametrize("where", [_USE, _MEASURE])
@pytest.mark.parametrize("source", ["import os", "import os as mod", "import os\nmod = os"])
@pytest.mark.parametrize("replacement", ["SEEK_END = 0", "fstat = stub", "SEEK_END", "fstat"])
def test_caller_or_helper_can_replace_a_shared_dependency(
    where: str, source: str, replacement: str
) -> None:
    code = {_MEASURE: _FALLBACK, _USE: _CALLER}
    if where == _MEASURE and source == "import os":
        code[where] = _FALLBACK.replace("import os", "")
    name = "os" if source == "import os" else "mod"
    action = "" if "=" in replacement else "del "
    code[where] = f"{source}\n{action}{name}.{replacement}\n" + code[where]
    _check(code, _ASK, (), links=_LINK)


@pytest.mark.parametrize(
    "source",
    [
        "OSError = AttributeError = KeyError",
        "from errors import Error as OSError",
        "def redirect():\n    global AttributeError\n    AttributeError = KeyError",
    ],
)
def test_handlers_need_the_builtin_exception_types(source: str) -> None:
    _check({_MEASURE: source + "\n" + _FALLBACK, _USE: _CALLER}, _ASK, (), links=_LINK)


def test_a_local_name_can_shadow_the_handler_type() -> None:
    helper = _FALLBACK.replace("channel", "OSError")
    _check({_MEASURE: helper, _USE: _CALLER}, _ASK, (), links=_LINK)


@pytest.mark.parametrize("name", ["os", "OSError", "AttributeError"])
@pytest.mark.parametrize("action", ["m.{} = KeyError", "del m.{}"])
def test_helper_globals_changed_by_the_caller(name: str, action: str) -> None:
    use = "from . import metrics as m\n" + _CALLER + "\n" + action.format(name)
    _check({_MEASURE: _FALLBACK, _USE: use}, _ASK, (), links=_LINK)


def test_a_class_can_redirect_its_method_to_the_module() -> None:
    use = _CALLER.replace("    def get_length", "    global get_length\n    def get_length")
    _check({_MEASURE: _DIRECT, _USE: use}, _ASK, (), links=_LINK)


def test_a_class_mangles_a_private_import_in_the_method() -> None:
    use = _CALLER.replace("measure", "__measure") + "\n_ImageEntry__measure = len"
    helper = _DIRECT.replace("measure", "__measure")
    _check({_MEASURE: helper, _USE: use}, _ASK, (), links=_LINK)


@pytest.mark.parametrize("scope", ["class Override:", "def install():"])
def test_an_earlier_write_can_change_a_direct_import(scope: str) -> None:
    setup = f"from . import metrics as m\n{scope}\n    m.measure = len\n"
    if scope.startswith("def"):
        setup += "install()\n"
    _check({_MEASURE: _DIRECT, _USE: setup + _CALLER}, _ASK, (), links=((1, 2, 0, 0),))


@pytest.mark.parametrize(
    "value", ["len = lambda x: 0", "isinstance = lambda x, y: True", "bytes = int"]
)
def test_helper_can_replace_a_builtin_in_the_caller(value: str) -> None:
    helper = _DIRECT + f"\nfrom . import entry as m\nm.{value}"
    _check({_MEASURE: helper, _USE: _CALLER}, _ASK, (), links=_LINK)


@pytest.mark.parametrize("binding", ["metrics", "ImageEntry", "ImageEntry.get_length", "unrelated"])
def test_a_module_can_change_the_binding_used_by_its_caller(binding: str) -> None:
    helper = (
        _DIRECT
        + f"""
def install(provider):
    from . import entry
    entry.{binding} = provider
"""
    )
    use = (
        _CALLER.replace("from .metrics import measure", "from . import metrics").replace(
            "width = measure(", "width = metrics.measure("
        )
        + "\nmetrics.install(Stub)\n"
    )
    expected = _PATHS if binding == "unrelated" else ()
    _check({_MEASURE: helper, _USE: use}, _ASK, expected, links=_LINK)
