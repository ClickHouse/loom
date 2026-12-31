"""The word edge a quote of a citation check and a mask of a field class both read.

A place in a text is inside a word when a word character stands on both sides of it. A
word character is a letter, a digit or an underscore, except a character of a script
written without spaces between words: Thai and Lao, Myanmar, Khmer, hiragana, katakana
with its half-width letters, and Han ideographs. A character of such a script is a word
by itself, so no place beside one is inside a word.

A place is inside a word as written when a word character or a combining mark stands on
both sides of it. A combining mark is a character of the general category Mn or Mc, an
accent or a vowel sign written after its letter, that is of no script written without
spaces between words and is not drawn as nothing (`server.core.invisible_chars`: a
variation selector, a grapheme joiner); an enclosing mark, a joiner and any other format
character are no such mark. The word edge a spelling or a quote is found by reads no
mark; a mask widens a range it replaces over the word as written. Pure: no I/O.
"""

from __future__ import annotations

import functools
import re
import unicodedata
from typing import Final

from server.core.invisible_chars import INVISIBLE

# The scripts written without spaces between words, as code point ranges: Thai and Lao,
# Myanmar, Khmer, hiragana and katakana, Han ideographs. The half-width katakana letters
# (U+FF66 to U+FF9F) are listed for a text that is not compared: a compared text holds
# none, as its form folds them to katakana.
_RANGES: Final = (
    r"\U00000e00-\U00000eff\U00001000-\U0000109f\U00001780-\U000017ff"
    r"\U00003040-\U000030ff\U000031f0-\U000031ff\U00003400-\U00004dbf"
    r"\U00004e00-\U00009fff\U0000a9e0-\U0000a9ff\U0000aa60-\U0000aa7f"
    r"\U0000f900-\U0000faff\U0000ff66-\U0000ff9f\U00020000-\U0003ffff"
)
# One word character, as the text of a pattern.
WORD: Final = rf"[^\W{_RANGES}]"
# Matches at a place that is inside a word.
INSIDE_A_WORD: Final = re.compile(rf"(?<={WORD})(?={WORD})")
# One character of such a script.
UNSPACED: Final = re.compile(f"[{_RANGES}]")
# One mark written on a Han ideograph, the four tone marks (U+302A to U+302D) and the two
# reading marks (U+16FF0, U+16FF1): marks of such a script that stand outside its ranges.
_IDEOGRAPH_MARKS: Final = re.compile("[\u302a-\u302d\U00016ff0\U00016ff1]")


@functools.cache
def inside_a_written_word() -> re.Pattern[str]:
    """Matches at a place that is inside a word as written: a word character or a
    combining mark stands on each side of it. The marks are read from the running
    interpreter's Unicode data, in planes 0 and 1, which hold them all (a test checks
    that against the whole range), and the pattern is compiled once a process, by the
    first text that needs it."""
    runs: list[list[int]] = []
    for point in range(0x20000):
        char = chr(point)
        if (
            unicodedata.category(char) in ("Mn", "Mc")
            and not UNSPACED.match(char)
            and not _IDEOGRAPH_MARKS.match(char)
            and not INVISIBLE.match(char)
        ):
            if runs and runs[-1][1] == point - 1:
                runs[-1][1] = point
            else:
                runs.append([point, point])
    marks = "".join(rf"\U{low:08x}-\U{high:08x}" for low, high in runs)
    written = rf"(?:{WORD}|[{marks}])"
    return re.compile(rf"(?<={written})(?={written})")
