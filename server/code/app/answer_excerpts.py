"""Render and budget the evidence sent to the code answer model."""

from __future__ import annotations

import math
import re

from server.code.app.answers_entry import _EXCERPT_CHARS, _MAX_CONTEXT_UNITS
from server.code.domain.idents import spelled_names
from server.code.domain.symbol_body import retained_source_lines
from server.code.domain.units import CHARS_PER_TOKEN, CodeUnit, kind_of_path, whole_for_card


def excerpt(unit: CodeUnit) -> str:
    return f"[{unit.pointer}] {unit.symbol}{unit.signature}\n{unit.body[:_EXCERPT_CHARS]}"


def text_cost(text: str, path: str = "") -> int:
    """Count the rendered text at its source rate, rounding up per excerpt."""
    return math.ceil(len(text) / CHARS_PER_TOKEN[kind_of_path(path)])


def rendered_code(units: list[CodeUnit], *, source_first: bool = False) -> tuple[str, int]:
    """Return the exact excerpt block and its estimated cost, including joins."""
    parts: list[str] = []
    used = 0
    for unit in units:
        text = f"[{unit.pointer}]\n{unit.body[:_EXCERPT_CHARS]}" if source_first else excerpt(unit)
        part = ("\n\n" if parts else "") + text
        parts.append(part)
        used += text_cost(part, unit.path)
    return "".join(parts), used


def self_contained_call(question: str, units: list[CodeUnit]) -> bool:
    """A single implementation can stand alone if both sides spell the called name."""
    if len(units) != 1:
        return False
    unit = units[0]
    name = _leaf(unit)
    word = r"(?<!\w)" + re.escape(name)
    if not name or not re.search(word + r"(?!\w)", unit.body):
        return False
    parts, _ = spelled_names(question, _MAX_CONTEXT_UNITS)
    return any(len(p) > 1 and p[-1] == name for p in parts) or bool(
        re.search(word + r"\s*\(", question)
    )


def _leaf(unit: CodeUnit) -> str:
    return unit.symbol.rsplit("::", 1)[-1].rsplit(".", 1)[-1]


def _companion(unit: CodeUnit, head: CodeUnit, words: set[str]) -> bool:
    """A named sibling, a directly called helper, or a callable the factory constructs."""
    if unit.namespace != head.namespace:
        return False
    name = _leaf(unit)
    if not name.isidentifier():
        return False
    if name in words or any(t in words for t in name.split("_") if len(t) > 2):
        if re.search(r"(?<![\w.])" + re.escape(name) + r"\s*\(", head.body):
            return True
    if unit.path != head.path:
        return False
    owner = unit.symbol.replace("::", ".").rpartition(".")[0]
    if name in words and owner == head.symbol.replace("::", ".").rpartition(".")[0]:
        return True
    cls = owner.rsplit(".", 1)[-1]
    return bool(
        name == "__call__"
        and cls.isidentifier()
        and re.search(r"\b" + re.escape(cls) + r"\s*\(", head.body)
    )


def _suffix_length(parts: tuple[str, ...], symbol: str) -> int:
    size = 0
    for word, component in zip(reversed(parts), reversed(re.split(r"::|\.", symbol)), strict=False):
        if word != component:
            break
        size += 1
    return size


def _targets(question: str, seeds: list[CodeUnit]) -> dict[str, set[str]]:
    """Prefer the longest written scope on this page. An empty set allows re-exports."""
    parts, pasted = spelled_names(question, _MAX_CONTEXT_UNITS)
    targets: dict[str, set[str]] = {}
    for path in parts:
        if path in pasted:
            continue
        names = targets.setdefault(path[-1], set())
        if len(path) < 2:
            continue
        sizes = {u.symbol: _suffix_length(path, u.symbol) for u in seeds}
        best = max(sizes.values(), default=0)
        if best > 1:
            names.update(name for name, size in sizes.items() if size == best)
    # A leading dot in a method example has no written receiver.
    for name in re.findall(r"(?<!\S)\.([A-Za-z_]\w*)\s*\(", question):
        targets.setdefault(name, set())
    return targets


def named_bodies(
    question: str, seeds: list[CodeUnit], pool: list[CodeUnit], limit: int
) -> list[CodeUnit]:
    """Spend a sparse page's allowance on functions the question names, in rank order."""
    targets = _targets(question, seeds)
    if not targets:
        return []
    shown: list[CodeUnit] = []
    accepted: set[str] = set()
    helpers: list[CodeUnit] = []
    used = 0
    recovered = False
    for card, ranked in zip(seeds, pool, strict=False):
        name = _leaf(card)
        unit = whole_for_card(card, ranked) if card.elided else card
        if (
            unit is None
            or unit.kind != "function"
            or not unit.body
            or len(unit.body) > _EXCERPT_CHARS
        ):
            continue
        if name not in targets:
            helpers.append(unit)
            continue
        if targets[name] and unit.symbol not in targets[name]:
            continue
        key = unit.symbol if targets[name] else name
        cost = text_cost(("\n\n" if shown else "") + excerpt(unit), unit.path)
        if not shown and cost > limit and card.elided and self_contained_call(question, [unit]):
            if rendered_code([unit], source_first=True)[1] <= limit:
                return [unit]
        if used + cost <= limit and key not in accepted:
            shown.append(unit)
            accepted.add(key)
            recovered |= card.elided
            used += cost
    if not recovered:
        return []
    words = set(re.findall(r"\w+", question))
    heads = shown.copy()
    for helper in helpers:
        cost = text_cost("\n\n" + excerpt(helper), helper.path)
        if used + cost <= limit and any(_companion(helper, h, words) for h in heads):
            shown.append(helper)
            used += cost
    return shown


def _named_window(unit: CodeUnit, question: str, room: int, sep: str) -> CodeUnit | None:
    """When only cards fit, start at an identifier the question spells in the source."""
    if unit.kind != "function" or unit.via != "mechanism_expansion" or unit.start_line < 1:
        return None
    parts, _ = spelled_names(question, _MAX_CONTEXT_UNITS)
    names = {p[-1] for p in parts}
    if not names:
        return None
    lines = retained_source_lines(
        dict(kind=unit.kind, start_line=unit.start_line, end_line=unit.end_line, content=unit.body)
    )
    if not lines:
        return None
    anchor = next(
        (i for i, line in enumerate(lines) if names.intersection(re.findall(r"\w+", line))), None
    )
    if anchor is None:
        return None
    # Reserve the original end line. An earlier end cannot take more digits.
    window = unit.model_copy(
        update={"start_line": unit.start_line + anchor, "granularity": "window", "body": ""}
    )
    space = min(
        _EXCERPT_CHARS,
        math.floor(room * CHARS_PER_TOKEN[kind_of_path(unit.path)]) - len(sep + excerpt(window)),
    )
    kept: list[str] = []
    for line in lines[anchor:]:
        if len(line) > space:
            break
        space -= len(line)
        kept.append(line)
    if not kept:
        return None
    window.body = "".join(kept)
    window.end_line = window.start_line + len(kept) - 1
    return window


def fit_excerpts(
    units: list[CodeUnit], question: str, limit: int, used: int
) -> tuple[list[CodeUnit], int]:
    shown: list[CodeUnit] = []
    for unit in units:
        sep = "\n\n" if shown else ""
        cost = text_cost(sep + excerpt(unit), unit.path)
        if used + cost > limit and not any(u.body for u in shown):
            window = _named_window(unit, question, limit - used, sep)
            if window:
                unit = window
                cost = text_cost(sep + excerpt(unit), unit.path)
        if used + cost <= limit:
            shown.append(unit)
            used += cost
    return shown, used


def restore_bodies(
    shown: list[CodeUnit],
    pool: list[CodeUnit],
    limit: int,
    used: int,
    question: str,
    seeds: list[CodeUnit],
) -> None:
    """Use room saved on the search page's JSON envelope without displacing evidence."""
    targets = _targets(question, seeds)
    for i, ranked in enumerate(pool[: min(len(shown), len(seeds))]):
        card = shown[i]
        owners = targets.get(_leaf(card))
        if owners and card.symbol not in owners:
            continue
        whole = whole_for_card(card, ranked)
        if whole is None or len(whole.body) > _EXCERPT_CHARS:
            continue
        sep = "\n\n" if i else ""
        delta = text_cost(sep + excerpt(whole), whole.path) - text_cost(
            sep + excerpt(card), card.path
        )
        if used + delta <= limit:
            shown[i] = whole
            used += delta
