"""Pack one edit answer after resolving the target and its revision."""

from __future__ import annotations

from typing import Any

from server.code.api.models_symbol import CodeSymbolOutput
from server.code.domain.units import CodeUnit, estimate_json_tokens
from server.code.store.index import CodeRepo
from server.core.errors import ValidationError


async def pin_source(answer: CodeSymbolOutput, repo: CodeRepo, org: str, ns: str) -> None:
    """An unmoved chunk can predate a file edit. Pin only a verified, matching file."""
    from pydantic import ValidationError as InvalidRange

    from server.code.api.models_read import CodeReadInput, CodeReadRange
    from server.code.app.read import fill_verified_ranges

    unit = answer.definitions[0]
    if (
        not unit.body
        or unit.granularity != "unit"
        or unit.elided
        or not 0 < unit.start_line <= unit.end_line
    ):
        return
    span = CodeReadRange(
        path=unit.path, start_line=unit.start_line, end_line=unit.end_line, status="not_indexed"
    )
    await fill_verified_ranges(repo, org, ns, [span])
    mismatch = "The indexed file and retained definition differ. Resolve the edit again."
    if span.status in {"partial", "out_of_range"}:
        # The verified blob ends before the retained definition.
        raise ValidationError(mismatch)
    if span.status != "complete" or not span.indexed_commit or len(span.windows) != 1:
        answer.edit_budget["source_unverified"] = True
        return
    if span.windows[0].text.removesuffix("\n") != unit.body.removesuffix("\n"):
        raise ValidationError(mismatch)
    # A stored path or revision can exceed the public read contract.
    try:
        CodeReadInput.model_validate(
            {
                "path": unit.path,
                "ranges": [[unit.start_line, unit.end_line]],
                "expected_commit": span.indexed_commit,
            }
        )
    except InvalidRange:
        answer.edit_budget["source_unverified"] = True
        return
    verified = span.windows[0].text
    if verified != unit.body:
        # The chunk can omit a final LF. Windows reassemble the exact verified bytes.
        unit.body = verified
        unit.body_hash = ""
    answer.edit_budget["indexed_commit"] = span.indexed_commit


def _price(answer: CodeSymbolOutput) -> int:
    """Include the reported estimate itself, even when it adds a digit."""
    while True:
        tokens = estimate_json_tokens(answer.model_dump(mode="json"))
        if tokens == answer.tokens_returned:
            return tokens
        answer.tokens_returned = tokens


def _line(answer: CodeSymbolOutput, name: str, unit: CodeUnit) -> int:
    if match := answer.edit_budget.get("match_line"):
        return int(match)
    for row in answer.at_commit.get("names", []):
        if row.get("name") == name:
            name = row["at_head"]
            break
    from server.code.app.symbol.resolve import _parse_location

    location = _parse_location(name)
    return location[1] if location else unit.start_line


def _window(
    answer: CodeSymbolOutput, source: CodeUnit, lines: list[str], focus: int, radius: int
) -> None:
    unit = answer.definitions[0]
    start, end = max(source.start_line, focus - radius), min(source.end_line, focus + radius)
    missing = []
    if start > source.start_line:
        missing.append([source.start_line, start - 1])
    if end < source.end_line:
        missing.append([end + 1, source.end_line])
    if missing:
        answer.edit_budget["omitted_lines"] = missing
        unit.start_line, unit.end_line = start, end
        unit.granularity = "window"
        unit.body = "".join(lines[start - source.start_line : end - source.start_line + 1])
        unit.body_hash = ""
    else:
        answer.edit_budget.pop("omitted_lines", None)
        unit.start_line, unit.end_line = source.start_line, source.end_line
        unit.granularity, unit.body, unit.body_hash = (
            source.granularity,
            source.body,
            source.body_hash,
        )


def _source_lines(unit: CodeUnit, focus: int, commit: str) -> list[str]:
    if not commit or not unit.body or unit.elided or unit.granularity != "unit":
        return []
    if not 0 < unit.start_line <= focus <= unit.end_line:
        return []
    # The index counts LF. Other Unicode separators are content.
    parts = unit.body.split("\n")
    lines = [s + "\n" for s in parts[:-1]]
    if parts[-1]:
        lines.append(parts[-1])
    return lines if len(lines) == unit.end_line - unit.start_line + 1 else []


def local_read(answer: CodeSymbolOutput, name: str) -> None:
    """Keep the target and evidence for a client that must read its checkout before editing."""
    plan = answer.edit_budget
    plan["source_mode"] = "local_read"
    if len(answer.definitions) == 1 and not answer.ambiguous and not answer.edit_targets:
        unit = answer.definitions[0]
        focus = _line(answer, name, unit)
        if _source_lines(unit, focus, plan.get("indexed_commit", "")):
            plan["read_lines"] = [max(unit.start_line, focus - 3), min(unit.end_line, focus + 3)]
        else:
            plan["source_unverified"] = True
    answer.read_sources = None
    for unit in answer.definitions:
        unit.body, unit.body_hash = "", ""
        unit.elided, unit.granularity = True, "card"
        for example in unit.examples:
            if isinstance(via := example.get("via"), dict) and "context" in via:
                example["via"] = {k: v for k, v in via.items() if k != "context"}
    _price(answer)


def _too_small(needed: int) -> ValidationError:
    return ValidationError(
        f"code.edit_context can return this evidence with token_budget={needed}. "
        "Narrow the request or raise token_budget and any lower reply_chars limit."
    )


def _closest_test(answer: CodeSymbolOutput, budget: int, examples: list[dict[str, Any]]) -> None:
    """Keep the first verified test site even if its excerpt needs a separate read."""
    unit = answer.definitions[0]
    omitted = answer.edit_budget["omitted"]
    for site in examples[:8]:
        if not site.get("path") or not site.get("line"):
            continue
        via = site.get("via") or {}
        nested = isinstance(via, dict) and "context" in via
        choices = [(site, 0)]
        if nested:
            site = dict(site, via={k: v for k, v in via.items() if k != "context"})
            choices.append((site, 1))
        if "context" in site:
            choices.append(({k: v for k, v in site.items() if k != "context"}, 1 + int(nested)))
        for candidate, excluded in choices:
            unit.examples = [candidate]
            if excluded:
                omitted["example_contexts"] = excluded
            omitted["examples"] -= 1
            if _price(answer) <= budget:
                return
            omitted.pop("example_contexts", None)
            omitted["examples"] += 1
    unit.examples = []


def _restore(answer: CodeSymbolOutput, budget: int, fields: list[tuple[Any, str, Any]]) -> None:
    """Prefer the nearest test, then add whole rows in retrieval order."""
    for obj, key, value in fields:
        omitted = answer.edit_budget["omitted"]
        old = getattr(obj, key)
        if isinstance(value, list):
            # The early rows are the most relevant. Bound serialization even for a large list.
            for n in range(1, min(len(value), 8) + 1):
                setattr(obj, key, value[:n])
                omitted[key] = len(value) - n
                if key == "lessons":
                    answer.lessons_left_out -= 1
                if _price(answer) > budget:
                    setattr(obj, key, old)
                    omitted[key] += 1
                    if key == "lessons":
                        answer.lessons_left_out += 1
                    if key == "examples" and n == 1:
                        _closest_test(answer, budget, value)
                    break
                old = value[:n]
        else:
            setattr(obj, key, value)
            omitted[key] = 0
            if _price(answer) > budget:
                setattr(obj, key, old)
                omitted[key] = 1


def pack_edit(answer: CodeSymbolOutput, name: str, budget: int) -> CodeSymbolOutput:
    """Protect ambiguity, candidates, registration evidence and the requested line."""
    if not budget or (full := _price(answer)) <= budget:
        return answer
    if answer.ambiguous or len(answer.definitions) != 1 or answer.edit_targets:
        raise _too_small(full)
    source = answer.definitions[0]
    unit = source.model_copy()
    answer.definitions = [unit]
    focus = _line(answer, name, unit)
    lines = _source_lines(unit, focus, answer.edit_budget.get("indexed_commit", ""))
    fields: list[tuple[Any, str, Any]] = []
    omitted: dict[str, int] = {}
    for key in (
        "examples",
        "tests",
        "callers",
        "callees",
        "read_sources",
        "lessons",
        "description",
    ):
        obj: Any = answer if key == "read_sources" else unit
        if value := getattr(obj, key):
            fields.append((obj, key, value))
            omitted[key] = len(value) if isinstance(value, list) else 1
            setattr(obj, key, type(value)())
    answer.edit_budget["omitted"] = omitted
    answer.lessons_left_out += omitted.get("lessons", 0)
    if lines:
        # Omitted ranges can cost more than the lines they replace.
        whole = _price(answer)
        _window(answer, source, lines, focus, 0)
        if whole <= _price(answer):
            _window(answer, source, lines, focus, len(lines))
            lines = []
    if (needed := _price(answer)) > budget:
        raise _too_small(min(full, needed))
    if lines:
        # Keep a few lines of context before trying a test or caller.
        for radius in range(1, 4):
            _window(answer, source, lines, focus, radius)
            if _price(answer) > budget:
                _window(answer, source, lines, focus, radius - 1)
                break
    _restore(answer, budget, fields)
    if lines:
        low, high = max(focus - unit.start_line, unit.end_line - focus), len(lines)
        while low < high:
            mid = (low + high + 1) // 2
            _window(answer, source, lines, focus, mid)
            if _price(answer) <= budget:
                low = mid
            else:
                high = mid - 1
        _window(answer, source, lines, focus, low)
    if (needed := _price(answer)) > budget:
        raise _too_small(min(full, needed))
    return answer
