"""Mapped live operations: a spec's operations that the source worker runs against an
upstream from a live profile."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from typing import Any


def op_sha256(raw_op: Mapping[str, Any]) -> str:
    """The digest a mapped operation is approved by: the SHA-256 of its object as the
    spec writes it, in canonical JSON (sorted keys, no spaces, UTF-8, no NaN), with no
    default filled in. The source worker computes the same over the same object in its
    live profile, so an operation either side reads another way refuses.

    It hashes an operation's definition, where `digests.op_digest` names one call of it
    by its parameters. It does not use the JSON of `digests`, which writes a value JSON
    cannot hold as its text and writes NaN: the worker's spelling refuses both."""
    canonical = json.dumps(
        raw_op, allow_nan=False, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    return hashlib.sha256(canonical.encode()).hexdigest()
