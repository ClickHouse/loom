"""Where Markdown text quotes code: a fenced block and an inline code span. GitHub links
no reference and renders no markup inside either."""

from __future__ import annotations

import re
from typing import Final

# a fenced block, three or more ` or ~, to the line that opens with at least as many of
# the same (an unclosed one runs to the end). A backtick fence's info string holds no
# backtick: "```a``` b" is a code span. The runs are possessive: a run of `~` read back
# one at a time into the info string is quadratic in a line that never ends.
FENCED: Final = re.compile(
    r"^[ \t]*(?:(`{3,}+)[^`\n]*|(~{3,}+)[^\n]*)\n.*?(?:^[ \t]*(?:\1|\2)[^\n]*$|\Z)", re.M | re.S
)
# a code span on one line
TICKED: Final = re.compile(r"`([^`\n]+)`")
# What a fenced block or code span leaves in the text: not a space, which would join a
# word before the code to a word after it.
_CODE_MARK = "`"


def without_code(text: str) -> str:
    """`text` with each fenced block, then each inline code span, replaced by one backtick."""
    return TICKED.sub(_CODE_MARK, FENCED.sub(_CODE_MARK, text))
