"""The parser definitions a file must hold after a heal."""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from hashlib import sha256
from typing import Any


def definition_outputs(rows: Iterable[Mapping[str, Any]]) -> dict[str, list[str]]:
    fields = ("qualified_name", "symbol_id", "name", "kind", "signature", "return_type", "path")
    outputs = {}
    for row in rows:
        values = [str(row.get(key) or "") for key in fields]
        outputs[json.dumps(values[:2])] = [
            values[-1],
            sha256(json.dumps(values).encode()).hexdigest(),
            str(row.get("version") or 0),
        ]
    return outputs
