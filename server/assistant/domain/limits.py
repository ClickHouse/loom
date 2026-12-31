"""Wire and versioned archive bounds for caller-supplied assistant history, and the shape
of a request's turn key."""

import re

# not a setting: the generated wire schema and history/1 archive share this bound.
MAX_HISTORY = 50
# The chat route's messages: the history, then the question.
MAX_CHAT_MESSAGES = MAX_HISTORY + 1
# not a setting: the generated wire schema and history/1 archive share this bound.
MAX_MESSAGE_CHARS = 20_000
# not a setting: the generated wire schema states this bound on a message's display name.
MAX_NAME_CHARS = 64
# not a setting: the generated wire schema states this bound, and clients size keys to it.
TURN_KEY_MAX = 128
TURN_KEY_PATTERN = rf"[A-Za-z0-9._:-]{{1,{TURN_KEY_MAX}}}"
_TURN_KEY = re.compile(TURN_KEY_PATTERN)


def valid_turn_key(value: str) -> bool:
    """Whether `value` is a turn key: 1 to 128 ASCII letters, digits, `.`, `_`, `:` or
    `-`."""
    return _TURN_KEY.fullmatch(value) is not None
