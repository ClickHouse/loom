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
from typing import TYPE_CHECKING, Any, NamedTuple

from server.code.app import symbol_uses
from server.code.app.enrich import bounded
from server.code.app.own_callees import own_callees
from server.code.app.symbol.resolve import walk_ids
from server.code.domain.units import readable_signature, symbol_signature
from server.code.store.index import CodeRepo
from server.observability import degradations

if TYPE_CHECKING:
    from server.code.domain.units import CodeUnit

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
    left out when its read did not answer or ran past `code_enrich_timeout_s` (each read
    has its own bound, so a slow one keeps the other); {} for anything else."""
    # A type's callers are the lines that name it, a chunk grep of the whole namespace
    # (about 90 MB read a type): a diff's batch would pay it per class it touches, so
    # `code.symbol`'s `uses_brief` lists them, one type at a time.
    if not one_declaration(head) or symbol_uses.is_type(head):
        return {}
    callers, read = await asyncio.gather(
        bounded(_callers(repo, org, ns, head), None),
        bounded(_callee_read(repo, org, ns, head), None),
    )
    out: dict[str, Any] = {}
    if callers is not None:
        out["callers"] = callers
    if read is not None:
        # the signature fill runs after the callee read's bound, under one of its own: a
        # slow one keeps the callees, without signatures
        out["callees"], out["callees_truncated"] = await _with_signatures(repo, org, ns, read)
    return out


async def _callers(
    repo: CodeRepo, org: str, ns: str, head: list[dict[str, Any]]
) -> dict[str, Any] | None:
    block, _stats = await symbol_uses.uses_brief(repo, org, ns, head, production_only=True)
    # a block with a `note` is a read that gave no sites; `uses_brief` noted why
    return None if "note" in block else block


class _CalleeRead(NamedTuple):
    picked: list[dict[str, Any]]  # callee edges in call order, one per name
    definitions: list[dict[str, Any]]  # the callees' symbol rows
    truncated: bool


async def _callees(
    repo: CodeRepo, org: str, ns: str, head: list[dict[str, Any]]
) -> tuple[list[dict[str, Any]], bool] | None:
    """(callees in call order with their signatures, truncated), or None when a read
    failed."""
    read = await _callee_read(repo, org, ns, head)
    return None if read is None else await _with_signatures(repo, org, ns, read)


async def _callee_read(
    repo: CodeRepo, org: str, ns: str, head: list[dict[str, Any]]
) -> _CalleeRead | None:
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
    # a full read cut own rows only when its last row is own: `own_first` reads a tier's
    # own callees before its library ones
    cut = len(rows) >= CALLEE_READ_CAP and bool(rows[-1].get("own"))
    return _CalleeRead(picked, definitions, len(first) > len(picked) or cut)


async def _with_signatures(
    repo: CodeRepo, org: str, ns: str, read: _CalleeRead
) -> tuple[list[dict[str, Any]], bool]:
    signatures: dict[str, str] = {}
    for d in read.definitions:
        if sig := symbol_signature(d):
            signatures.setdefault(str(d["symbol_id"]), sig)
    missing = [d for d in read.definitions if str(d["symbol_id"]) not in signatures]
    if missing:
        await bounded(_parser_signatures(repo, org, ns, missing, signatures), None)
    callees = [
        {
            "name": str(r["to_qualified_name"]),
            "signature": signatures.get(str(r["to_symbol_id"]), ""),
            "path": str(r["path"]),
            "line": int(r["line"] or 0),
        }
        for r in read.picked
    ]
    return callees, read.truncated


async def _parser_signatures(
    repo: CodeRepo,
    org: str,
    ns: str,
    missing: list[dict[str, Any]],
    signatures: dict[str, str],
) -> None:
    """Fill `signatures` for the callees whose row carries none. A Python callee's
    compiler row has the `()` placeholder under an id of its own; the parser's row of the
    same definition, same qualified name and file, its span around the compiler's line,
    has the parameters. One keyed read for all of them; one that fails leaves ''."""
    try:
        parsers = await repo.parser_definitions(
            org, ns, qualified_names=[str(d["qualified_name"]) for d in missing]
        )
    except Exception as e:  # noqa: BLE001 — the callees are served without these signatures
        degradations.partial("code_index", "edit_callee_signatures_dropped", e)
        return
    for d in missing:
        line = int(d.get("start_line") or 0)
        for p in parsers:
            same = p["qualified_name"] == d["qualified_name"] and p["path"] == d["path"]
            inside = int(p["start_line"] or 0) <= line <= int(p["end_line"] or 0)
            if same and inside and (sig := readable_signature(p.get("signature"))):
                signatures[str(d["symbol_id"])] = sig
                break


def merge_calls(target: CodeUnit, repeated: CodeUnit) -> None:
    """Keep the calls blocks from either spelling of one definition in a batch."""
    if not target.callers and repeated.callers:
        target.callers = repeated.callers
    if not target.callees and repeated.callees:
        target.callees, target.callees_truncated = repeated.callees, repeated.callees_truncated
