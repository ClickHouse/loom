"""Line citations and compact override families for an explicitly numbered bundle."""

from __future__ import annotations

from collections import defaultdict
from io import StringIO

from server.code.api.models_symbol import CodeEditReadSource
from server.code.app.enrich import bounded
from server.code.domain.index.overlay_merge import OVERLAY_TIER
from server.code.domain.units import CodeUnit, _card_of, estimate_unit_tokens
from server.code.store.index import CodeRepo


def _lines(body: str, start: int, end: int) -> str:
    # Physical lines advance only on LF. Keep indentation, CRLF and the last terminator.
    lines = list(StringIO(body, newline="\n"))
    if start < 1 or len(lines) != end - start + 1:
        return ""
    return "".join(f"{i}\t{line}" for i, line in enumerate(lines, start))


def numbered_unit(unit: CodeUnit) -> CodeUnit:
    if not unit.body or unit.elided or unit.granularity != "unit":
        return unit
    body = _lines(unit.body, unit.start_line, unit.end_line)
    return unit.model_copy(update={"body": body}) if body else _card_of(unit)


def numbered_sources(sources: list[CodeEditReadSource]) -> list[CodeEditReadSource]:
    return [
        source.model_copy(update={"body": body})
        for source in sources
        if (body := _lines(source.body, source.start_line, source.end_line))
    ]


async def _siblings(repo: CodeRepo, org: str, ns: str, units: dict[str, CodeUnit]) -> set[str]:
    """Group only current compiler bindings to the same base declaration."""
    from server.code.app.symbol.flow import _Read

    read = _Read(repo, org, ns)
    await read.load(list(units))
    rows = await read.edges(set(units) & read.nodes.keys(), 0, "overrides")
    if read.stop or not rows:
        return set()
    # A parser can supply the extent of either endpoint. The compiler edge
    # still depends on both files, including a base with only a parser row.
    unchecked = sorted({node["path"] for node in read.nodes.values()} - read.checked)
    if unchecked:
        read.stale.update(await repo.scip_stale_paths(org, ns, unchecked))
    bases: dict[str, set[str]] = defaultdict(set)
    verified: set[str] = set()
    for edge in rows:
        if edge["tier"] != "scip":
            continue
        sid, base = edge["from_symbol_id"], edge["to_symbol_id"]
        # An unavailable second base can still have just this one implementation.
        bases[sid].add(base)
        owner, parent = read.nodes.get(sid), read.nodes.get(base)
        unit = units.get(sid)
        if (
            unit
            and owner
            and parent
            and sid != base
            and edge["confidence"] == 1
            and parent["path"] not in read.stale
            and parent["qualified_name"] == edge["to_qualified_name"]
            and read.owns(edge)
            and owner["qualified_name"] == unit.symbol
            and owner["path"] == unit.path
            and unit.start_line <= owner["start_line"] <= owner["end_line"] <= unit.end_line
        ):
            verified.add(sid)

    groups: dict[str, list[str]] = defaultdict(list)
    for sid in units:
        if sid in verified and len(bases[sid]) == 1:
            groups[next(iter(bases[sid]))].append(sid)
    siblings: set[str] = set()
    for members in groups.values():
        if len({units[sid].pointer for sid in members}) >= 3:
            siblings.update(members[1:])
    return siblings


async def numbered_bundle(
    repo: CodeRepo, org: str, ns: str, units: list[CodeUnit], *, capped_batch: bool = False
) -> list[CodeUnit]:
    """Keep the first implementation in request or resolution order. Missing evidence
    costs space, never a body. The ordinary and local-read modes skip this work."""
    numbered = [numbered_unit(u) for u in units]
    candidates = {
        u.unit_id: u
        for u in numbered
        if u.unit_id and u.body and u.granularity == "unit" and u.tier in {"scip", "treesitter"}
    }
    # The flow reader bounds one layer of override edges at 64.
    if not 3 <= len(candidates) <= 64:
        return numbered
    if any(u.tier == OVERLAY_TIER for u in units):
        return numbered
    siblings = await bounded(_siblings(repo, org, ns, candidates), set())
    saved = 0
    compact = numbered.copy()
    for i, unit in enumerate(numbered):
        if unit.unit_id in siblings and candidates[unit.unit_id] is unit and unit.signature:
            card = _card_of(unit)
            card.next = f"code.symbol symbol_id={unit.unit_id}"
            compact[i] = card
            if capped_batch:
                saved += estimate_unit_tokens(unit) - estimate_unit_tokens(card)
    # The batch cut already charged for full numbered bodies. For a one-line
    # definition a retrieval pointer can actually cost more than the source.
    return numbered if saved < 0 else compact
