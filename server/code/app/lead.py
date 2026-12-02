"""The `lead` block of code.symbol and code.grep: for the first definitions an answer
resolves, the three answers a text search cannot give, read beside the answer so an agent
does not have to think of a second call.

- `callers`: code.callers one hop, which walks virtual dispatch (an override's callers
  bind to its base declaration; a base's overrides join the walk, tagged `via_override`).
- `tested`: code.coverage_claim, the test evidence classes and what an imported coverage
  run measured of the definition.
- `changed_by`: code.symbol_history, the merged PRs that touched the definition, function
  level where the bound tracker answers and file level otherwise.

Each leg is its op's own handler, called in-process as the consumer `<op>_lead`
(`symbol_lead`, `grep_lead`), so the numbers are the ones the op gives and its trace row
is attributable. Every leg of every definition runs at once under one wall: what the op's
latency budget for its `lead` shape leaves after the time already spent, less a reserve
for the rest of the answer. A leg still running at the wall is cancelled and says
`unread: deadline`; one that raised says `unread: failed`; both are noted on the request's
degradations. The block is small by construction: per leg a few counts and at most
`LEAD_ROWS` rows, each with a path.
"""

from __future__ import annotations

import asyncio
import logging
import math
import time
from collections.abc import Awaitable, Callable
from typing import Any

from server.code.app.spans import code_span
from server.code.app.symbol.neighbours import is_doc_path
from server.code.domain.index.test_gate import is_test_path
from server.core import request_work
from server.core.errors import NotFoundError
from server.observability import degradations
from server.observability.budgets import effective_budget_ms
from server.settings.catalog import OP_SHAPE_BUDGETS_P99_MS

logger = logging.getLogger(__name__)

# The budget shape a request that served the block is priced by (OP_SHAPE_BUDGETS_P99_MS).
LEAD_SHAPE = "lead"
# Definitions the block covers: the first distinct ones of the answer.
LEAD_DEFINITIONS = 3
# Rows per leg: where to look first; the counts carry the totals.
LEAD_ROWS = 3
# Callers one hop reads before it says `truncated` (code.callers' `max_nodes`).
_CALLER_NODES = 50
# PR rows the history leg reads to pick `LEAD_ROWS` that touch the definition.
_HISTORY_ROWS = 10
_TITLE_CHARS = 80
# Left of the budget for the answer after the wall: the trims, serialization and, for
# code.grep, the lessons read that runs after the handler.
_RESERVE_S = 0.1
# Kinds a caller, a test or a PR can reach. Variables, fields, macros and document
# sections are left out, as are definitions in test files and documents.
LEAD_KINDS = frozenset(
    {
        "function",
        "method",
        "constructor",
        "fixture",
        "class",
        "struct",
        "interface",
        "trait",
        "enum",
        "union",
        "type",
    }
)

Leg = Callable[[dict[str, Any], dict[str, Any]], Awaitable[dict[str, Any]]]


def lead_definitions(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The first `LEAD_DEFINITIONS` distinct qualified names of `rows` (resolved symbol rows
    or a grep page's enclosing definitions) that a caller, a test or a PR can reach."""
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for r in rows:
        name = str(r.get("qualified_name") or "")
        path = str(r.get("path") or "")
        kind = str(r.get("kind") or "function")
        if not name or name in seen or kind not in LEAD_KINDS:
            continue
        if is_test_path(path) or is_doc_path(path):
            continue
        seen.add(name)
        out.append({"symbol": name, "path": path, "line": int(r.get("start_line") or 0)})
        if len(out) >= LEAD_DEFINITIONS:
            break
    return out


def wall_s(op_name: str, started: float) -> float:
    """Seconds the legs may run: the op's effective budget for the `lead` shape (runtime and
    per-consumer overrides and the deployment multiplier applied) less the time the request
    has spent and the reserve. `started` is the handler's monotonic start, the clock when no
    transport bound the request."""
    declared = OP_SHAPE_BUDGETS_P99_MS[op_name][LEAD_SHAPE]
    budget_s = effective_budget_ms(op_name, declared) / 1000.0
    spent = max(request_work.age_s(), time.monotonic() - started)
    return max(0.0, budget_s - spent - _RESERVE_S)


def callers_entry(out: Any) -> dict[str, Any]:
    """The compact callers answer from a code.callers output: call sites, their files, the
    ones reached through an override and the dispatch seeds walked, then the first sites,
    those reached through dispatch first and registrations last."""
    if out.ambiguous:
        return {"unread": "ambiguous"}
    edges = list(out.edges)
    through = [e for e in edges if e.via_override]
    ordered = sorted(edges, key=lambda e: (not e.via_override, e.via == "registration"))
    entry: dict[str, Any] = {"count": len(edges), "files": len({e.path for e in edges})}
    if through:
        entry["through_overrides"] = len(through)
    if out.dispatch_seeds:
        entry["dispatch"] = [str(s.get("symbol") or "") for s in out.dispatch_seeds[:LEAD_ROWS]]
    entry["top"] = [_edge_row(e) for e in ordered[:LEAD_ROWS]]
    if out.truncated:
        entry["truncated"] = True
    entry["epistemic"] = out.epistemic
    return entry


def _edge_row(e: Any) -> dict[str, Any]:
    row: dict[str, Any] = {"path": e.path, "line": e.line, "caller": e.from_symbol}
    if e.via_override:
        row["via_override"] = e.via_override
    if e.via:
        row["via"] = e.via
    return row


def measured_state(measured: dict[str, Any]) -> str:
    """`executed` when a verified coverage run executed the definition's lines; `unexecuted`
    when a verified run at the index head measured its file and executed none of them (the
    rule code.coverage_claim's `uncovered` reads); '' with no such run."""
    if measured.get("executed"):
        return "executed"
    if (
        measured.get("measured")
        and measured.get("run_current")
        and measured.get("freshness") == "verified"
    ):
        return "unexecuted"
    return ""


def tested_entry(out: Any) -> dict[str, Any]:
    """The compact coverage answer from a code.coverage_claim output."""
    entry: dict[str, Any] = {"verdict": out.verdict, "tests": out.tests_total}
    if out.strongest_tier:
        entry["strongest_tier"] = out.strongest_tier
    if state := measured_state(out.measured):
        entry["measured"] = state
    entry["top"] = [
        {"test_path": str(t.get("test_path") or ""), "tier": str(t.get("tier") or "")}
        for t in out.tests[:LEAD_ROWS]
    ]
    return entry


def changed_entry(out: Any) -> dict[str, Any]:
    """The compact history answer from a code.symbol_history output: the PRs that touched
    the definition (`level: function` when the tracker read the diffs, `file` otherwise),
    fixes and reverts among them, and the newest PRs, those that name it first. A PR whose
    diff the tracker read and found not naming the definition is left out."""
    if out.ambiguous:
        return {"unread": "ambiguous"}
    if "symbol_unresolved" in out.causes:
        return {"unread": "unresolved"}
    summary = out.summary
    rows = [p for p in out.prs if p.get("touches_symbol") != "false"]
    rows.sort(key=lambda p: p.get("touches_symbol") not in ("true", "named"))
    level = "function" if out.tracker_namespace and not out.tracker_unavailable else "file"
    entry: dict[str, Any] = {"prs": int(summary.get("prs_total") or 0), "level": level}
    for key, field in (("fixes", "fix_prs"), ("reverts", "reverts")):
        if n := int(summary.get(field) or 0):
            entry[key] = n
    entry["top"] = [_pr_row(p) for p in rows[:LEAD_ROWS]]
    return entry


def _pr_row(p: dict[str, Any]) -> dict[str, Any]:
    row: dict[str, Any] = {
        "pr_number": int(p.get("pr_number") or 0),
        "title": str(p.get("title") or "")[:_TITLE_CHARS],
        "merged_at": str(p.get("merged_at") or "")[:10],
    }
    if p.get("touches_symbol") in ("true", "named"):
        row["touches_symbol"] = p["touches_symbol"]
    for flag in ("is_fix", "is_revert"):
        if p.get(flag):
            row[flag] = True
    return row


async def _callers(base: dict[str, Any], d: dict[str, Any]) -> dict[str, Any]:
    from server.code.api.models_symbol import CodeCallersInput
    from server.code.app.symbol import handle_code_callers

    query = CodeCallersInput(**base, name=d["symbol"], depth=1, max_nodes=_CALLER_NODES)
    try:
        out = await handle_code_callers(query)
    except NotFoundError:
        return {"unread": "unresolved"}
    return callers_entry(out)


async def _tested(base: dict[str, Any], d: dict[str, Any]) -> dict[str, Any]:
    from server.code.api.models_testing import CodeCoverageClaimInput
    from server.code.app.coverage import handle_code_coverage_claim

    query = CodeCoverageClaimInput(**base, symbol=d["symbol"], limit=LEAD_ROWS)
    return tested_entry(await handle_code_coverage_claim(query))


async def _changed_by(base: dict[str, Any], d: dict[str, Any]) -> dict[str, Any]:
    from server.code.api.models_history import CodeSymbolHistoryInput
    from server.code.app.symbol_history import handle_code_symbol_history

    query = CodeSymbolHistoryInput(**base, name=d["symbol"], limit=_HISTORY_ROWS)
    return changed_entry(await handle_code_symbol_history(query))


# The legs in the order the block lists them.
LEGS: dict[str, Leg] = {"callers": _callers, "tested": _tested, "changed_by": _changed_by}


async def _leg(name: str, fn: Leg, base: dict[str, Any], d: dict[str, Any]) -> dict[str, Any]:
    with code_span(f"lead.{name}"):
        return await fn(base, d)


def _answer(task: asyncio.Future[dict[str, Any]] | None) -> tuple[dict[str, Any], str]:
    """(the leg's entry, why it did not answer: '' when it did)."""
    if task is None or task.cancelled():
        return {"unread": "deadline"}, "deadline"
    error = task.exception()
    if error is not None:
        logger.info("code lead leg failed", exc_info=error)
        return {"unread": "failed"}, type(error).__name__
    return task.result(), ""


async def definition_leads(
    op_name: str,
    org: str,
    ns: str,
    identity: Any,
    rows: list[dict[str, Any]],
    *,
    started: float,
    cap_s: float = math.inf,
) -> list[dict[str, Any]]:
    """The block for `rows`: one entry per `lead_definitions` row with each leg's answer.
    `identity` carries the request's `agent` and `user_id`; `cap_s` is a caller's own
    deadline. Never raises but on cancellation, which cancels every leg."""
    picked = lead_definitions(rows)
    if not picked:
        return []
    wall = min(wall_s(op_name, started), cap_s)
    base = {
        "org": org,
        "namespace": ns,
        "agent": identity.agent,
        "user_id": identity.user_id,
        "consumer": f"{op_name.removeprefix('code.')}_lead",
    }
    tasks: dict[tuple[int, str], asyncio.Future[dict[str, Any]]] = {}
    if wall > 0:
        for i, d in enumerate(picked):
            for name, fn in LEGS.items():
                tasks[(i, name)] = asyncio.ensure_future(_leg(name, fn, base, d))
    try:
        if tasks:
            await asyncio.wait(tasks.values(), timeout=wall)
    finally:
        for task in tasks.values():
            task.cancel()
    if tasks:
        await asyncio.gather(*tasks.values(), return_exceptions=True)
    unread: dict[str, str] = {}
    out: list[dict[str, Any]] = []
    for i, d in enumerate(picked):
        entry = dict(d)
        for name in LEGS:
            entry[name], why = _answer(tasks.get((i, name)))
            if why:
                unread.setdefault(name, why)
        out.append(entry)
    for name, why in unread.items():
        degradations.note(op_name, f"lead_{name}_unread", why, health=False)
    return out
