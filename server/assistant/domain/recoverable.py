"""Which refusals of an answer's tool call the model can correct, and the result it is
shown in place of the call's: Loom's own code and message, never a body's other fields.
Argument and statement errors are the model's own, so they come back to it; access, rate,
spend and configuration refusals end the answer, but for a whole `live.query` request
refused for load, which the answer goes on without. Pure
(docs/architecture/assistant.md#recoverable-results)."""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Final

from server.assistant.domain.live_cites import LIVE_OP
from server.core.errors import error_class
from server.core.read_envelope import LegCoverage, LegState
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
# A whole live request refused for load or availability: the model is told and answers
# without it, as from a partial read, and the answer's coverage gains a `live` leg in the
# state each code stands for, its reason the code. A 429 (the live plane's rate limit, or
# the server's own admission, `SERVER_BUSY`) comes back as an `isError` result and a 503
# as a JSON-RPC error, each with its code and retry hint in its body
# (`server.transport.mcp_refusals`).
_LOAD_REFUSALS: Final[Mapping[str, tuple[str, LegState]]] = {
    "RATE_LIMITED": (
        "live operations are rate limited: answer without them, or say when",
        "rate_limited",
    ),
    "SERVER_BUSY": (
        "the server is busy: answer without live operations, or say when",
        "rate_limited",
    ),
    "OVERLOADED": ("live operations are overloaded: answer without them", "unavailable"),
    "BACKEND_UNAVAILABLE": ("live operations are unavailable: answer without them", "unavailable"),
}
# The coverage leg a load refusal marks: the live sources as a whole.
LIVE_LEG: Final = "live"


@dataclass(frozen=True)
class Recoverable:
    """A refusal the model is shown as its call's result: its error code and Loom's own
    message, at most `MESSAGE_MAX` characters, and for a refusal for load, the seconds
    after which to ask again when it names them and the coverage leg it marks."""

    code: str
    message: str
    retry_after_s: int | None = None
    leg: LegCoverage | None = None

    def result(self) -> dict[str, Any]:
        error: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.retry_after_s is not None:
            error["retry_after_s"] = self.retry_after_s
        return {"error": error}


def classify(body: Mapping[str, Any] | None, text: str, *, op: str = "") -> Recoverable | None:
    """The refusal of a tool call of `op` that the model can correct, or None when the
    answer ends. A refusal is recoverable when its category is `input`: the body's own,
    else the class of its code and status (`error_class`). That covers validation (a field
    the call named, a statement the database refused, a document set the statement does
    not name), an empty date range, the cursor refusals, a bad request and a missing row,
    and an expired page. A whole `live.query` request refused for load is recoverable too
    (`load_refusal`). An access, rate, spend or configuration refusal, a body without a
    code Loom answers with, and one that carries neither a category nor a status end it.
    The message is the body's `message`, else the tool's `text`, on one line of at most
    `MESSAGE_MAX` characters."""
    if not isinstance(body, Mapping):
        return None
    if op == LIVE_OP and (load := load_refusal(body)) is not None:
        return load
    if body.get("abstain_code") == _PAGE_EXPIRED:
        return Recoverable(PAGE_EXPIRED_CODE, _message(body, text))
    code, status = body.get("code"), body.get("status")
    if not isinstance(code, str) or not _CODE.fullmatch(code):
        return None
    category = body.get("category")
    if category is None and isinstance(status, int):
        category, _ = error_class(code, status)
    return Recoverable(code, _message(body, text)) if category == "input" else None


def load_refusal(body: Mapping[str, Any] | None) -> Recoverable | None:
    """A whole request refused for load or availability, as the model reads a live one:
    its code, a fixed message and, when the refusal names one, when to ask again, in whole
    seconds, with the `live` leg it marks. The body is an `isError` result's (a 429) or a
    JSON-RPC error's `data` (a 503). None for any other."""
    if not isinstance(body, Mapping):
        return None
    code = body.get("code")
    if not isinstance(code, str) or (refused := _LOAD_REFUSALS.get(code)) is None:
        return None
    message, state = refused
    wait = body.get("retry_after_s")
    after = (
        math.ceil(wait)
        if isinstance(wait, int | float) and not isinstance(wait, bool) and wait >= 0
        else None
    )
    leg = LegCoverage(leg=LIVE_LEG, state=state, reason=code, retry_after_s=after)
    return Recoverable(code, message, retry_after_s=after, leg=leg)


def handle_expired(body: Mapping[str, Any] | None) -> bool:
    """Whether a live page read was refused for a handle that expired."""
    return isinstance(body, Mapping) and body.get("reason") == "handle_expired"


def _message(body: Mapping[str, Any], text: str) -> str:
    message = body.get("message")
    return one_line(message if isinstance(message, str) and message.strip() else text, MESSAGE_MAX)


__all__ = [
    "LIVE_LEG",
    "MESSAGE_MAX",
    "PAGE_EXPIRED_CODE",
    "Recoverable",
    "classify",
    "handle_expired",
    "load_refusal",
]
