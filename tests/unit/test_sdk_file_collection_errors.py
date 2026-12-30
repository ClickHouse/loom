"""A rejected number must leave the destination untouched and reach the formatter."""

from __future__ import annotations

import sys
from dataclasses import replace
from unittest.mock import Mock

import pytest
from loom import file_collection_errors
from loom.file_sources import SourceCatalog

from tests.unit.test_sdk_file_query_values import _REV, _catalog

_READ = """package mixer
import (
    "strings"
    "strconv"
)
type Levels struct {
    samples *[]uint8
}
func (b *Levels) Load(input string) error {
    tokens := strings.Split(input, ",")
    pending := make([]uint8, len(tokens))
    for index, token := range tokens {
        number, problem := strconv.ParseUint(token, 10, 8)
        if problem != nil {
            return &BadSample{key: token, reason: problem, message: "invalid digits"}
        }
        pending[index] = uint8(number)
    }
    *b.samples = pending
    return nil
}
"""
_RENDER = """package mixer
import (
    "fmt"
    "strconv"
)
type BadSample struct {
    key string
    reason error
    message string
}
func (e *BadSample) Error() string {
    detail := e.message
    if n, ok := e.reason.(*strconv.NumError); ok && n.Err == strconv.ErrRange {
        detail = "outside bounds"
    }
    return fmt.Sprintf("%s: %s", e.key, detail)
}
"""
_OBSERVATION = "My list of unsigned 8-bit levels stays unchanged after I enter 4,256. "
_UPDATE = "Where is the update deferred"
_ERROR = "how does the error distinguish overflow from invalid syntax"
_QUERY = _OBSERVATION + _UPDATE + ", and " + _ERROR + "?"
_PATHS = ("board.go", "reading.go")


def _check(
    query: str,
    expected: tuple[str, ...],
    reader: str = _READ,
    formatter: str = _RENDER,
    *,
    extra: str = "",
    stale: str = "",
) -> None:
    catalog, texts = _catalog(reader, formatter, extra=extra, old=stale, linked=False)
    local = catalog.with_sources(texts, expected_commit=_REV)
    assert local
    assert local.shortlist(query, expected_commit=_REV) == expected


@pytest.mark.parametrize(
    ("bits", "kind", "sample"),
    [(8, "unsigned", "4,256"), (16, "signed", "-8,32768"), (32, "signed", "4,0,-2147483649")],
)
def test_numeric_collection_in_both_loading_modes(bits: int, kind: str, sample: str) -> None:
    ty = ("u" if kind == "unsigned" else "") + f"int{bits}"
    reader = _READ.replace("uint8", ty).replace(", 10, 8)", f", 10, {bits})")
    if kind == "signed":
        reader = reader.replace("ParseUint", "ParseInt")
    query = _QUERY.replace("unsigned 8-bit", f"{kind} {bits}-bit").replace("4,256", sample)
    catalog, texts = _catalog(reader, _RENDER, linked=False)
    assert not catalog.shortlist(query, expected_commit=_REV)
    assert catalog.source_paths_for(query, expected_commit=_REV) == _PATHS
    for local in (
        catalog.with_sources(texts, expected_commit=_REV),
        catalog.defer_sources(lambda *_: texts, expected_commit=_REV),
    ):
        assert local
        assert not local.shortlist(query, expected_commit="b" * 40)
        assert local.shortlist(query, expected_commit=_REV) == _PATHS


def test_direct_conversion_and_error_first() -> None:
    reader = (
        _READ.replace("uint8", "int64")
        .replace(
            "number, problem := strconv.ParseUint(token, 10, 8)",
            "var problem error\n        pending[index], problem = strconv.ParseInt(token, 0, 64)",
        )
        .replace("        pending[index] = int64(number)\n", "")
    )
    query = (
        "An unchanged slice of signed 64-bit readings received 7,9223372036854775808. "
        "How do overflow and syntax errors differ? What prevents a partial update?"
    )
    _check(query, _PATHS[::-1], reader)


def _accumulator() -> str:
    return (
        _READ.replace("Levels", "Stations")
        .replace("samples *[]uint8", "samples *[]uint8\n    loaded bool")
        .replace("uint8", "uint16")
        .replace(
            "number, problem := strconv.ParseUint(token, 10, 8)",
            "token = strings.TrimSpace(token)\n        var problem error\n"
            "        var reading uint64\n        reading, problem = strconv.ParseUint(token, 0, 16)",
        )
        .replace("uint16(number)", "uint16(reading)")
        .replace(
            "*b.samples = pending",
            "if !b.loaded {\n        *b.samples = pending\n"
            "    } else {\n        *b.samples = append(*b.samples, pending...)\n    }\n"
            "    b.loaded = true",
        )
    )


_STATIONS = (
    "Our collection of unsigned 16-bit stations remains intact with 1,10,65536. "
    "Where are writes held back? Why do overflow and bad syntax produce different messages?"
)


def test_append_and_replace_both_wait_for_the_loop() -> None:
    render = _RENDER.replace("%s: %s", "%q %s").replace("BadSample", "BadSignal")
    _check(_STATIONS, _PATHS, _accumulator().replace("BadSample", "BadSignal"), render)


@pytest.mark.parametrize("qualifier", ["item", "element", "entry"])
def test_element_message_uses_the_exact_failing_token(qualifier: str) -> None:
    reader = _READ.replace("*[]uint8", "[]uint8").replace("*b.samples", "b.samples")
    query = _QUERY.replace("the error", f"the {qualifier} diagnostic")
    _check(query, _PATHS, reader)
    _check(query, (), reader.replace("key: token", "key: input"))


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("!b.loaded", "b.loaded"),
        ("append(*b.samples, pending...)", "append(*b.samples, 0)"),
        ("b.loaded = true", "b.loaded = false"),
        ("var reading uint64", "var reading int64"),
        ("TrimSpace(token)", "TrimSpace(input)"),
    ],
)
def test_unverified_publication(old: str, new: str) -> None:
    _check(_STATIONS, (), _accumulator().replace(old, new))


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("4,256", "0,255"),
        ("4,256", "256,4"),
        ("4,256", "4,-1"),
        ("4,256", "-4,256"),
        ("4,256", "4,２５６"),
        ("4,256", "4,,256"),
        ("4,256", "4,256,"),
        ("4,256", "4,0256"),
        ("4,256", "4,256,1"),
        ("4,256", "4,256 or 9"),
        ("4,256", "256"),
        ("unsigned", "signed"),
        ("8-bit", "16-bit"),
        ("list", "map"),
        ("unchanged", "partially changed"),
        ("stays unchanged", "fails to stay unchanged"),
        ("stays unchanged", "is overwritten and the log stays unchanged"),
        ("unchanged", "unchanged but the collection changed"),
        ("unsigned", "signed or unsigned"),
        ("update deferred", "update logged"),
        ("overflow", "an empty item"),
        ("invalid syntax", "a missing key"),
        ("update deferred", "update deferred and logged"),
        ("update deferred", "database update deferred"),
        ("the error", "the system error"),
        ("the error", "the list diagnostic"),
        ("distinguish", "fail to distinguish"),
        ("invalid syntax", "invalid syntax and log the input"),
        ("overflow", "overflow or disk failure"),
        ("Where", "In only one file, where"),
        ("Where", "Only in the tests, where"),
    ],
)
def test_require_the_numeric_observation_and_both_actions(old: str, new: str) -> None:
    _check(_QUERY.replace(old, new), ())


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ('"strconv"', 'strconv "example.com/strconv"'),
        ('"strings"', 'strings "strings"'),
        ("for index, token := range tokens", "for"),
        ("for index, token := range tokens", "for index, _ := range tokens"),
        ('input, ","', 'input, ";"'),
        ("len(tokens)", "len(input)"),
        ("range tokens", "range other"),
        ("ParseUint", "ParseInt"),
        ("token, 10", "other, 10"),
        ("10, 8", "10, 16"),
        ("problem != nil", "problem == nil"),
        ("reason: problem", "reason: unrelated"),
        ("key: token", "key: input"),
        ("key: token", "key: problem"),
        ("&BadSample", "&OtherSample"),
        ("uint8(number)", "uint8(index)"),
        ("for index", "*b.samples = pending\n    for index"),
        ("*b.samples = pending", "*b.samples = nil"),
        ("*[]uint8", "*[]int8"),
    ],
)
def test_reject_a_broken_conversion(old: str, new: str) -> None:
    _check(_QUERY, (), _READ.replace(old, new))


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ('"fmt"', 'fmt "example.com/fmt"'),
        ('"strconv"', 'n "strconv"'),
        ("*BadSample", "*Other"),
        ("*BadSample", "BadSample"),
        ("e.message", "e.key"),
        ("e.reason", "other.reason"),
        ("ErrRange", "ErrSyntax"),
        ("ok &&", "ok ||"),
        ("outside bounds", "invalid digits"),
        ("outside bounds", ""),
        ("e.key, detail", "e.key, e.message"),
    ],
)
def test_reject_a_broken_diagnostic(old: str, new: str) -> None:
    _check(_QUERY, (), formatter=_RENDER.replace(old, new))


@pytest.mark.parametrize("stale", ["Levels", "Load", "BadSample", "Error"])
def test_stale_spans(stale: str) -> None:
    _check(_QUERY, (), stale=stale)


def test_competing_producer_or_missing_parser(monkeypatch: pytest.MonkeyPatch) -> None:
    _check(_QUERY, (), extra=_READ.replace("Levels", "Volume"))
    monkeypatch.setitem(sys.modules, "tree_sitter_go", None)
    _check(_QUERY, ())


def test_an_unverified_competing_reader_still_counts() -> None:
    other = _READ.replace("Levels", "Volume").replace("Load(", "Install(")
    _check(_QUERY, (), extra=other, stale="Install")


def test_skip_unrelated_or_incomplete_catalogs(monkeypatch: pytest.MonkeyPatch) -> None:
    cat, texts = _catalog(_READ, _RENDER, linked=False)

    def unexpected(*args: object, **kwargs: object) -> None:
        pytest.fail("unrelated sources must not load a Go parser")

    monkeypatch.setattr(file_collection_errors, "go_loader", unexpected)
    assert not file_collection_errors.sites(replace(cat, path_prefix="sub/"), texts)
    assert not file_collection_errors.sites(replace(cat, extension=".py"), texts)
    assert not file_collection_errors.sites(cat, {"a.py": _READ, "b.py": _RENDER})
    assert not file_collection_errors.sites(cat, {"board.go": _READ})
    assert not file_collection_errors.sites(cat, dict(texts, **{"board.go": "package mixer"}))
    large = replace(cat._modules[0], size_bytes=256 * 1024)
    assert not file_collection_errors.sites(replace(cat, _modules=(large, cat._modules[1])), texts)


def test_recognized_overflow_never_guesses_a_pair(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(SourceCatalog, "_action_paths", Mock(side_effect=AssertionError))
    _check(_QUERY, _PATHS)
    _check(_QUERY, (), extra=_READ.replace("Levels", "Speakers"))
    _check(_QUERY, (), stale="Error")


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("uint8", "byte"),
        ('"strconv"', 'conv "strconv"'),
        ('"strings"', 's "strings"'),
        ("token, 10, 8", "token,10,8"),
        ("token, 10, 8", "token, 10, width"),
    ],
)
def test_renamed_or_unresolved_competitor(old: str, new: str) -> None:
    other = _READ.replace("Levels", "Volumes").replace(old, new)
    if old == '"strconv"':
        other = other.replace("strconv.ParseUint", "conv.ParseUint")
    if old == '"strings"':
        other = other.replace("strings.Split", "s.Split")
    if new.endswith("width"):
        other += "const width = 8\n"
    query = _QUERY.replace("levels", "volumes")
    catalog, texts = _catalog(_READ, _RENDER, extra=other, linked=False)
    assert file_collection_errors.sites(catalog, texts) == {"uint8": None}
    for local in (
        catalog.with_sources(texts, expected_commit=_REV),
        catalog.defer_sources(lambda *_: texts, expected_commit=_REV),
    ):
        assert local
        assert not local.shortlist(query, expected_commit=_REV)


def test_two_readers_in_one_file_can_report_different_errors() -> None:
    other = _READ[_READ.index("type Levels ") :].replace("Levels", "Volumes")
    other = other.replace("BadSample", "BadVolume").replace("token, 10, 8", "token,10,8")
    _check(
        _QUERY.replace("levels", "volumes"),
        (),
        _READ + other,
        extra=_RENDER.replace("BadSample", "BadVolume"),
    )


@pytest.mark.parametrize("error", [ValueError, OverflowError])
def test_optional_reader_parser_failure(
    monkeypatch: pytest.MonkeyPatch, error: type[Exception]
) -> None:
    monkeypatch.setattr(file_collection_errors, "go_loader", Mock(side_effect=error))
    _check(_QUERY, ())


@pytest.mark.parametrize("style", ["free", "split", "parse", "global", "wrapped", "both"])
def test_competing_conversions_without_a_direct_split_method(style: str) -> None:
    other = _READ.replace("Levels", "Volumes")
    if style == "free":
        other = other.replace(
            "func (b *Volumes) Load(input string)", "func LoadVolumes(b *Volumes, input string)"
        )
    elif style == "split":
        other = other.replace('strings.Split(input, ",")', "parts(input)")
        other += '\nfunc parts(input string) []string { return strings.Split(input, ",") }\n'
    elif style in ("wrapped", "both"):
        other = other.replace("strconv.ParseUint(token, 10, 8)", "parseNumber(token)")
        other += (
            "\nfunc parseNumber(s string) (uint64,error) { return strconv.ParseUint(s,10,8) }\n"
        )
        if style == "both":
            other = other.replace("uint8", "byte").replace(
                'strings.Split(input, ",")', "parts(input)"
            )
            other += '\nfunc parts(s string) []string { return strings.Split(s, ",") }\n'
    elif style == "parse":
        other = other.replace(
            "number, problem := strconv.ParseUint",
            "parse := strconv.ParseUint\n        number, problem := parse",
        )
    else:
        other = other.replace("strconv.ParseUint", "parse") + "\nvar parse = strconv.ParseUint\n"
    catalog, texts = _catalog(_READ, _RENDER, extra=other, linked=False)
    assert file_collection_errors.sites(catalog, texts) == {"uint8": None}
    for local in (
        catalog.with_sources(texts, expected_commit=_REV),
        catalog.defer_sources(lambda *_: texts, expected_commit=_REV),
    ):
        assert local
        for subject in ("volumes", "samples", "values"):
            assert not local.shortlist(_QUERY.replace("levels", subject), expected_commit=_REV)


def test_collection_name_belongs_to_another_file() -> None:
    other = "package mixer\ntype VolumeReader struct { data []byte }\n"
    _check(_QUERY.replace("levels", "volumes"), (), extra=other)
    _check(_QUERY, _PATHS, extra=other)


def test_pure_conversion_does_not_publish_a_list() -> None:
    other = """package mixer
import "strconv"
func Convert(s []string) []byte {
    result := make([]byte, len(s))
    for i, part := range s {
        value, err := strconv.ParseUint(part, 10, 8)
        if err != nil { return nil }
        result[i] = byte(value)
    }
    return result
}
"""
    _check(_QUERY, _PATHS, extra=other)
