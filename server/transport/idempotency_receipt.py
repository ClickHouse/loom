"""Store first-request feedback for preceding readers and its ownership for retries."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any
from urllib.parse import quote, unquote

# The handler-owned `ignored_args` of the first answer, in the same
# percent-encoded, comma-joined form as `X-Loom-Ignored-Args`.
HANDLER_IGNORED_ARGS_HEADER = "X-Loom-Handler-Ignored-Args"


def encode_names(names: list[str]) -> str:
    return ",".join(quote(str(name), safe="") for name in names)


def decode_names(value: str) -> list[str]:
    return [unquote(part) for part in value.split(",") if part]


def receipt_headers(result: Any) -> dict[str, str]:
    """Record handler feedback, including empty ownership; absence means unknown."""
    from server.transport.arg_check import own_ignored_args

    return {HANDLER_IGNORED_ARGS_HEADER: encode_names(own_ignored_args(result))}


def _stored_owned(headers: Mapping[str, Any]) -> list[str] | None:
    for name, value in headers.items():
        if str(name).lower() == HANDLER_IGNORED_ARGS_HEADER.lower():
            return decode_names(str(value))
    return None


def receipt_body(body: Any, headers: Mapping[str, Any]) -> Any:
    """Restore handler feedback before attaching the retry's argument feedback."""
    if not isinstance(body, dict):
        return body
    owned = _stored_owned(headers)
    if owned is None:
        # Preceding HTTP writers mix request and handler feedback without ownership.
        owned = [str(name) for name in body.get("ignored_args") or []]
    out = {k: v for k, v in body.items() if k not in ("ignored_args", "did_you_mean")}
    if owned:
        out["ignored_args"] = owned
    return out
