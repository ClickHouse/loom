"""Render and estimate the evidence sent to the code answer model."""

from __future__ import annotations

import math

from server.code.app.answers_entry import _EXCERPT_CHARS
from server.code.domain.units import CHARS_PER_TOKEN, CodeUnit, kind_of_path


def excerpt(unit: CodeUnit) -> str:
    return f"[{unit.pointer}] {unit.symbol}{unit.signature}\n{unit.body[:_EXCERPT_CHARS]}"


def text_cost(text: str, path: str = "") -> int:
    """Count the rendered text at its source rate, rounding up per excerpt."""
    return math.ceil(len(text) / CHARS_PER_TOKEN[kind_of_path(path)])
