"""ascii_lower folds ASCII letters alone, as ClickHouse's and Postgres's "C" lower() do,
`lower_utf8` lowers as ClickHouse's `lowerUTF8` does, and `translation` gives what lowers
the first fold the rest of the way for one name lowered by the second."""

from __future__ import annotations

import sys
from collections.abc import Iterator
from functools import cache

from server.core.ascii_case import (
    DOTTED_I,
    KELVIN_SIGN,
    ascii_lower,
    lower_utf8,
    sigma_settled,
    translation,
)


def _code_points() -> Iterator[str]:
    return map(chr, range(sys.maxunicode + 1))


@cache
def _cased() -> tuple[str, ...]:
    """Every character `lower_utf8` changes, and the two sigmas it lowers `Σ` to."""
    return (*(c for c in _code_points() if lower_utf8(c) != c), "σ", "ς")


def test_ascii_letters_are_lowered_and_every_other_character_is_kept() -> None:
    assert ascii_lower("ÉCOLE Ab@Example.COM") == "École ab@example.com"
    assert ascii_lower("ΣΊΣΥΦΟΣ İ") == "ΣΊΣΥΦΟΣ İ"
    assert ascii_lower("") == ""


def _sigma(text: str) -> str:
    return text.replace("ς", "σ")


def _reads(text: str, name: str) -> bool:
    """Whether a Postgres statement built for `name` reads `text`: its fold under "C" is
    `name`, or with a translation the fold, its `İ` replaced by what `İ` lowers to and its
    characters of `source` by those of `target`, is the spelling. `translate` takes the
    first of a character `source` holds twice and `str.translate` the last, so `source`
    holds none twice."""
    lowered = translation(name)
    if lowered is None:
        return ascii_lower(text) == name
    source, target, spelling = lowered
    assert len(set(source)) == len(source) == len(target), name
    fold = ascii_lower(text).replace("\u0130", DOTTED_I)
    return fold.translate(str.maketrans(source, target)) == spelling


def test_a_translation_holds_the_capitals_that_lower_to_a_character_of_the_name() -> None:
    """`source` and `target` pair each capital beyond ASCII with the character of the name
    it lowers to, in the order of those characters, and a name with a sigma ends them with
    the sigma that ends a word as the one within it. A name no such capital lowers to has
    no translation, unless it holds what `İ` lowers to."""
    assert translation("kim") == (KELVIN_SIGN, "k", "kim")
    # The Kelvin sign is the one capital beyond ASCII that lowers into ASCII.
    assert [c for c in map(chr, range(128)) if translation(c) is not None] == ["k"]
    assert translation("\u00e5sa") == ("\u00c5\u212b", "\u00e5\u00e5", "\u00e5sa")
    assert translation("οδός") == ("ΔΟΣΌς", "δοσόσ", "οδόσ")
    assert translation("οδόσ") == translation("οδός")
    assert translation("i\u0307nce") == ("", "", "i\u0307nce")
    for name in ("", "lee", "ince", "王伟_1%\\@x.io"):
        assert translation(name) is None, name


def test_a_capital_python_keeps_is_lowered_as_lower_utf8_lowers_it() -> None:
    """`lower_utf8` lowers U+A7DC, which `str.lower` of Python 3.12 keeps, to U+019B, as
    ClickHouse's `lowerUTF8` does, and a name holding U+019B is translated from U+A7DC."""
    assert lower_utf8("\ua7dcEE") == lower_utf8("\u019bEe") == "\u019bee"
    assert translation("\u019bee") == ("\ua7dc", "\u019b", "\u019bee")


def test_a_sigma_beside_a_character_python_reads_otherwise_is_not_settled() -> None:
    """A text with no capital sigma, or with one and only characters this Python assigns
    and reads as newer Unicode data does, is settled: `lower_utf8` picks each sigma as
    `lowerUTF8` does. A capital sigma beside U+A7DC, which this Python does not assign, or
    in a text holding a recased character (U+0295, U+1171E) is not."""
    for text in ("", "\ua7dcee", "\u039f\u0394\u039f\u03a3", "a\u03a3 b", "\u0130\u03a3"):
        assert sigma_settled(text), ascii(text)
    for text in ("\ua7dc\u03a3", "a\u03a3 \ua7dc", "a\u03a3\u0295", "a\U0001171e\u03a3"):
        assert not sigma_settled(text), ascii(text)


def test_every_text_that_lowers_to_a_name_is_read_for_it() -> None:
    """Each text `lower_utf8` lowers to a name is read for that name: checked for every
    character with a lower case of its own between two letters, twice in a row and alone,
    and for `Σ` at the start, within and at the end of a word."""
    for c in _cased():
        for text in (f"a{c}b", c + c, c, f"K{c}\u00c9"):
            assert _reads(text, lower_utf8(text)), ascii(text)
    for text in ("ΣΊΣΥΦΟΣ", "ΟΔΌΣ", "ΜΈΣΑ", "Σ", "ΣΣ", "aΣ", "aΣ b", "a Σ", "ας", "σς", "İΣ"):
        assert _reads(text, lower_utf8(text)), ascii(text)
    kelvin = "\u212aemal.\u0130nce@x.io"
    assert kelvin.lower() == "kemal.i\u0307nce@x.io" and _reads(kelvin, kelvin.lower())


def test_a_text_is_read_for_a_name_only_when_it_lowers_to_the_name_or_its_other_sigma() -> None:
    """A text is read for a name exactly when it lowers to the name, or to the name with
    a sigma in its other form: checked for each character of a name replaced by every
    character with a lower case of its own, the Kelvin sign and `İ` among them, and by
    `%`, `_` and a backslash, which the statement compares as it does any other
    character: each is read only where the name holds it."""
    names = ("lee", "kim", "\u00e5sa", "\u01c6ak", "иван", "i\u0307nce", "ince", "οδός")
    names += ("σίσυφος", "\U00010428\U00010429", "é%b_c\\d@x.io", "\u019bee")
    for name in names:
        assert lower_utf8(name) == name
        for i in range(len(name)):
            for c in (*_cased(), "x", "%", "_", "\\"):
                text = name[:i] + c + name[i + 1 :]
                lowers = _sigma(lower_utf8(text)) == _sigma(name)
                assert _reads(text, name) == lowers, (ascii(name), ascii(text))
        upper = name.upper()
        assert _reads(upper, name) == (lower_utf8(upper) == name), ascii(name)
    assert _reads("οδόσ", "οδός") and "οδόσ".lower() != "οδός"


def test_a_name_in_lower_case_holds_no_capital() -> None:
    """What the translation rests on: `İ` is the one character `lower_utf8` turns into
    more than one, and a lowered character lowers to itself, so no character of a name in
    lower case is a capital a translation would change."""
    assert [c for c in _code_points() if len(lower_utf8(c)) != 1] == ["\u0130"]
    assert lower_utf8("\u0130") == DOTTED_I
    assert all(lower_utf8(lower_utf8(c)) == lower_utf8(c) for c in _code_points())
