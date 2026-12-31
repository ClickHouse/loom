"""Raise when an answer shows that a field the call sent was not applied.

A server a release behind serves a call whose field it does not know: it answers 2xx
without it, names a top-level field in `ignored_args`, and drops a field of each bulk
entry without naming it. `loom.ops.APPLIED_FIELDS` names, per op, the fields to check and
the answer field only a server that applied each one sends. The transport checks every
2xx answer (`check_applied`). The Ruby, Rust and Go SDKs run the same rule, held to
`sdk/testdata/not_applied_vectors.json`."""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping, Sequence
from typing import Any, NoReturn

from loom.errors import NotAppliedError, OlderReplicaError, PrivateNotKept

#: The guard field: an answer that did not apply it raises `OlderReplicaError`.
GUARD_FIELD = "expected_revision"
#: The field a reply echoes with the audience it was read for.
AUDIENCE = "audience"
#: The request header that names the audience; an op whose row names `audience` counts
#: a non-blank one as an audience sent.
AUDIENCE_HEADER = "X-Loom-Audience"
# The ops whose `private` asks for a private note.
_PRIVATE_SAVES = ("memory.set", "memory.pin")
# How `APPLIED_FIELDS` writes a field of each item of the request's `entries`.
_EACH = "entries[]."
#: The route outside the op endpoint that serves content for an audience, which it
#: echoes in its `X-Loom-Audience` response header.
DOWNLOAD_ROUTE = "/v1/knowledge.download"


def not_applied(answer: Mapping[str, Any], sent: Iterable[str]) -> list[str]:
    """The fields of `sent` the answer names in `ignored_args`, in `sent`'s order."""
    ignored = answer.get("ignored_args") or ()
    return [f for f in sent if f in ignored]


def audience_sent(headers: Mapping[str, str] | None) -> bool:
    """Whether the request carried a non-blank `X-Loom-Audience` header, named in any case."""
    key = AUDIENCE_HEADER.lower()
    return any(name.lower() == key and value.strip() for name, value in (headers or {}).items())


def _carries(payload: Mapping[str, Any], field: str) -> bool:
    if not field.startswith(_EACH):
        return payload.get(field) is not None
    name = field.removeprefix(_EACH)
    return any(
        isinstance(e, Mapping) and e.get(name) is not None for e in payload.get("entries") or ()
    )


def sent_fields(
    checked: Collection[str], payload: Mapping[str, Any], *, audience_header: bool = False
) -> list[str]:
    """The fields of `checked` the payload carries with a value: a top-level field present
    and not None; `entries[].f` when some entry carries `f` not None; `audience` also when
    the request carried a non-blank `X-Loom-Audience` header (`audience_header`)."""
    return [f for f in checked if _carries(payload, f) or (f == AUDIENCE and audience_header)]


def missing_fields(
    checked: Mapping[str, str],
    payload: Mapping[str, Any],
    answer: Mapping[str, Any],
    *,
    audience_header: bool = False,
) -> list[str]:
    """The sent fields of `checked` (`sent_fields`) the answer shows were not applied, in
    `checked`'s order: `ignored_args` names it (the bare name of `entries[].f`), or its
    proof field is absent or null. Each keeps its `entries[].` prefix."""
    ignored = answer.get("ignored_args") or ()
    return [
        f
        for f in sent_fields(checked, payload, audience_header=audience_header)
        if f.removeprefix(_EACH) in ignored or (checked[f] and answer.get(checked[f]) is None)
    ]


def not_applied_error(
    op: str, fields: Sequence[str], stored: bool, *, answer: Mapping[str, Any] | None = None
) -> NotAppliedError:
    """The error for an answer of `op` that did not apply `fields` (bare names):
    `OlderReplicaError` when `expected_revision` is among them, else `NotAppliedError`
    with the message every Loom SDK prints. `stored` is True when the write stood;
    `answer` is the 2xx answer the error carries when the caller needs it (`.answer`)."""
    names = tuple(fields)
    if GUARD_FIELD in names:
        return OlderReplicaError(
            f"{op}: stored without the expected_revision check by an older replica; read it back",
            names,
            stored,
            answer,
        )
    done = "stored the write" if stored else "answered"
    return NotAppliedError(
        f"{op}: this server does not support {', '.join(names)}; it {done} without "
        f"{'it' if len(names) == 1 else 'them'}",
        names,
        stored,
        answer,
    )


def check_applied(
    op: str,
    payload: Mapping[str, Any],
    answer: Mapping[str, Any],
    *,
    headers: Mapping[str, str] | None = None,
    request_id: str = "",
    status: int = 0,
) -> None:
    """Raise when the answer shows a field of `loom.ops.APPLIED_FIELDS[op]` the request
    sent was not applied (`missing_fields`); `headers` are the headers the request went
    out with. An acknowledged decision preview, like a read, stores nothing. A private
    save stored where others read it raises `PrivateNotKept`. The error carries the
    answer's `request_id` and HTTP `status`."""
    from loom.ops import APPLIED_FIELDS, OPS  # generated; imported lazily to keep import time low

    asked = op in _PRIVATE_SAVES and payload.get("private") and not payload.get("dry_run")
    if asked and not answer.get("private"):
        key = answer.get("merged_into_key") or payload.get("memory_key")
        where = answer.get("namespace") or payload.get("namespace")
        said = (
            f"{op}: not kept private: the text is in the namespace {where!r} under "
            f"{key!r}, for everyone who reads it. Delete it there or tell the person"
        )
        _raise(PrivateNotKept(said, ("private",), True, answer), request_id, status)
    checked = APPLIED_FIELDS.get(op)
    if not checked:
        return
    missing = missing_fields(checked, payload, answer, audience_header=audience_sent(headers))
    if missing:
        fields = [f.removeprefix(_EACH) for f in missing]
        preview = (
            op == "decision.review"
            and payload.get("dry_run") is True
            and answer.get("dry_run") is True
            and "dry_run" not in missing
        )
        stored = not OPS[op].read_only and not preview
        _raise(not_applied_error(op, fields, stored), request_id, status)


def check_download_audience(
    path: str,
    sent: Mapping[str, str],
    answered: Mapping[str, str],
    *,
    request_id: str = "",
    status: int = 0,
) -> None:
    """Raise `NotAppliedError` when a 2xx answer of `DOWNLOAD_ROUTE` (`path`, its query
    aside) whose request sent a non-blank `X-Loom-Audience` header (`sent`) does not echo
    it in its own headers (`answered`): a server that cannot keep a download to an
    audience served the file for the caller alone."""
    if path.partition("?")[0] != DOWNLOAD_ROUTE or not audience_sent(sent):
        return
    if not audience_sent(answered):
        _raise(not_applied_error("knowledge.download", [AUDIENCE], False), request_id, status)


def _raise(err: NotAppliedError, request_id: str, status: int) -> NoReturn:
    """Raise `err`, carrying the answer's `request_id` and HTTP `status`."""
    err.request_id = request_id
    err.status = status
    raise err
