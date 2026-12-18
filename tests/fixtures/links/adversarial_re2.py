"""1 MiB inputs and backtracking-prone patterns for the reference rules' linear-time check.

Each input is exactly `SIZE` characters. The patterns are the classic catastrophic cases
of a backtracking engine; under RE2 each runs in time linear in the input.
"""

from __future__ import annotations

import functools

SIZE = 1 << 20

PATTERNS = (r"(a+)+$", r"(a|a)*b", r"(.*a){20}", r"(?:a?){30}a{30}")


def _repeat(unit: str) -> str:
    return (unit * (SIZE // len(unit) + 1))[:SIZE]


@functools.cache
def inputs() -> dict[str, str]:
    return {
        "one_letter": "a" * SIZE,
        "bare_numbers": _repeat("#1 "),
        "fences": _repeat("```\n"),
        "quoted_numbers": _repeat("> #1\n"),
        # Comments past the comment scan's bound, each opened beside an inline code span.
        "comments": _repeat("<!-- #1 --> `<!--` #2 "),
        # One line with no newline, dense with every default form: a window that looks
        # back for the line start must stop at its bound.
        "one_line": _repeat(
            "Fixes https://github.com/acme/widgets/issues/3 and acme/widgets#4 after "
            "acme/widgets@0123456789abcdef0123456789abcdef01234567 "
        ),
        "long_number": "closes " + "9" * (SIZE - 7),
        "open_groups": _repeat("(((("),
        # Two-, three- and four-byte characters, a combining mark and right-to-left text.
        "mixed_unicode": _repeat("Ünïcödé 漢字 🙂 café עברית Closes #12 ✓\n"),
    }
