"""The canonical JSON form both SDKs hash: sorted keys, no whitespace, characters as
they are."""

from __future__ import annotations

import json
from typing import Any


def canonical_json(value: Any) -> str:
    """`value` as JSON with keys sorted at every depth, no whitespace and characters as
    they are: the form a toolset listing's hash and a publication part's digest are taken
    over."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
