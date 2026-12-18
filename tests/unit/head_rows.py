"""The `CodeRepo.state_rows_for_keys` answer for test fakes: (value, detail) per key."""

from __future__ import annotations

from typing import Any


def head_rows(
    table: dict[tuple[str, str], dict[str, tuple[str, str]]],
    keys: list[str],
    pairs: list[tuple[str, str]] | None = None,
) -> tuple[dict[str, dict[tuple[str, str], dict[str, Any]]], int]:
    """key -> (org, namespace) -> `{value, detail, version}` for the rows `table` holds
    (only `pairs` when given), with a clock of 0, as the store answers in one read."""
    out: dict[str, dict[tuple[str, str], dict[str, Any]]] = {k: {} for k in keys}
    for pair, rows in table.items():
        if pairs is not None and pair not in pairs:
            continue
        for key, (value, detail) in rows.items():
            if key in out:
                out[key][pair] = {"value": value, "detail": detail, "version": 0}
    return out, 0
