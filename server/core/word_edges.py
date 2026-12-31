"""The word edge a quote of a citation check and a mask of a field class both read.

A place in a text is inside a word when a word character stands on both sides of it. A
word character is a letter, a digit or an underscore, except a character of a script
written without spaces between words: Thai and Lao, Myanmar, Khmer, hiragana, katakana
with its half-width letters, and Han ideographs. A character of such a script is a word
by itself, so no place beside one is inside a word. Pure: no I/O.
"""

from __future__ import annotations

import re
from typing import Final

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
