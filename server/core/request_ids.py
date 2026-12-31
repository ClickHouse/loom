"""A request's id: the caller's `X-Request-Id` when it is one short token, else a fresh
one, bound to the request's log lines and ClickHouse queries. The op transports and the
routes outside the op registry (the assistant's chat route) take it the same way.

Beside it each call gets a tag the server mints (`call_tag`), which no caller chooses:
its statements carry it as the third word of `log_comment` and its ledger rows as their
`call_tag`, so `cost.summary` joins a row to its own call's statements alone, whatever
request id another call was sent under."""

from __future__ import annotations

import re
import secrets
import uuid
from contextvars import ContextVar

# The request id is the second word of the query tag, so a caller's id is used only
# when it is one short token.
CALLER_REQUEST_ID = re.compile(r"[A-Za-z0-9._-]{1,64}")

# A call tag's length: 128 random bits as hex digits.
CALL_TAG_CHARS = 32
# The tag of the call bound to this context, '' for none.
_call_tag: ContextVar[str] = ContextVar("loom_call_tag", default="")


def request_id_from(header: str | None) -> str:
    """The caller's `X-Request-Id` when it is 1-64 letters, digits, `.`, `_` or `-`;
    otherwise a fresh uuid, which the response echoes in its place."""
    if header and CALLER_REQUEST_ID.fullmatch(header):
        return header
    return str(uuid.uuid4())


def new_call_tag() -> str:
    """A fresh call tag of `CALL_TAG_CHARS` hex digits."""
    return secrets.token_hex(CALL_TAG_CHARS // 2)


def bind_request(op_name: str, request_id: str) -> None:
    """Attribute the rest of this request to `request_id` and a fresh call tag: its log
    lines (`request_id_var`) and its ClickHouse queries (`<op> <request_id> <call tag>` as
    `log_comment`), so a ledger row, a query_log row and a log line join on one id
    whichever transport served the call, and the call's statements join its ledger rows by
    the tag alone (`call_tag_for`)."""
    from server.core.logging_config import request_id_var

    request_id_var.set(request_id)
    _call_tag.set(new_call_tag())
    tag_request(op_name)


def tag_request(op_name: str) -> None:
    """Tag this context's statements `<op_name> <request_id> <call tag>` with the request
    and the call bound to it (`bind_request`), or `op_name` alone where none is: for a
    route that names its operation once the router matched it."""
    from server.core.ch import set_query_tag
    from server.core.logging_config import request_id_var

    request_id, tag = request_id_var.get(), _call_tag.get()
    set_query_tag(f"{op_name} {request_id} {tag}" if request_id and tag else op_name)


def unbind_call() -> None:
    """No call is bound to this context any more: the rows filed before the next
    `bind_request` carry no tag, and so join no statement."""
    _call_tag.set("")


def call_tag_for(request_id: str) -> str:
    """The tag of the call bound to this context when it was bound for `request_id`, ''
    otherwise: a ledger row filed for another request joins none of this call's
    statements."""
    from server.core.logging_config import request_id_var

    return _call_tag.get() if request_id and request_id == request_id_var.get() else ""
