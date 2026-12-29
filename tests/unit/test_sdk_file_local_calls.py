"""Omitted links permit a source proof for a result, never a general graph edge."""

from __future__ import annotations

from typing import Any
from unittest.mock import Mock, patch

import pytest
from loom.file_catalog import FileCatalog, from_files

from tests.unit import (
    test_sdk_file_checked_arguments as checks,
)
from tests.unit import (
    test_sdk_file_encoded_fields as forms,
)
from tests.unit import test_sdk_file_flow_roles as roles
from tests.unit import (
    test_sdk_file_generators as generators,
)
from tests.unit import (
    test_sdk_file_handoffs as calls,
)
from tests.unit import (
    test_sdk_file_optional_components as components,
)
from tests.unit import (
    test_sdk_file_result_uses as results,
)
from tests.unit import (
    test_sdk_file_version_aliases as versions,
)
from tests.unit.test_sdk_file_handoffs import _REV


def _package(files: dict[str, str]) -> dict[str, str]:
    root = next(iter(files)).rpartition("/")[0]
    return {**files, root + "/__init__.py": ""}


def _catalog(files: dict[str, str], mode: str = "omitted") -> FileCatalog:
    def listing(
        org: str, namespace: str, payload: dict[str, Any], *, include_links: bool
    ) -> FileCatalog | None:
        rows = payload["files"]
        if mode != "empty":
            for row in rows:
                del row["links"]
        if mode == "partial":
            rows[0]["links"] = []
        if mode == "invalid":
            rows[0]["links"] = "unavailable"
        if mode == "nested":
            outer = rows[0]["declarations"][0]
            rows[0]["declarations"].append(
                {
                    **outer,
                    "name": "inner",
                    "qualified_name": outer["qualified_name"] + "::inner",
                    "start_line": 2,
                }
            )
        if mode == "stale":
            rows[0]["declarations"][0]["start_line"] += 1
        return from_files(
            org,
            namespace,
            payload,
            include_links=include_links and mode != "disabled",
            path_prefix="parcel/" if mode == "prefix" else "",
        )

    with patch.object(calls, "from_files", side_effect=listing):
        return calls._catalog(files, links=())


@pytest.mark.parametrize(
    "files, query, expected",
    [
        (checks._INPUT, checks._BATCH, checks._PAIR),
        (checks._SETTINGS, checks._NAMED, checks._PAIR),
        (forms._FORM, forms._REPEAT, forms._PAIR),
        (calls._CONFIG, calls._SETTING, calls._FILES[::-1]),
        (components._FILES, components._QUERY, components._EXPECT),
        (results._FILES, results._QUERY, results._PAIR),
        (generators._FILES, generators._QUERY, (generators._HELPER,)),
        (versions._FILES, versions._QUERY, (versions._DESKTOP, versions._INDEX)),
    ],
)
def test_an_import_and_checked_use_can_locate_the_files_when_links_are_omitted(
    files: dict[str, str], query: str, expected: tuple[str, ...]
) -> None:
    sources = _package(files)
    catalog = _catalog(sources)
    assert catalog._links_omitted and not catalog._links
    assert not catalog.shortlist(query, expected_commit=_REV)
    read = Mock(return_value=sources)
    eager = catalog.with_sources(sources, expected_commit=_REV)
    lazy = catalog.defer_sources(read, expected_commit=_REV)
    assert eager and lazy
    assert not lazy.shortlist(query, expected_commit="e" * 40)
    read.assert_not_called()
    for target in (eager, lazy, lazy):
        assert target.shortlist(query, expected_commit=_REV) == expected
    read.assert_called_once_with(_REV, tuple(sources))
    assert eager.catalog is catalog and not catalog._links
    assert not eager._handoffs.handoffs


@pytest.mark.parametrize("mode", ["empty", "partial", "invalid", "disabled", "prefix"])
def test_explicit_or_incomplete_links_never_trigger_reconstruction(mode: str) -> None:
    files = _package(forms._FORM)
    catalog = _catalog(files, mode)
    assert not catalog._links_omitted
    eager = catalog.with_sources(files, expected_commit=_REV)
    read = Mock(side_effect=AssertionError)
    lazy = catalog.defer_sources(read, expected_commit=_REV)
    assert eager and lazy
    for target in (eager, lazy):
        assert not target.shortlist(forms._REPEAT, expected_commit=_REV)
    read.assert_not_called()


def _declines(files: dict[str, str], query: str, mode: str = "omitted") -> None:
    catalog = _catalog(files, mode)
    eager = catalog.with_sources(files, expected_commit=_REV)
    lazy = catalog.defer_sources(Mock(return_value=files), expected_commit=_REV)
    assert eager and lazy
    for target in (eager, lazy):
        assert not target.shortlist(query, expected_commit=_REV)


def test_link_checks_require_accurate_spans_and_an_unambiguous_import() -> None:
    files = _package(forms._FORM)
    _declines(files, forms._REPEAT, "stale")
    _declines(forms._FORM, forms._REPEAT)
    _declines({**files, "parcel/duplicate.py": files[forms._VALUES]}, forms._REPEAT)
    _declines({**files, "parcel/second.py": files[forms._WRITER]}, forms._REPEAT)
    _declines({**files, "parcel/values/__init__.py": ""}, forms._REPEAT)
    for old, new in (
        ("from .values", "from .others"),
        ("from .values", "from remote.values"),
        ("import as_text", "import as_text as convert"),
        ("fields = []", "as_text = replacement\n    fields = []"),
        ("as_text(entry)", "str(entry)"),
    ):
        assert old in files[forms._WRITER]
        _declines({**files, forms._WRITER: files[forms._WRITER].replace(old, new)}, forms._REPEAT)


def test_importing_a_package_attribute_does_not_identify_the_module() -> None:
    files = _package(checks._SETTINGS)
    for root in ("rules = other", "from somewhere import *", "def __getattr__(name): return other"):
        _declines({**files, "src/parcels/__init__.py": root + "\n"}, checks._NAMED)
    _declines({**files, "parcels.py": ""}, checks._NAMED)


def test_an_import_and_matching_words_are_not_a_result_check() -> None:
    path = calls._FILES[0]
    text = "from .packing import validate_zone\n" + calls._SOURCE[path].replace(
        "    from .packing import validate_zone\n", ""
    )
    files = _package({**calls._SOURCE, path: text})
    calls._check(files, calls._CREATION, calls._FILES)
    _declines(files, calls._CREATION)


@pytest.mark.parametrize(
    "files, query",
    [
        (components._FILES, components._QUERY.replace("empty fragment", "empty query")),
        (versions._FILES, versions._QUERY.replace("local bundle", "remote bundle")),
        (
            results._FILES,
            "The invoice is too small. Where does the service compute the fee, and where does it use that fee to update the bill?",
        ),
        (checks._INPUT, checks._BATCH.replace("reader", "writer")),
        (generators._FILES, generators._QUERY.replace("packer", "formatter")),
    ],
)
def test_no_read_for_conflicting_questions_or_missing_names(
    files: dict[str, str], query: str
) -> None:
    catalog = _catalog(_package(files))
    read = Mock(side_effect=AssertionError)
    lazy = catalog.defer_sources(read, expected_commit=_REV)
    assert lazy and not lazy.shortlist(query, expected_commit=_REV)
    read.assert_not_called()


def test_a_package_can_replace_the_helper_before_import() -> None:
    for change in (
        "rules.valid_sequence = lambda x: True",
        "del rules.valid_sequence",
        "setattr(rules, 'valid_sequence', replacement)",
        "setattr(rules, key, replacement)",
        "rules.__dict__['valid_sequence'] = replacement",
        "vars(rules)['valid_sequence'] = replacement",
    ):
        files = {
            **checks._INPUT,
            "src/parcels/__init__.py": "from . import rules\n" + change + "\n",
        }
        _declines(files, checks._BATCH)


def test_a_module_can_replace_the_calling_method() -> None:
    files = _package(results._FILES)
    for path in (results._RENDER, results._SCALE, "lib/__init__.py"):
        _declines(
            {**files, path: files[path] + "\nThumbnail.show = lambda self,image: None\n"},
            results._QUERY,
        )


def test_an_unrelated_instance_field_does_not_replace_an_imported_operation() -> None:
    files = _package(results._FILES)
    text = (
        files[results._RENDER]
        + """
class Button:
    def __init__(self, name, value):
        self.show = True
        setattr(self, name, value)
"""
    )
    files[results._RENDER] = text
    catalog = _catalog(files)
    local = catalog.with_sources(files, expected_commit=_REV)
    assert local and local.shortlist(results._QUERY, expected_commit=_REV) == results._PAIR
    replaced = text.replace(
        "class Thumbnail:", "class Thumbnail:\n    def __init__(self): self.show = other"
    )
    _declines({**files, results._RENDER: replaced}, results._QUERY)


_RESTORE = """def restore(obj, field, value):
    object.__setattr__(obj, field, value)
"""


@pytest.mark.parametrize(
    "sibling",
    [
        _RESTORE,
        """def restore(obj, fields):
    for field, value in fields:
        object.__setattr__(obj, field.name, value)

def install(cls):
    cls.restore_state = restore
""",
        """class Descriptor:
    def __get__(self, instance, owner):
        cache = instance.__dict__
        cache[self.name] = value
""",
    ],
)
def test_unimported_parameter_writes_leave_a_qualified_function_call(sibling: str) -> None:
    files = _package(versions._FILES)
    files["lib/state.py"] = sibling
    files[versions._DESKTOP] += "\ndef load(): return __import__('external')\n"
    catalog = _catalog(files)
    local = catalog.with_sources(files, expected_commit=_REV)
    assert local and local.shortlist(versions._QUERY, expected_commit=_REV) == (
        versions._DESKTOP,
        versions._INDEX,
    )
    assert not catalog._links


@pytest.mark.parametrize("other", ["src/lib/__init__.py", "src/lib.py", "src/external.py"])
def test_another_local_import_root_keeps_the_package_veto(other: str) -> None:
    files = _package(versions._FILES)
    files["lib/state.py"] = _RESTORE
    files[versions._DESKTOP] += "\ndef load(): return __import__('external')\n"
    files[other] = "from lib import state\n"
    _declines(files, versions._QUERY)


@pytest.mark.parametrize(
    "instruction",
    [
        "from . import state",
        "from .bridge import read",
        "from .missing import read",
        "import lib.state",
        "from somewhere import *",
        "load = __import__",
        "__import__(name)",
        "__import__('lib.state')",
        "from other import loader as __import__\n__import__('external')",
        "match loader:\n    case __import__: __import__('external')",
        "globals()['__import__'](name)",
        "importlib.import_module(name)",
        "sys.path.insert(0, local)",
        "import runpy\nrunpy.run_module(name)",
        "from pkgutil import resolve_name as load\nload(name)",
        "from pydoc import locate\nlocate(name)",
        "import pkgutil as util\nutil.resolve_name(name)",
        "import pydoc\npydoc.locate(name)",
        "load('lib:state')",
        "load('lib/state.py')",
        "load('state')",
    ],
)
def test_a_reachable_or_uncertain_import_keeps_parameter_writes(instruction: str) -> None:
    files = _package(versions._FILES)
    files["lib/state.py"] = _RESTORE
    files["lib/bridge.py"] = "from . import state\ndef read(): pass\n"
    for path in (versions._INDEX, versions._DESKTOP, "lib/__init__.py"):
        _declines({**files, path: files[path] + "\n" + instruction + "\n"}, versions._QUERY)


@pytest.mark.parametrize(
    "call",
    [
        "from pkgutil import resolve_name\nresolve_name('lib.state').restore",
        "from pydoc import locate as load\nload('lib.state.restore')",
        "import pkgutil\npkgutil.resolve_name('lib.state:restore')",
        "plugin('lib.state:patch')",
        "apply_patch",
    ],
)
def test_a_module_passed_to_a_loader_or_patch_can_be_replaced(call: str) -> None:
    files = _package(versions._FILES)
    files["lib/state.py"] = _RESTORE
    files[versions._INDEX] += f"\n{call}(desktop, 'bundle_names', archive.bundle_names)\n"
    _declines(files, versions._QUERY)


@pytest.mark.parametrize(
    "call",
    [
        "from . import state\nstate.restore",
        "from . import state as other\nother.restore",
        "from .state import restore as update\nupdate",
        "from .state import restore\nrestore",
        "from pydoc import locate\nlocate('lib.state.restore')",
        "from pkgutil import resolve_name\nresolve_name('lib.state:restore')",
    ],
)
def test_an_entry_point_can_call_the_writer_before_the_generator(call: str) -> None:
    files = _package(versions._FILES)
    files["lib/state.py"] = _RESTORE
    files["lib/main.py"] = f"""from . import desktop, archive
{call}(desktop, 'bundle_names', archive.bundle_names)
from .index import local_bundles
names = list(local_bundles([]))
"""
    _declines(files, versions._QUERY)


@pytest.mark.parametrize(
    ("method", "call"), [("__init__", "Installer"), ("__call__", "Installer()")]
)
def test_implicit_calls_can_run_the_writer(method: str, call: str) -> None:
    files = _package(versions._FILES)
    files["lib/state.py"] = f"""from . import desktop, archive
class Installer:
    def {method}(self, obj, field, value):
        setattr(obj, field, value)
{call}(desktop, 'bundle_names', archive.bundle_names)
"""
    _declines(files, versions._QUERY)


def test_an_installed_writer_can_be_called_in_another_module() -> None:
    files = _package(versions._FILES)
    files["lib/state.py"] = _RESTORE + "def install(cls): cls.restore_state = restore\n"
    files["lib/main.py"] = """from . import desktop, archive, state
class Settings: pass
state.install(Settings)
Settings.restore_state(desktop, 'bundle_names', archive.bundle_names)
"""
    _declines(files, versions._QUERY)


@pytest.mark.parametrize(
    "sibling",
    [
        "setattr(obj, field, other)",
        "def patch(obj): setattr(obj, 'bundle_names', other)",
        "def patch(obj): obj = desktop; setattr(obj, field, other)",
        "def patch(obj): field = 'bundle_names'; setattr(obj, field, other)",
        "def patch(obj): obj.__dict__ = other",
        "def patch(obj): cache = obj.__dict__; cache['bundle_names'] = other",
        "def patch(obj): setattr(obj.__class__, field, other)",
        "def patch(): setattr(desktop, field, other)",
        _RESTORE + "desktop.bundle_names = other",
        _RESTORE + "from . import desktop\nrestore(desktop, 'bundle_names', other)",
        _RESTORE + "from . import desktop\nf = restore\nf(desktop, 'bundle_names', other)",
    ],
)
def test_a_concrete_or_nonlocal_write_still_blocks_the_qualified_call(sibling: str) -> None:
    files = _package(versions._FILES)
    files["lib/state.py"] = sibling + "\n"
    _declines(files, versions._QUERY)


def test_an_unimported_write_cannot_clear_a_method_or_bare_call() -> None:
    for files, query in ((results._FILES, results._QUERY), (forms._FORM, forms._REPEAT)):
        root = next(iter(files)).rpartition("/")[0]
        _declines({**_package(files), root + "/state.py": _RESTORE}, query)


@pytest.mark.parametrize(
    "path,statement",
    [
        ("lib/__init__.py", "desktop = other"),
        (versions._INDEX, "desktop = other"),
        (versions._INDEX, "local_bundles = other"),
        (versions._DESKTOP, "bundle_names = other"),
    ],
)
def test_a_rebound_name_still_blocks_the_qualified_call(path: str, statement: str) -> None:
    files = _package(versions._FILES)
    files["lib/state.py"] = _RESTORE
    files[path] += "\n" + statement + "\n"
    _declines(files, versions._QUERY)


@pytest.mark.parametrize(
    "write",
    [
        "rules.valid_sequence = lambda x: True",
        "vars(rules)['valid_sequence'] = lambda x: True",
        "rules.__dict__['valid_sequence'] = replacement",
        "key='valid_sequence'\nsetattr(rules, key, replacement)",
        "vars(rules).update(valid_sequence=replacement)",
    ],
)
def test_a_sibling_without_declarations_can_overwrite_the_import(write: str) -> None:
    files = {
        **checks._INPUT,
        "src/parcels/__init__.py": "from . import patch\n",
        "src/parcels/patch.py": f"from . import rules\n{write}\n",
    }
    _declines(files, checks._BATCH)


@pytest.mark.parametrize(
    "root",
    [
        "import sys\nsetattr(sys.modules[__name__], 'rules', replacement)\n",
        "def install():\n    global rules\n    rules = other\ninstall()\n",
    ],
)
def test_the_package_must_not_redirect_the_module(root: str) -> None:
    _declines({**checks._SETTINGS, "src/parcels/__init__.py": root}, checks._NAMED)


@pytest.mark.parametrize(
    "opening",
    [
        "def swap(cls): return object\n@swap\nclass Thumbnail:",
        "class Thumbnail(metaclass=Other):",
        "class Thumbnail:\n    def __init__(self):\n        key = 'show'\n        setattr(self, key, other)",
    ],
)
def test_the_class_and_method_must_still_be_available(opening: str) -> None:
    files = _package(results._FILES)
    files[results._RENDER] = files[results._RENDER].replace("class Thumbnail:", opening)
    _declines(files, results._QUERY)


@pytest.mark.parametrize(
    "files,query",
    [
        ({"lib/a.py": "def foo(): return 1\n", "lib/b.py": "def bar(): return 2\n"}, roles._TOTAL),
        (
            {"lib/a.py": "def foo(): return 1\n", "lib/b.py": "def bar(): return 2\n"},
            roles._REPLACE,
        ),
        ({**forms._FORM, "parcel/duplicate.py": forms._FORM[forms._VALUES]}, forms._REPEAT),
        ({**results._FILES, "lib/duplicate.py": results._FILES[results._SCALE]}, results._QUERY),
        (
            {**generators._FILES, "lib/duplicate.py": generators._FILES[generators._HELPER]},
            generators._QUERY,
        ),
    ],
)
def test_an_impossible_result_never_needs_a_read(files: dict[str, str], query: str) -> None:
    catalog = _catalog(_package(files))
    read = Mock(side_effect=AssertionError)
    lazy = catalog.defer_sources(read, expected_commit=_REV)
    assert lazy and not lazy.shortlist(query, expected_commit=_REV)
    read.assert_not_called()


@pytest.mark.parametrize(
    "write",
    [
        "object.__setattr__(self, key, other)",
        "self.__setattr__(key, other)",
        "self.__dict__.update({key: other})",
        "vars(self).update(show=other)",
        "self.__dict__[key] = other",
        "self.__dict__ = {key: other}",
        "self.__dict__ |= {key: other}",
        "dict.update(vars(self), {key: other})",
        "object.__setattr__(self, '__dict__', {key: other})",
        "setattr(self.__class__, key, other)",
        "self.__class__ = other",
        "attrs = self.__dict__; attrs[key] = other",
        "attrs: dict = vars(self); attrs.update({key: other})",
        "(attrs := vars(self)).update({key: other})",
    ],
)
def test_constructor_writes_can_hide_the_invoked_operation(write: str) -> None:
    files = _package(results._FILES)
    files[results._RENDER] = files[results._RENDER].replace(
        "class Thumbnail:",
        f"class Thumbnail:\n    def __init__(self):\n        key = 'show'\n        {write}",
    )
    _declines(files, results._QUERY)


@pytest.mark.parametrize(
    ("path", "name"), [(calls._FILES[0], "deliver"), (calls._FILES[1], "read_trace")]
)
def test_a_decorator_can_replace_the_caller_or_helper(path: str, name: str) -> None:
    files = _package(calls._CONFIG)
    replacement = "def replace(fn): return lambda *a, **kw: 1\n@replace\n"
    files[path] = files[path].replace(f"def {name}(", replacement + f"def {name}(")
    _declines(files, calls._SETTING)


def test_an_enclosing_function_cannot_stand_in_for_a_class() -> None:
    files = _package(
        {
            "lib/a.py": "def outer():\n    def inner():\n        return 1\n",
            "lib/b.py": "def total_items(): return 1\n",
        }
    )
    catalog = _catalog(files, "nested")
    read = Mock(side_effect=AssertionError)
    lazy = catalog.defer_sources(read, expected_commit=_REV)
    assert lazy
    for query in (roles._REPLACE, roles._TOTAL):
        assert not lazy.shortlist(query, expected_commit=_REV)
    read.assert_not_called()


@pytest.mark.parametrize(
    "files,query",
    [
        (
            {
                "lib/a.py": "def read(): return 1\n",
                "lib/b.py": "def detect_text_encoding(raw): return raw\n",
            },
            results._READ,
        ),
        (
            {
                **versions._FILES,
                versions._INDEX: "class Index:\n    def local_bundles(self, variants): return variants\n",
            },
            versions._QUERY,
        ),
    ],
)
def test_an_operation_in_the_wrong_scope_cannot_trigger_a_checkout_read(
    files: dict[str, str], query: str
) -> None:
    catalog = _catalog(_package(files))
    read = Mock(side_effect=AssertionError)
    lazy = catalog.defer_sources(read, expected_commit=_REV)
    assert lazy and not lazy.shortlist(query, expected_commit=_REV)
    read.assert_not_called()


def test_inherited_constructor_can_hide_a_calling_method() -> None:
    files = _package(results._FILES)
    classes = """class Base:
    def __init__(self):
        key = 'show'
        setattr(self, key, other)

class Intermediate(Base):
    pass

class Thumbnail(Intermediate):"""
    files[results._RENDER] = files[results._RENDER].replace("class Thumbnail:", classes)
    _declines(files, results._QUERY)


@pytest.mark.parametrize(
    "binding",
    [
        "from .base import Base as Parent",
        "from .base import Base\nParent = Base",
        "from .base import Base as Original\nParent: type = Original",
        "from . import base\nParent = base.Base",
        "try:\n    from .base import Base as Parent\nexcept ImportError:\n    Parent = object",
        "if enabled:\n    from .base import Base as Parent\nelse:\n    Parent = fallback",
        "from .base import Base\nParent = Base if enabled else object",
    ],
)
def test_an_alias_cannot_hide_an_inherited_write(binding: str) -> None:
    files = _package(results._FILES)
    files["lib/base.py"] = """class Base:
    def __init__(self):
        key = 'show'
        setattr(self, key, other)
"""
    files[results._RENDER] = files[results._RENDER].replace(
        "class Thumbnail:", binding + "\nclass Thumbnail(Parent):"
    )
    _declines(files, results._QUERY)


@pytest.mark.parametrize(
    "declaration", ["@replace\nclass Parent:", "class Parent(metaclass=Meta):"]
)
def test_an_indirect_base_can_change_the_method_during_class_creation(declaration: str) -> None:
    files = _package(results._FILES)
    files["shared/base.py"] = declaration + "\n    pass\n"
    files[results._RENDER] = files[results._RENDER].replace(
        "class Thumbnail:", "from shared.base import Parent as Alias\nclass Thumbnail(Alias):"
    )
    _declines(files, results._QUERY)


@pytest.mark.parametrize("first", ["self, /", "instance, /", "instance"])
def test_a_base_may_use_a_different_name_for_the_instance(first: str) -> None:
    files = _package(results._FILES)
    files["shared/base.py"] = (
        f"class Base:\n    def __init__({first}, **fields):\n        {first.split(',')[0]}.__dict__.update(fields)\n"
    )
    files[results._RENDER] = files[results._RENDER].replace(
        "class Thumbnail:", "from shared.base import Base\nclass Thumbnail(Base):"
    )
    _declines(files, results._QUERY)


def test_a_nested_base_can_select_a_metaclass() -> None:
    files = _package(results._FILES)
    files[results._RENDER] = files[results._RENDER].replace(
        "class Thumbnail:",
        "class Traits:\n    class Parent(metaclass=Meta): pass\nclass Thumbnail(Traits.Parent):",
    )
    _declines(files, results._QUERY)


@pytest.mark.parametrize(
    "initializer",
    [
        "    @trace\n    def __init__(self):\n        key = 'show'\n        setattr(self, key, None)",
        "    def __init__(self):\n        alias = self\n        alias.show = None",
        "    def __init__(*args):\n        args[0].show = None",
    ],
)
def test_unknown_receiver_writes_in_a_base_package_can_hide_a_method(initializer: str) -> None:
    files = _package(results._FILES)
    files["shared/base.py"] = "def trace(fn): return fn\nclass Base:\n" + initializer + "\n"
    files[results._RENDER] = files[results._RENDER].replace(
        "class Thumbnail:", "from shared.base import Base\nclass Thumbnail(Base):"
    )
    _declines(files, results._QUERY)


@pytest.mark.parametrize(
    "caller,helper,query",
    [
        ("__init__", "parse", components._QUERY),
        ("bind", "convert", checks._NAMED),
        ("read", "get_batched_read", checks._BATCH),
        ("open", "unrelated", generators._QUERY),
    ],
)
def test_missing_operations_or_helpers_are_rejected_before_pairing(
    caller: str, helper: str, query: str
) -> None:
    files = {
        "lib/forms.py": "".join(
            f"class Form{i}:\n    def {caller}(self): pass\n" for i in range(10)
        ),
        "lib/helpers.py": "".join(f"def {helper}_{i}(): pass\n" for i in range(10)),
    }
    catalog = _catalog(_package(files))
    read = Mock(side_effect=AssertionError)
    lazy = catalog.defer_sources(read, expected_commit=_REV)
    assert lazy
    with patch("loom.file_local_calls.Link", side_effect=AssertionError):
        assert not lazy.shortlist(query, expected_commit=_REV)
    read.assert_not_called()


def test_reading_module_locals_is_not_an_instance_write() -> None:
    files = _package(results._FILES)
    files["lib/__init__.py"] = "names = locals()\n"
    catalog = _catalog(files)
    eager = catalog.with_sources(files, expected_commit=_REV)
    assert eager and eager.shortlist(results._QUERY, expected_commit=_REV) == results._PAIR
