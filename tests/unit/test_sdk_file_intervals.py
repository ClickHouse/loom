"""Link a named check to the two limits for the requested variant."""

from __future__ import annotations

from unittest.mock import Mock

import pytest

from tests.unit.test_sdk_file_handoffs import _REV, _catalog

_PATH = "lib/editions.py"
_QUERY = "Which check in list_editions restricts support for Copper to versions 4.6 and 4.7?"
_SOURCE = """\
def list_editions(release, variant):
    if variant == 'tin':
        if release < (4, 6):
            return []
    elif variant == 'copper':
        if release > (4, 7) or release < (4, 6):
            return []
    return [variant]
"""


def _check(
    expected=(), *, question=_QUERY, text=_SOURCE, rival="def prepare(): pass\n", reads=None
):
    files = {_PATH: text, "lib/extra.py": rival}
    catalog = _catalog(files, links=())
    assert not catalog.shortlist(question, expected_commit=_REV)
    read = Mock(return_value=files)
    for client in (
        catalog.with_sources(files, expected_commit=_REV),
        catalog.defer_sources(read, expected_commit=_REV),
    ):
        assert client
        assert not client.shortlist(question, expected_commit="b" * 40)
        assert client.shortlist(question, expected_commit=_REV) == expected
    if reads is not None:
        assert read.call_count == reads


def test_both_tuple_limits_guard_the_same_variant():
    _check((_PATH,), reads=1)
    _check(
        (_PATH,),
        text=_SOURCE.replace(
            "release > (4, 7) or release < (4, 6)", "release < (4, 6) or release > (4, 7)"
        ),
    )
    question = "What condition in edge_formats limits 32-bit DataBus to EdgeOS 4.6 through 4.7?"
    text = _SOURCE.replace("list_editions", "edge_formats").replace("copper", "db32")
    _check((_PATH,), text=text, question=question)
    for a, b in (("32-bit", "64-bit"), ("EdgeOS", "OtherOS"), ("DataBus", "PacketBus")):
        _check(text=text, question=question.replace(a, b))


@pytest.mark.parametrize(
    "old,new",
    [
        ("'copper'", "'lead'"),
        ("'tin'", "'COPPER'"),
        ("== 'copper'", "!= 'copper'"),
        ("release >", "other >"),
        ("release >", "release >="),
        ("release <", "release <="),
        ("or release", "and release"),
        ("(4, 7)", "(4, 8)"),
        ("release > (4, 7) or ", ""),
        ("return []", "return [variant]"),
        ("def list_editions", "@decorate\ndef list_editions"),
        ("if variant", "release = other\n    if variant"),
        ("if variant", "return []\n    if variant"),
        ("elif variant == 'copper'", "elif variant == 'tin'"),
        ("if release >", "if disabled:\n            return []\n        if release >"),
    ],
)
def test_one_sided_conflicting_and_unreachable_checks_do_not_count(old, new):
    _check(text=_SOURCE.replace(old, new, 1 if old == "if variant" else -1))


@pytest.mark.parametrize(
    "old,new",
    [
        ("Copper", "Iron"),
        ("4.6", "4.5"),
        ("4.7", "4.8"),
        ("4.7", "4.6"),
        ("restricts", "extends"),
        ("check", "test"),
        ("list_editions", "read_editions"),
        ("4.6 and 4.7", "4.7 and 4.6"),
        ("4.7?", "4.7 and where is this called?"),
    ],
)
def test_identifier_role_variant_and_bounds_must_agree(old, new):
    _check(question=_QUERY.replace(old, new))


def test_duplicate_declarations_abstain():
    _check(rival=_SOURCE, reads=0)
    _check(text=_SOURCE + "\nlist_editions=other\n")


@pytest.mark.parametrize("code", ["DB2", "DB_X", "DB_"])
def test_an_architecture_code_keeps_its_digits_and_separators(code):
    question = _QUERY.replace("Copper", "32-bit " + code)
    target = code.lower() + "32"
    abbreviated = "".join(c for c in code if c.isupper()).lower() + "32"
    _check(question=question, text=_SOURCE.replace("tin", target).replace("copper", abbreviated))
    _check((_PATH,), question=question, text=_SOURCE.replace("copper", target))
