"""Invalid code-shaped regexes give callers a concrete syntax correction, and a caller's
pattern is kept only where its caller keeps it."""

from typing import Any

import pytest
import re2

from server.core.caller_regex import PatternTooLargeError, compile_caller_regex
from server.core.errors import ValidationError


@pytest.mark.parametrize(
    "pattern",
    [
        "reversed(request.blueprints)|chain(request.blueprints|request.blueprints",
        "reversed(request.blueprints)|chain([None], reversed",
    ],
)
def test_unescaped_code_punctuation_explains_recovery(pattern: str) -> None:
    with pytest.raises(ValidationError) as error:
        compile_caller_regex(pattern)
    detail = error.value.to_detail()
    assert detail["code"] == "VALIDATION_FAILED"
    assert "not a valid RE2" in detail["message"]
    assert r"\( matches a literal opening parenthesis" in detail["message"]
    assert "no backreferences or lookaround" in detail["message"]


def test_escaped_code_alternatives_keep_regex_semantics() -> None:
    pattern = compile_caller_regex(r"reversed\(request\.blueprints\)|chain\(\[None\], reversed")
    assert pattern.search("for bp in reversed(request.blueprints):")
    assert pattern.search("for bp in chain([None], reversed(request.blueprints)):")
    assert not pattern.search("for bp in request.blueprints:")


@pytest.mark.parametrize(
    ("pattern", "reason", "position", "refused"),
    [
        ("(?<=a)b", "invalid perl operator: (?<=", 0, "(?<="),
        ("a)", "unexpected ): a)", 0, "a)"),
        (r"x(a)\1", r"invalid escape sequence: \1", 4, r"\1"),
    ],
)
def test_a_refusal_names_the_fragment_and_its_position(
    pattern: str, reason: str, position: int, refused: str
) -> None:
    with pytest.raises(ValidationError) as error:
        compile_caller_regex(pattern)
    detail = error.value.to_detail()
    assert (detail["position"], detail["refused"]) == (position, refused)
    assert detail["message"] == (
        f"pattern is not a valid RE2 regular expression ({reason}); escape literal punctuation "
        r"(for example, \( matches a literal opening parenthesis), or correct the regex "
        "syntax; RE2 has no backreferences or lookaround"
    )


def test_a_refusal_without_a_fragment_names_no_position() -> None:
    with pytest.raises(PatternTooLargeError) as error:
        compile_caller_regex(r"\pL{1000}", max_mem=1 << 16)
    detail = error.value.to_detail()
    assert detail["code"] == "VALIDATION_FAILED"
    assert "(pattern too large - compile failed)" in detail["message"]
    assert "position" not in detail and "refused" not in detail


def test_a_pattern_quoting_the_memory_bounds_words_is_no_memory_refusal() -> None:
    with pytest.raises(ValidationError) as error:
        compile_caller_regex("(pattern too large - compile failed")
    assert type(error.value) is ValidationError
    assert error.value.extra == {"refused": "(pattern too large - compile failed", "position": 0}


def test_a_lone_surrogate_is_refused_at_its_position_and_never_quoted() -> None:
    # JSON can carry one, RE2's UTF-8 cannot hold it, and a 422 that quoted it could not
    # be encoded either.
    with pytest.raises(ValidationError) as error:
        compile_caller_regex("ab\ud800c")
    assert type(error.value) is ValidationError
    assert error.value.extra == {"position": 2}
    assert error.value.message == (
        "pattern holds a lone surrogate (half of a UTF-16 pair, which UTF-8 cannot encode)"
    )


def _kept_by_the_regex_module() -> int:
    """The patterns `re2.compile` holds for the process (its last 128)."""
    return int(re2._Regexp._make.cache_info().currsize)


@pytest.mark.parametrize(
    "options",
    [
        {},
        {"case_sensitive": False},
        {"dot_nl": True},
        {"match_only": True},
        {"max_mem": 1 << 20},
    ],
)
def test_a_compiled_pattern_stays_out_of_the_regex_modules_cache(options: dict[str, Any]) -> None:
    # Pins the internals of the `re2` package the helper relies on: `re2.compile` keeps a
    # pattern in the cache of `_Regexp._make`, and `_Regexp(...)` builds one outside it.
    re2.purge()
    re2.compile("kept-by-the-module")
    assert _kept_by_the_regex_module() == 1
    pattern = compile_caller_regex("tenant-[a-z]+", **options)
    assert pattern.search("the tenant-acme rows")
    assert _kept_by_the_regex_module() == 1


def test_a_refused_pattern_stays_out_of_the_regex_modules_cache() -> None:
    # Pins a property the helper relies on, not one it adds: the module's cache keeps no
    # call that raised, `re2.compile`'s included.
    re2.purge()
    for refused in ("a)", r"x(a)\1", "ab\ud800c"):
        with pytest.raises(ValidationError):
            compile_caller_regex(refused)
    with pytest.raises(PatternTooLargeError):
        compile_caller_regex(r"\pL{10}", max_mem=1 << 16)
    with pytest.raises(re2.error):
        re2.compile("a)")
    assert _kept_by_the_regex_module() == 0


def test_each_option_reaches_the_compiled_pattern() -> None:
    plain = compile_caller_regex("(a).(B)")
    assert plain.pattern == "(a).(B)" and plain.groups == 2
    assert plain.search("xa-By").groups() == ("a", "B")
    assert plain.fullmatch("a-B") and not plain.fullmatch("xa-B")
    assert [m.span() for m in plain.finditer("a-B a+B")] == [(0, 3), (4, 7)]
    assert not plain.search("a-b") and not plain.search("a\nB")
    reported = plain.options
    assert reported.case_sensitive and not reported.dot_nl and not reported.never_capture
    assert (reported.max_mem, reported.log_errors) == (8 << 20, False)

    assert compile_caller_regex("(a).(B)", case_sensitive=False).search("A-b")
    assert not compile_caller_regex("(a).(B)", case_sensitive=False).options.case_sensitive
    assert compile_caller_regex("(a).(B)", dot_nl=True).search("a\nB")
    assert compile_caller_regex("(a).(B)", dot_nl=True).options.dot_nl

    bare = compile_caller_regex("(a).(B)", match_only=True)
    assert bare.groups == 0 and bare.options.never_capture
    assert bare.search("xa-By").span() == (1, 4) and bare.search("xa-By").groups() == ()

    # RE2's default bound holds a program that 64 KiB does not.
    assert compile_caller_regex(r"\pL{10}").fullmatch("é" * 10)
    with pytest.raises(PatternTooLargeError):
        compile_caller_regex(r"\pL{10}", max_mem=1 << 16)
    assert compile_caller_regex(r"\pL{3}", max_mem=1 << 16).options.max_mem == 1 << 16
