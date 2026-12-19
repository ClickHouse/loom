"""The digests a live leg is named by, so audit rows, receipts and logs carry no value.

An operation call is named by its operation id and parameters, an ad hoc statement by
its text with whitespace collapsed.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from typing import Any


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def op_digest(operation_id: str, params: Mapping[str, Any]) -> str:
    """The digest of one call of `operation_id` with `params`, whatever their key order."""
    return _sha256(f"{operation_id}\x1f{_canonical(params)}")


def params_digest(params: Mapping[str, Any]) -> str:
    """The digest of a call's parameters, whatever their key order."""
    return _sha256(_canonical(params))


def statement_digest(text: str) -> str:
    """The digest of a statement, its whitespace collapsed."""
    return _sha256(" ".join(text.split()))
