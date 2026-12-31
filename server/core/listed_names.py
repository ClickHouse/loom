"""The names an answer may repeat.

An answer lists a name a caller chose whole or not at all: a name that is empty, is not
valid UTF-8 or is past the bound on listed names is written `NAME_NOT_SHOWN`, never cut
(`shown_name`, `quoted_name`). In a sentence the name stands between single quotes, with
each quote mark, backslash, control character, separator and character that renders as
nothing written as an escape. A refusal names the org and namespace a request sent as one
such name (`quoted_scope`), and lists several names together or not at all
(`quoted_names`). A log line, which no caller reads, lists the leading names of a list
within the same bound and counts the rest (`leading_names`). The transports bound the
argument names an answer lists with the same rule (`names_fit`), and write them in its
header one way (`header_names`). An error's place in a call's arguments ends at the
parent of a key that cannot be listed, and its message then says so (`shown_loc`,
`KEY_NOT_SHOWN`); a line that holds a place within a bound ends it the same way
(`line_place`).
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterable
from typing import Any
from urllib.parse import quote

from server.core.invisible_chars import backslash_escape_invisible

# The bytes of names an answer lists, a separator counted with each name. A response head
# then fits one 4,096-byte page for an answer that lists 2,046 bytes of unread names after
# 900 of the op's own unapplied fields: measured with the headers the app and the ASGI
# server set on every answer, the `Content-Encoding` and `Vary` of a compressed answer, and
# the transport's own at their largest (`tests/unit/test_argument_names_listed.py`).
_LISTED_WITH_SEPARATOR_BYTES = 2048


def bounded_json_string_size(value: str, budget: int) -> int | None:
    """The value's escaped JSON size, or None if it cannot be echoed."""
    if len(value) > budget:
        return None
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return None
    size = len(json.dumps(value, ensure_ascii=True))
    return size if size <= budget else None


# The ", " between echoed names, counted for each name.
_NAME_SEPARATOR_BYTES = 2

# The bytes of the longest list of names as it is written, one name alone included: the
# last name of a list writes no separator.
LISTED_BYTES = _LISTED_WITH_SEPARATOR_BYTES - _NAME_SEPARATOR_BYTES


def names_fit(names: Iterable[str]) -> bool:
    """Whether `names` can be listed: none is empty, each encodes as UTF-8, and together
    they stay within `_LISTED_WITH_SEPARATOR_BYTES`, a name counted as the longer of its
    escaped JSON form and its percent-encoded header form, with its separator. An empty
    name has no header form: a header of it alone is no header. It reads no name after the
    first that does not fit."""
    budget = _LISTED_WITH_SEPARATOR_BYTES
    for name in names:
        size = bounded_json_string_size(name, budget - _NAME_SEPARATOR_BYTES) if name else None
        if size is None:
            return False
        size = max(size, len(quote(name, safe="")))
        if size > budget - _NAME_SEPARATOR_BYTES:
            return False
        budget -= size + _NAME_SEPARATOR_BYTES
    return True


def header_names(names: Iterable[str]) -> str:
    """`names` as the `X-Loom-Ignored-Args` header lists them, on an op's answer and on
    the assistant route's alike: each once, in order, percent-encoded and joined with
    commas; "" for none."""
    return ",".join(quote(name, safe="") for name in dict.fromkeys(names))


# What an answer says where a name the caller chose cannot be listed.
NAME_NOT_SHOWN = "(name not shown)"


def shown_name(name: Any) -> str | None:
    """`name` when an answer may repeat it: a string that can be listed (`names_fit`),
    whole. None for any other value: a name is never cut."""
    return name if isinstance(name, str) and names_fit((name,)) else None


# What an error's message adds when its place stops at a key no answer can repeat.
KEY_NOT_SHOWN = " (at a key whose name is not shown)"
# What a line adds after an error's place when it ends the place before a segment it
# cannot hold whole: a key, a field name or a validator's label.
NAME_NOT_SHOWN_AT = " (at a name that is not shown)"
# The most characters an error's place takes, up to its last name, of a line of 200 that
# holds it with its message: a ledger row's error text, or a client's line for a refusal.
# An index never ends the place (`shown_loc`), so the indexes after the last name can take
# it past this bound.
LINE_PLACE_CHARS = 100  # not a setting: half the line, so the message follows the place
# What pydantic writes in an error's place for each byte of a lone surrogate in a key.
_REPLACEMENT_CHAR = "\ufffd"


def shown_loc[Segment](
    loc: Iterable[Segment], *, fits: Callable[[list[Segment]], bool] | None = None
) -> tuple[list[Segment], bool]:
    """`loc`, an error's place in a call's arguments, up to the first key an answer cannot
    repeat (`shown_name`), and whether it stopped there: such an error is placed at the
    key's parent, and its message ends with `KEY_NOT_SHOWN`. A key that holds U+FFFD stops
    the place too: the validation writes a key that is not valid UTF-8 with that
    character, so the place would name a key the caller never sent, and one the caller
    sent with it is not told apart. Each key is judged alone, so the error of a sibling key
    that can be listed still names it. A field name and a validator's label always pass
    both, so only a key the caller chose stops the place there. A line that holds the place
    within a bound passes `fits` (`line_place`): any string segment also stops the place
    when `fits` refuses the place through it. An index never stops it."""
    shown: list[Segment] = []
    for segment in loc:
        if isinstance(segment, str) and (
            shown_name(segment) is None
            or _REPLACEMENT_CHAR in segment
            or (fits is not None and not fits([*shown, segment]))
        ):
            return shown, True
        shown.append(segment)
    return shown, False


def line_place[Segment](
    loc: Iterable[Segment], msg: str, *, fits: Callable[[list[Segment]], bool]
) -> tuple[list[Segment], str, str]:
    """A listed error as a line of bounded length holds it: the place up to the first
    segment `fits` refuses (`shown_loc`), the note that follows the place, and the message.
    The note is `NAME_NOT_SHOWN_AT` when the line ends the place, since the segment it
    stops at can be a field name or a label as well as a key; else `KEY_NOT_SHOWN` when
    the message ends with it, moved from there. A line written `<place><note>: <message>`
    then cuts only the message, never the note."""
    at, ended = shown_loc(loc, fits=fits)
    told = msg.endswith(KEY_NOT_SHOWN)
    note = NAME_NOT_SHOWN_AT if ended else KEY_NOT_SHOWN if told else ""
    return at, note, msg.removesuffix(KEY_NOT_SHOWN)


_QUOTE_MARK = re.compile("(['\"])")


def _escaped(name: str) -> str:
    """`name` as it stands between the quotes of a quoted name: what `repr` escapes (a
    backslash, a control character, a separator, a character that does not print), each
    character that renders as nothing, and each quote mark as its hexadecimal escape.
    `repr` doubles a backslash of the name first, so no two names share one text."""
    # The pieces between the quote marks hold none, so `repr` writes each between single
    # quotes with no quote mark escaped; the marks are the odd pieces.
    return "".join(
        f"\\x{ord(piece):02x}" if at % 2 else backslash_escape_invisible(repr(piece)[1:-1])
        for at, piece in enumerate(_QUOTE_MARK.split(name))
    )


def quoted_name(name: Any) -> str:
    """The name as an answer's sentence holds it: whole between single quotes and escaped
    (`_escaped`), so the text between the quotes holds no quote mark and nothing a reader
    cannot see. `NAME_NOT_SHOWN` when the name cannot be listed, or when its quoted form
    is past the bound on a listed name: the escape of a quote mark, a backspace or a form
    feed is longer than `names_fit` counts the character."""
    shown = shown_name(name)
    if shown is None:
        return NAME_NOT_SHOWN
    quoted = f"'{_escaped(shown)}'"
    fits = len(quoted.encode()) <= LISTED_BYTES
    return quoted if fits else NAME_NOT_SHOWN


def quoted_names(names: Iterable[Any]) -> str | None:
    """`names` as an answer's sentence lists them together: each as `quoted_name` writes
    it, with `, ` between them. None when one of them is written `NAME_NOT_SHOWN`, when
    they cannot be listed together (`names_fit`) or when the list as written is past the
    bound `quoted_name` holds one name to: names are listed together or not at all, and
    an answer that cannot list them counts them. Names that cannot be listed together are
    not quoted."""
    named = list(names)
    # A value that is no string is written `NAME_NOT_SHOWN`, and `names_fit` reads strings.
    if not all(isinstance(name, str) for name in named) or not names_fit(named):
        return None
    quoted = [quoted_name(name) for name in named]
    if NAME_NOT_SHOWN in quoted:
        return None
    listed = ", ".join(quoted)
    fits = len(listed.encode()) <= LISTED_BYTES
    return listed if fits else None


def leading_names(written: Iterable[str]) -> tuple[str, int]:
    """What a log line lists of `written`, each a name as `quoted_name` writes it or
    several such names written as one address: the leading ones, with `, ` between them,
    and how many follow them unlisted. The list as written is within the bound
    `quoted_name` holds one name to and ends between two entries, never inside one. An
    entry that is past the bound alone ends the list before it, so as the first entry it
    leaves the list empty and every entry counted. An answer lists names together or not
    at all (`quoted_names`); a log line, whose list has no other bound, names the first
    of them and counts the rest."""
    entries = list(written)
    listed: list[str] = []
    left = LISTED_BYTES
    for entry in entries:
        size = len(entry.encode()) + (_NAME_SEPARATOR_BYTES if listed else 0)
        if size > left:
            break
        left -= size
        listed.append(entry)
    return ", ".join(listed), len(entries) - len(listed)


def quoted_scope(org: str, namespace: str | None) -> str:
    """`<org>/<namespace>` as a refusal names it: the pair as one name, quoted and
    escaped, or `NAME_NOT_SHOWN` when it cannot be listed (`quoted_name`). The pair is
    written as one name, so a part that holds the separator is not told apart."""
    return quoted_name(f"{org}/{namespace}")
