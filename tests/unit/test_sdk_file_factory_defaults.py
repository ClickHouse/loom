"""A default must be chosen by a factory that tests the field it changes."""

from __future__ import annotations

from unittest.mock import Mock

import pytest

from tests.unit.test_sdk_file_handoffs import _REV, _catalog

_PATH = "store/archive.py"
_SOURCES = {
    _PATH: (
        "def create_archive(options):\n"
        "    archive = open_archive(options.name)\n"
        "    if options.compression and not archive.format:\n"
        "        archive.setFormat(Codec.ZIP)\n"
        "    return archive\n"
    ),
    "store/ui.py": (
        "def describe(archive, options):\n"
        "    if options.compression and not archive.format:\n"
        "        return 'ZIP'\n"
        "    return archive.format\n"
    ),
}
_QUERY = (
    "I enabled compression with a format already set. During archive creation, "
    "which condition decides whether the format gets changed to ZIP?"
)


@pytest.mark.parametrize(
    "effect",
    ["archive.setFormat(Codec.ZIP)", "archive.set_format(ZIP)", "archive.format = Codec.ZIP"],
)
def test_default_written_on_the_returned_receiver(effect: str) -> None:
    files = {**_SOURCES, _PATH: _SOURCES[_PATH].replace("archive.setFormat(Codec.ZIP)", effect)}
    catalog = _catalog(files, links=())
    reader = Mock(return_value=files)
    eager = catalog.with_sources(files, expected_commit=_REV)
    lazy = catalog.defer_sources(reader, expected_commit=_REV)
    assert lazy and eager
    assert not lazy.shortlist(_QUERY, expected_commit="f" * 40)
    reader.assert_not_called()
    for index in lazy, eager, lazy:
        assert index.shortlist(_QUERY, expected_commit=_REV) == (_PATH,)
    reader.assert_called_once_with(_REV, tuple(files))


def test_a_different_flag_and_output_name_use_the_same_check() -> None:
    files = {
        "storage/factory.py": (
            "def make_bucket(profile):\n"
            "    bucket = read_bucket()\n"
            "    if profile.backup and not bucket.region:\n"
            "        bucket.region = Zone.WEST\n"
            "    return bucket\n"
        )
    }
    query = (
        "A region is already set with backup enabled. When creating a bucket, "
        "what check determines if the current region is updated to WEST?"
    )
    local = _catalog(files, links=()).with_sources(files, expected_commit=_REV)
    assert local and local.shortlist(query, expected_commit=_REV) == tuple(files)


@pytest.mark.parametrize(
    "before,after",
    [
        ("def create_archive", "@decorate\ndef create_archive"),
        ("options.compression", "options.sparse"),
        ("options.compression", "not options.compression"),
        ("options.compression", "other.compression"),
        (" and ", " or "),
        ("not archive.format", "archive.format"),
        ("not archive.format", "not other.format"),
        ("not archive.format", "not archive.name"),
        ("archive.setFormat", "other.setFormat"),
        ("archive.setFormat", "archive.getFormat"),
        ("archive.setFormat", "archive.setLevel"),
        ("Codec.ZIP", "Codec.RAR"),
        ("Codec.ZIP", "Codec.ZIP if flag else Codec.RAR"),
        ("return archive", "return other"),
        ("return archive", "archive = other\n    return archive"),
        ("return archive", "archive.format = Codec.RAR\n    return archive"),
        ("return archive", "archive.setFormat(Codec.RAR)\n    return archive"),
        ("return archive", "setattr(archive, 'format', 'OTHER')\n    return archive"),
    ],
)
def test_condition_write_and_result_must_agree(before: str, after: str) -> None:
    files = {**_SOURCES, _PATH: _SOURCES[_PATH].replace(before, after)}
    local = _catalog(files, links=()).with_sources(files, expected_commit=_REV)
    assert local and not local.shortlist(_QUERY, expected_commit=_REV)


@pytest.mark.parametrize(
    "mode", ["wrong_flag", "negative", "second_request", "duplicate", "ambiguous"]
)
def test_an_unclear_report_or_factory_skips_the_deferred_reader(mode: str) -> None:
    files = dict(_SOURCES)
    query = _QUERY
    if mode == "second_request":
        query = "Where is the format set? " + query
    if mode == "wrong_flag":
        query = query.replace("enabled compression", "considered compression")
    if mode == "negative":
        query = query.replace("enabled compression", "never enabled compression")
    if mode in ("duplicate", "ambiguous"):
        files["store/other.py"] = files[_PATH].replace(
            "create_", "build_" if mode == "ambiguous" else "create_"
        )
    read = Mock(return_value=files)
    lazy = _catalog(files, links=()).defer_sources(read, expected_commit=_REV)
    assert lazy and not lazy.shortlist(query, expected_commit=_REV)
    read.assert_not_called()


@pytest.mark.parametrize(
    "report",
    [
        "I didn't enable compression",
        "I haven't enabled compression",
        "Find the tests. I enabled compression",
        "Show the docs. I enabled compression",
    ],
)
def test_a_negation_or_a_second_request_skips_the_checkout(report: str) -> None:
    query = _QUERY.replace("I enabled compression", report)
    reader = Mock(return_value=_SOURCES)
    catalog = _catalog(_SOURCES, links=())
    lazy = catalog.defer_sources(reader, expected_commit=_REV)
    eager = catalog.with_sources(_SOURCES, expected_commit=_REV)
    assert lazy and eager
    assert not eager.shortlist(query, expected_commit=_REV)
    assert not lazy.shortlist(query, expected_commit=_REV)
    reader.assert_not_called()


@pytest.mark.parametrize(
    "params,source,replacement",
    [
        ("options, ZIP", "Codec.ZIP", "ZIP"),
        ("options, Codec", "Codec.ZIP", "Codec.ZIP"),
        ("options", "options.name", "(yield options.name)"),
        ("options", "return archive", "archive.__delattr__('format')\n    return archive"),
        ("options", "return archive", "archive.__dict__['format'] = Codec.RAR\n    return archive"),
    ],
)
def test_a_parameter_or_a_later_update_cannot_supply_the_default(
    params: str, source: str, replacement: str
) -> None:
    files = {
        **_SOURCES,
        _PATH: _SOURCES[_PATH]
        .replace("archive(options):", f"archive({params}):")
        .replace(source, replacement),
    }
    local = _catalog(files, links=()).with_sources(files, expected_commit=_REV)
    assert local and not local.shortlist(_QUERY, expected_commit=_REV)


def test_the_same_factory_file_limit_applies_before_reading() -> None:
    files = dict(_SOURCES)
    for i in range(63):
        name = "box" + chr(97 + i // 26) + chr(97 + i % 26)
        files[f"store/{name}.py"] = f"def create_{name}(): pass\n"
    query = _QUERY.replace("I enabled", "I have enabled")
    active = _catalog(files, links=()).with_sources(files, expected_commit=_REV)
    assert active and active.shortlist(query, expected_commit=_REV) == (_PATH,)
    files["store/z.py"] = "def create_things(): pass\n"
    read = Mock(return_value=files)
    lazy = _catalog(files, links=()).defer_sources(read, expected_commit=_REV)
    assert lazy and not lazy.shortlist(query, expected_commit=_REV)
    read.assert_not_called()
