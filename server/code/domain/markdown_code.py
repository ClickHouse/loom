"""Where Markdown text quotes code: a fenced block and an inline code span. GitHub links
no reference and renders no markup inside either."""

from __future__ import annotations

import re
from typing import Final

# a fenced block, ``` or ~~~, to the line that closes it with the same fence (an unclosed
# one runs to the end)
FENCED: Final = re.compile(r"^[ \t]*(```|~~~)[^\n]*\n.*?(?:^[ \t]*\1[^\n]*$|\Z)", re.M | re.S)
# a code span on one line
TICKED: Final = re.compile(r"`([^`\n]+)`")


def without_code(text: str, mark: str) -> str:
    """`text` with each fenced block, then each inline code span, replaced by `mark`."""
    return TICKED.sub(mark, FENCED.sub(mark, text))
