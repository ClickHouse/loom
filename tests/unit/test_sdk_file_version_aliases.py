"""A version alias needs the map, both emitted forms and the exporting call."""

from __future__ import annotations

from unittest.mock import Mock

import pytest

from tests.unit.test_sdk_file_handoffs import _REV, _catalog, _check

_INDEX = "lib/index.py"
_DESKTOP = "lib/desktop.py"
_ARCHIVE = "lib/archive.py"
_FILES = {
    _INDEX: """from . import desktop, archive

def local_bundles(variants):
    yield from desktop.bundle_names(variants)
    yield from archive.bundle_names(variants)
""",
    _DESKTOP: """OLD_NAMES: dict = {
    Revision(4, 7): "blue9",
    Revision(3, 0): "blue5",
}

def bundle_names(variants):
    for variant in variants:
        level = Revision(major, minor)
        if available(variant, level):
            yield "blue_{}_{}_{}".format(*level, variant)
            if nickname := OLD_NAMES.get(level):
                yield f"{nickname}_{variant}"
""",
    _ARCHIVE: """def bundle_names(variants):
    for variant in variants:
        yield variant
""",
}
_LINKS = ((0, 0, 1, 0), (0, 0, 2, 0))
_REPORT = "Our release includes blue9 alongside blue_4_7. "
_ALIAS = "Where is the legacy alias emitted"
_COLLECT = "Where are the resulting names included in the local bundle sequence"
_QUERY = _REPORT + _ALIAS + ", and " + _COLLECT.lower() + "?"


@pytest.mark.parametrize(
    "query,reverse",
    [
        (_QUERY, False),
        (_QUERY.replace("legacy alias", "legacy Alias"), False),
        (_QUERY.replace("legacy alias", "LEGACY ALIAS"), False),
        (_QUERY.replace("blue9 alongside blue_4_7", "blue5 and blue_3_0"), False),
        (_REPORT + _COLLECT + " and " + _ALIAS.lower() + "?", True),
        (
            _QUERY.replace("legacy alias emitted", "old alias yielded").replace(
                "included in", "added to"
            ),
            False,
        ),
    ],
)
def test_versioned_and_legacy_outputs_go_to_the_same_sequence(query: str, reverse: bool) -> None:
    paths = (_DESKTOP, _INDEX)
    _check(_FILES, query, paths[::-1] if reverse else paths, links=_LINKS)


@pytest.mark.parametrize(
    "file,old,new",
    [
        (_INDEX, "yield from desktop.", "yield desktop."),
        (_INDEX, "yield from desktop.", "yield from archive."),
        (_INDEX, "yield from desktop.", "return\n    yield from desktop."),
        (_INDEX, "desktop.bundle_names(variants)", "desktop.bundle_names(others)"),
        (_INDEX, "import desktop, archive", "import other, archive"),
        (_INDEX, "import desktop, archive", "import other as desktop, archive"),
        (
            _INDEX,
            "import desktop, archive",
            "import desktop, archive\ndesktop.bundle_names = other",
        ),
        (_INDEX, "local_bundles(variants)", "local_bundles(variants, desktop)"),
        (_INDEX, "def local_bundles", "@wrap\ndef local_bundles"),
        (_DESKTOP, "Revision(4, 7)", "Revision(4, 8)"),
        (
            _INDEX,
            "def local_bundles",
            "from .desktop import OLD_NAMES as legacy\nlegacy.clear()\ndef local_bundles",
        ),
        (
            _INDEX,
            "def local_bundles",
            "from .desktop import OLD_NAMES\nOLD_NAMES.clear()\ndef local_bundles",
        ),
        (_INDEX, "yield from desktop", "if True: return\n    yield from desktop"),
        (_DESKTOP, "for variant in variants:", "if True: return\n    for variant in variants:"),
        (
            _DESKTOP,
            "level = Revision",
            "if parked(variant):\n            continue\n        else:\n            break\n        level = Revision",
        ),
        (_DESKTOP, "Revision(major, minor)", "Revision(3,0)"),
        (_DESKTOP, "Revision(major, minor)", "Revision(4,0)"),
        (_DESKTOP, "Revision(major, minor)", "Revision(3,minor)"),
        (
            _INDEX,
            "def local_bundles",
            "same = desktop\nsame.bundle_names = archive.bundle_names\ndef local_bundles",
        ),
        (_INDEX, "def local_bundles", "desktop.OLD_NAMES = {}\ndef local_bundles"),
        (_INDEX, "yield from desktop", "desktop.OLD_NAMES.clear()\n    yield from desktop"),
        (_DESKTOP, "Revision(4, 7)", "Other(4, 7)"),
        (_DESKTOP, "Revision(3, 0)", "Revision(4, 7)"),
        (_DESKTOP, '"blue9"', '"blue7"'),
        (_DESKTOP, '"blue9"', r'"\ud800"'),
        (_DESKTOP, "available(variant, level)", "available(variant, invalid)"),
        (_DESKTOP, "def bundle_names", "@wrap\ndef bundle_names"),
        (_DESKTOP, "for variant in variants", "for variant in others"),
        (_DESKTOP, "format(*level, variant)", "format(*level, other)"),
        (_DESKTOP, "format(*level, variant)", "format(*unknown, variant)"),
        (_DESKTOP, "blue_{}", "green_{}"),
        (_DESKTOP, "OLD_NAMES.get(level)", "OTHER.get(level)"),
        (_DESKTOP, "OLD_NAMES.get(level)", "OLD_NAMES.get(other)"),
        (_DESKTOP, "if nickname :=", "if nickname !="),
        (_DESKTOP, "{nickname}_{variant}", "{other}_{variant}"),
        (_DESKTOP, "{nickname}_{variant}", "{nickname}_{name}"),
        (_DESKTOP, "{nickname}_{variant}", "{nickname}-{variant}"),
        (_DESKTOP, "yield f", "log = f"),
        (_DESKTOP, "for variant in variants", "OLD_NAMES = {}\n    for variant in variants"),
        (
            _DESKTOP,
            "def bundle_names",
            "from .desktop import OLD_NAMES as cached\ncached.clear()\ndef bundle_names",
        ),
        (
            _DESKTOP,
            "def bundle_names",
            "from . import desktop\ndesktop.OLD_NAMES.clear()\ndef bundle_names",
        ),
        (_DESKTOP, "def bundle_names", "OLD_NAMES = other\ndef bundle_names"),
        (_DESKTOP, "def bundle_names", "OLD_NAMES.clear()\ndef bundle_names"),
        (_DESKTOP, "def bundle_names", "OLD_NAMES[Revision(4,7)] = 'other'\ndef bundle_names"),
        (_DESKTOP, "def bundle_names", "Revision = version\nRevision = other\ndef bundle_names"),
    ],
)
def test_inconsistent_or_shadowed_evidence_stays_open(file: str, old: str, new: str) -> None:
    assert old in _FILES[file]
    _check({**_FILES, file: _FILES[file].replace(old, new)}, _QUERY, (), links=_LINKS)


@pytest.mark.parametrize(
    "old,new",
    [
        ("blue9", "blue5"),
        ("blue9", "Blue9"),
        ("blue_4_7", "blue_4_7 and blue5 alongside blue_3_0"),
        ("blue9", "pre-blue9"),
        ("blue_4_7", "blue_4_7-beta"),
        ("blue_4_7", "blue_4_8"),
        ("blue_4_7", "blue_04_7"),
        ("blue_4_7", "green_4_7"),
        ("includes", "never includes"),
        ("includes", "cannot emit"),
        ("includes", "can't emit"),
        ("includes", "fails to emit"),
        ("includes", "fails  to emit"),
        ("includes", "failed   to list"),
        ("includes", "omits"),
        ("includes", "excluded"),
        ("includes", "omitted"),
        ("includes", "lacked"),
        ("includes", "is missing"),
        ("includes", "is excluding"),
        ("includes", "is omitting"),
        ("includes", "excludes"),
        ("includes", "in another module includes"),
        ("Our release", "Find the builder and our release"),
        ("local bundle", "remote bundle"),
        ("local bundle", "local event"),
        ("names", "entries"),
        ("emitted", "deleted"),
        ("sequence?", "sequence and where is the registry?"),
    ],
)
def test_both_forms_and_the_collection_must_agree(old: str, new: str) -> None:
    assert old in _QUERY
    _check(_FILES, _QUERY.replace(old, new), (), links=_LINKS)


def test_the_link_must_identify_the_module_containing_the_alias() -> None:
    for links in ((), _LINKS[1:], ((1, 0, 0, 0),)):
        _check(_FILES, _QUERY, (), links=links)
    _check({**_FILES, _ARCHIVE: _FILES[_DESKTOP]}, _QUERY, (), links=_LINKS)
    _check({**_FILES, "lib/__init__.py": "desktop = other\n"}, _QUERY, (), links=_LINKS)


def test_no_modules_are_read_when_the_requested_sequence_has_no_candidate() -> None:
    cat = _catalog(_FILES, _LINKS)
    reader = Mock(side_effect=AssertionError)
    lazy = cat.defer_sources(reader, expected_commit=_REV)
    assert lazy
    assert not lazy.shortlist(_QUERY.replace("local bundle", "remote bundle"), expected_commit=_REV)
    reader.assert_not_called()


def test_only_the_linked_generator_can_support_the_report() -> None:
    files = {**_FILES, _ARCHIVE: _FILES[_DESKTOP].replace("blue", "red")}
    _check(files, _QUERY, (_DESKTOP, _INDEX), links=_LINKS)
    _check(files, _QUERY.replace("blue", "red"), (_ARCHIVE, _INDEX), links=_LINKS)
    _check(files, _QUERY.replace("blue9", "red9"), (), links=_LINKS)


@pytest.mark.parametrize("which", [_DESKTOP, _INDEX])
def test_stale_ranges_cannot_validate_an_emission(which: str) -> None:
    cat = _catalog(_FILES, _LINKS)
    changed = {**_FILES, which: "\n" + _FILES[which].removesuffix("\n")}
    local = cat.with_sources(changed, expected_commit=_REV)
    assert local and not local.shortlist(_QUERY, expected_commit=_REV)


def test_a_fixed_version_can_only_emit_its_own_alias() -> None:
    files = {
        **_FILES,
        _DESKTOP: _FILES[_DESKTOP].replace("Revision(major, minor)", "Revision(3,0)"),
    }
    _check(
        files,
        _QUERY.replace("blue9 alongside blue_4_7", "blue5 alongside blue_3_0"),
        (_DESKTOP, _INDEX),
        links=_LINKS,
    )


def test_two_callers_share_the_table_without_sharing_their_names() -> None:
    from unittest.mock import patch

    from loom import file_version_aliases

    files = {**_FILES, "lib/elsewhere.py": _FILES[_INDEX].replace("local_bundles", "old_bundles")}
    cat = _catalog(files, (*_LINKS, (3, 0, 1, 0)))
    with patch.object(file_version_aliases, "table", wraps=file_version_aliases.table) as build:
        local = cat.with_sources(files, expected_commit=_REV)
        assert local
        assert local.shortlist(_QUERY, expected_commit=_REV) == (_DESKTOP, _INDEX)
        assert local.shortlist(
            _QUERY.replace("local bundle", "old bundle"), expected_commit=_REV
        ) == (_DESKTOP, "lib/elsewhere.py")
    assert build.call_count == 2  # One table check per linked generator.


@pytest.mark.parametrize(
    "arguments",
    ["major, major", "info.level, info.level", "info.version.major, info.version.major"],
)
def test_repeated_components_can_only_emit_equal_numbers(arguments: str) -> None:
    source = _FILES[_DESKTOP].replace("Revision(major, minor)", f"Revision({arguments})")
    _check({**_FILES, _DESKTOP: source}, _QUERY, (), links=_LINKS)
    _check(
        {**_FILES, _DESKTOP: source.replace("Revision(4, 7)", "Revision(4, 4)")},
        _QUERY.replace("blue_4_7", "blue_4_4"),
        (_DESKTOP, _INDEX),
        links=_LINKS,
    )


@pytest.mark.parametrize(
    "arguments, matches",
    [
        ("info.version.major, info.version.minor", True),
        ("left.rev.number, right.rev.number", True),
        ("get_rev().number, get_rev().number", False),
        ("info[0].level, info[1].level", False),
    ],
)
def test_a_dotted_version_field_has_a_named_root(arguments: str, matches: bool) -> None:
    source = _FILES[_DESKTOP].replace("Revision(major, minor)", f"Revision({arguments})")
    _check(
        {**_FILES, _DESKTOP: source}, _QUERY, (_DESKTOP, _INDEX) if matches else (), links=_LINKS
    )


_ACTIVE = "Where does the generator emit the old alias"
_OUTPUT = "Where do the resulting names get added to the list of local bundles"
_OBSERVED = "For one variant our listing shows both blue9 and blue_4_7. "
_ACTIVE_QUERY = _OBSERVED + _ACTIVE + ", and " + _OUTPUT.lower() + "?"


@pytest.mark.parametrize(
    "alias,collection,report",
    [
        (_ACTIVE, _OUTPUT, _OBSERVED),
        (_ACTIVE.replace("the generator emit", "the code generate"), _COLLECT, _REPORT),
        (_ALIAS, _OUTPUT.replace("list", "stream"), "For each target, " + _REPORT),
        (
            _ACTIVE.replace("generator emit", "helper yield"),
            _OUTPUT.replace("get added to", "get included in"),
            _REPORT,
        ),
    ],
)
@pytest.mark.parametrize("reverse", [True, False])
def test_collection_can_be_named_before_its_items(
    alias: str, collection: str, report: str, reverse: bool
) -> None:
    first, second = (collection, alias) if reverse else (alias, collection)
    query = report + first + " and " + second.lower() + "?"
    paths = (_DESKTOP, _INDEX)
    _check(_FILES, query, paths[::-1] if reverse else paths, links=_LINKS)


@pytest.mark.parametrize(
    "wrong",
    [
        ("one variant", "one module"),
        ("shows both", "lacks both"),
        ("blue9", "blue5"),
        ("old alias", "alias and its mapping"),
        ("emit", "drop"),
        ("names", "items"),
        ("get added to", "get removed from"),
        ("local bundles", "local objects"),
        ("local bundles", "remote bundles"),
        ("local bundles", "local bundle"),
        ("list of", "filter for"),
    ],
)
def test_another_request_or_collection_is_not_a_version_handoff(wrong: tuple[str, str]) -> None:
    _check(_FILES, _ACTIVE_QUERY.replace(*wrong), (), links=_LINKS)


def test_active_question_needs_the_same_source_proof() -> None:
    _check(_FILES, _ACTIVE_QUERY, (), links=_LINKS[1:])
    _check(
        {**_FILES, _INDEX: _FILES[_INDEX].replace("yield from", "yield")},
        _ACTIVE_QUERY,
        (),
        links=_LINKS,
    )
