"""The calls around an edit target: who calls the definition from production code, and
the signatures of the repository's own functions its body calls.

An agent about to change a function needs both before the edit: the call sites a
signature change breaks, and the contracts of what the body relies on. Each is one more
`code.callers` or `code.symbol` call otherwise; `code.edit_context` serves them on the
definition beside its body.

`callers` is the compact block of `code.symbol`'s `uses_brief` (`symbol_uses.uses_brief`)
without the sites in test paths, which `examples` serves. `callees` reads the definition's
outgoing `calls` edges to the targets the namespace defines (`own_callees`), in call
order, distinct by name, and each target's signature from its symbol row. Both are read
for a name that resolved to one declaration only: an overload's or a set of definitions'
calls would be several definitions' at once. Additive, never fatal: a read that does not
answer is noted in `degradations` and its key is left out.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from server.code.app import symbol_uses
from server.code.app.enrich import bounded
from server.code.app.own_callees import own_callees
from server.code.app.symbol.resolve import walk_ids
from server.code.app.symbol.uses import _mention_leg
from server.code.domain.units import readable_signature, symbol_signature
from server.code.store.index import CodeRepo
from server.observability import degradations

logger = logging.getLogger(__name__)

# as many callees as the callers block lists sites
CALLEES_TOP_N = symbol_uses.TOP_N
# Rows the callee read takes. Edges to library calls and the parser twin of a compiler edge
# are dropped after the read, so it keeps headroom over the cap; a read that fills it
# marks the list truncated.
CALLEE_READ_CAP = 8 * CALLEES_TOP_N
# A parser edge below this is a repository-wide guess by bare name: a signature served
# beside a wrong guess would read as the callee's contract.
CALLEE_MIN_CONFIDENCE = 0.8


def one_declaration(head: list[dict[str, Any]]) -> bool:
    """The rows are one declaration and not an overload, whose lent compiler ids are
    every overload's of its file (the `uses_brief` gate)."""
    return symbol_uses.single_declaration(head) and not any(r.get("overload_ids") for r in head)


async def edit_calls(
    repo: CodeRepo, org: str, ns: str, head: list[dict[str, Any]]
) -> dict[str, Any]:
    """`{callers, callees, callees_truncated}` for the one declaration in `head`, each
    left out when its read did not answer; {} for anything else, and when the reads run
    past `code_enrich_timeout_s` like the examples and lessons beside them."""
    if not one_declaration(head):
        return {}
    return await bounded(_read(repo, org, ns, head), {})


async def _read(repo: CodeRepo, org: str, ns: str, head: list[dict[str, Any]]) -> dict[str, Any]:
    (callers, _stats), callees = await asyncio.gather(
        symbol_uses.uses_brief(repo, org, ns, head, mention_leg=_mention_leg, production_only=True),
        _callees(repo, org, ns, head),
    )
    out: dict[str, Any] = {}
    # a block with a `note` is a read that gave no sites; `uses_brief` noted why
    if "note" not in callers:
        out["callers"] = callers
    if callees is not None:
        out["callees"], out["callees_truncated"] = callees
    return out


async def _callees(
    repo: CodeRepo, org: str, ns: str, head: list[dict[str, Any]]
) -> tuple[list[dict[str, Any]], bool] | None:
    """(callees in call order, truncated), or None when a read failed. A type has none:
    its methods are definitions of their own."""
    if symbol_uses.is_type(head):
        return [], False
    ids = list(dict.fromkeys(sid for r in head if r.get("symbol_id") for sid in walk_ids(r)))
    own = {str(r.get("qualified_name") or "") for r in head}
    try:
        rows = await repo.edges_for_symbols(
            org,
            ns,
            ids,
            direction="callees",
            edge_kinds=["calls"],
            limit=CALLEE_READ_CAP,
            min_confidence=CALLEE_MIN_CONFIDENCE,
            own_first=True,
        )
        first: dict[str, dict[str, Any]] = {}
        for r in sorted(own_callees(rows), key=lambda r: (str(r["path"]), int(r["line"] or 0))):
            name = str(r["to_qualified_name"])
            if name not in own:  # a recursive call is the definition itself
                first.setdefault(name, r)
        picked = list(first.values())[:CALLEES_TOP_N]
        targets = sorted({str(r["to_symbol_id"]) for r in picked})
        definitions = await repo.symbols_by_ids(org, ns, targets) if targets else []
    except Exception as e:  # noqa: BLE001 — additive, never fatal
        degradations.partial("code_index", "edit_callees_dropped", e)
        logger.debug("code.edit_context callees read failed: %s", e)
        return None
    signatures: dict[str, str] = {}
    for d in definitions:
        for sid in walk_ids(d):
            if sig := symbol_signature(d):
                signatures.setdefault(sid, sig)
    missing = [r for r in picked if str(r["to_symbol_id"]) not in signatures]
    if missing:
        await _parser_signatures(repo, org, ns, missing, definitions, signatures)
    callees = [
        {
            "name": str(r["to_qualified_name"]),
            "signature": signatures.get(str(r["to_symbol_id"]), ""),
            "path": str(r["path"]),
            "line": int(r["line"] or 0),
        }
        for r in picked
    ]
    return callees, len(first) > len(picked) or len(rows) >= CALLEE_READ_CAP


async def _parser_signatures(
    repo: CodeRepo,
    org: str,
    ns: str,
    missing: list[dict[str, Any]],
    definitions: list[dict[str, Any]],
    signatures: dict[str, str],
) -> None:
    """Fill `signatures` for the callees whose row carries none. A Python edge of the
    compiler tier points at its own row, whose signature is the `()` placeholder; the
    parser's row of the same definition has the parameters. The name read joins the two
    (`tier_ids`, one keyed read per callee), and one id read takes the parser rows.
    A read that fails leaves the signature ''."""
    where = {str(d["symbol_id"]): d for d in definitions}
    targets = [where[sid] for r in missing if (sid := str(r["to_symbol_id"])) in where]
    try:
        joined = await asyncio.gather(
            *(
                repo.symbols_by_name(
                    org, ns, str(t["qualified_name"]), path=str(t["path"]), limit=5
                )
                for t in targets
            )
        )
        twin_of: dict[str, str] = {}
        for target, rows in zip(targets, joined, strict=True):
            sid = str(target["symbol_id"])
            for r in rows:
                if sid in (r.get("tier_ids") or ()):
                    twin_of.update({t: sid for t in r["tier_ids"] if t != sid})
        parsers = await repo.symbols_by_ids(org, ns, list(twin_of)) if twin_of else []
    except Exception as e:  # noqa: BLE001 — the callees are served without these signatures
        degradations.partial("code_index", "edit_callee_signatures_dropped", e)
        return
    for p in parsers:
        owner = twin_of.get(str(p["symbol_id"]))
        sig = readable_signature(p.get("signature"))
        if owner and str(p.get("tier")) != "scip" and sig:
            signatures.setdefault(owner, sig)
