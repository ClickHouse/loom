"""Which refusals of an answer's tool call the model can correct, and the result it is
shown in place of the call's: Loom's own code and message, never a body's other fields.
Argument and statement errors are the model's own, so they come back to it; access, rate,
spend and configuration refusals end the answer. Pure
(docs/architecture/assistant.md#recoverable-results)."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Final

from server.core.errors import error_class
from server.memory.domain.session_brief_render import one_line

MESSAGE_MAX: Final = 500  # not a setting: a refusal's message is a sentence or two
# The shape of an error code: the only kind of value the result and the metric label
# carry, a Loom error code or the assistant's own `PAGE_EXPIRED_CODE`.
_CODE = re.compile(r"[A-Z][A-Z0-9_]{0,63}")
# An expired page of a search's hits carries the search's abstain code and no error code,
# so the assistant names it with a code of its own; its message names the fresh search to
# run. `_PAGE_EXPIRED` mirrors `server.transport.mcp_outcome.PAGE_EXPIRED`, which the
# domain cannot import.
PAGE_EXPIRED_CODE: Final = "PAGE_EXPIRED"
_PAGE_EXPIRED = "page_expired"


@dataclass(frozen=True)
class Recoverable:
    """A refusal the model is shown as its call's result: its error code and Loom's own
    message, at most `MESSAGE_MAX` characters, and for a refusal for load, the seconds
    after which to ask again when it names them."""

    code: str
    message: str
    retry_after_s: int | None = None

    def result(self) -> dict[str, Any]:
        error: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.retry_after_s is not None:
            error["retry_after_s"] = self.retry_after_s
        return {"error": error}


def classify(body: Mapping[str, Any] | None, text: str) -> Recoverable | None:
    """The refusal of a tool call that the model can correct, or None when the answer
    ends. A refusal is recoverable when its category is `input`: the body's own, else the
    class of its code and status (`error_class`). That covers validation (a field the
    call named, a statement the database refused, a document set the statement does not
    name), an empty date range, the cursor refusals, a bad request and a missing row, and
    an expired page. An access, rate, spend or configuration refusal, a body without a
    code Loom answers with, and one that carries neither a category nor a status end it.
    The message is the body's `message`, else the tool's `text`, on one line of at most
    `MESSAGE_MAX` characters."""
    if not isinstance(body, Mapping):
        return None
    if body.get("abstain_code") == _PAGE_EXPIRED:
        return Recoverable(PAGE_EXPIRED_CODE, _message(body, text))
    code, status = body.get("code"), body.get("status")
    if not isinstance(code, str) or not _CODE.fullmatch(code):
        return None
    category = body.get("category")
    if category is None and isinstance(status, int):
        category, _ = error_class(code, status)
    return Recoverable(code, _message(body, text)) if category == "input" else None


def _message(body: Mapping[str, Any], text: str) -> str:
    message = body.get("message")
    return one_line(message if isinstance(message, str) and message.strip() else text, MESSAGE_MAX)


__all__ = [
    "MESSAGE_MAX",
    "PAGE_EXPIRED_CODE",
    "Recoverable",
    "classify",
]
