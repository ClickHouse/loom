"""What the code.search, code.grep, code.files and code.ask handlers share: the scope a
call reads, its partial-answer fields, the not-covered answer and the settling read pool."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Collection
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel

from server.code.domain import deadline as code_deadline
from server.code.domain.units import CodeUnit, remaining_token_budget

if TYPE_CHECKING:
    from server.code.app.search.state import CodeSearchResult
    from server.code.store.index import CodeRepo


def budget_search_page(
    candidates: list[CodeUnit],
    token_budget: int,
    *,
    bodies: str,
    optional_signatures: Collection[str],
    preferred_body: int | None = None,
    body_group: tuple[int, ...] = (),
) -> tuple[list[CodeUnit], int]:
    """A declaration borrowed from another chunk must not displace a result."""
    from server.code.domain.units import budget_units

    def fit(units: list[CodeUnit]) -> tuple[list[CodeUnit], int]:
        return budget_units(
            units, token_budget, bodies=bodies, preferred_body=preferred_body, body_group=body_group
        )

    served, tokens = fit(candidates)
    if (
        optional_signatures
        and len(served) < len(candidates)
        and any(
            u.signature and u.unit_id in optional_signatures for u in candidates[: len(served) + 1]
        )
    ):
        plain = [
            u.model_copy(update={"signature": ""}) if u.unit_id in optional_signatures else u
            for u in candidates
        ]
        more, cost = fit(plain)
        if len(more) > len(served):
            return more, cost
    return served, tokens


async def fill_page(
    repo: CodeRepo,
    org: str,
    ns: str,
    result: CodeSearchResult,
    ranked: list[CodeUnit],
    *,
    top_k: int,
    bodies: str,
    token_budget: int,
    section_tokens: int = 0,
    preferred_body: int | None = None,
    body_group: tuple[int, ...] = (),
) -> None:
    """Select what the caller will see before tracking ranks, attributing picks or tracing."""
    if bodies in ("preview", "paths"):
        from server.code.app.search.preview import serve_preview

        if result.path_prefix:
            ranked = [unit for unit in ranked if unit.path.startswith(result.path_prefix)]
        await serve_preview(
            repo, org, ns, result, ranked[:top_k], token_budget, paths_only=bodies == "paths"
        )
        return
    result.units, result.tokens_returned = budget_search_page(
        ranked[result.page_offset : top_k],
        remaining_token_budget(token_budget, section_tokens),
        bodies=bodies,
        optional_signatures=result.signature_parts,
        preferred_body=preferred_body,
        body_group=body_group,
    )
    result.tokens_returned += section_tokens


def _scope_of(inp: Any) -> Any:
    """SearchScope from a request's constrained-search fields. code.grep passes its own
    `pattern` to the repo, so only the path filters are taken from it here."""
    from server.code.domain.search_scope import build_scope

    is_grep = hasattr(inp, "mode")
    return build_scope(
        pattern="" if is_grep else str(getattr(inp, "pattern", "") or ""),
        regex=bool(getattr(inp, "regex", False)) and not is_grep,
        case_sensitive=bool(getattr(inp, "case_sensitive", False)) and not is_grep,
        path_globs=list(getattr(inp, "path_globs", []) or []),
        exclude_globs=list(getattr(inp, "exclude_globs", []) or []),
        langs=list(getattr(inp, "langs", []) or []),
    )


@dataclass(frozen=True, slots=True)
class PagePlan:
    """How one code.search page is filled: the token budget, the body mode, and
    whether risk annotations run and what they reserve from the budget."""

    token_budget: int
    bodies: str
    annotate: bool
    reserve: int


def page_plan(inp: Any) -> PagePlan:
    """The page plan of a CodeSearchInput. Page 1, every cursor page and the fan-out
    resolve it here. An omitted budget takes the deployment default; zero means
    unlimited for every query shape and an explicit budget is honored unchanged."""
    from server.code.app import risk as code_risk
    from server.settings import settings as _settings

    token_budget = (
        inp.token_budget if inp.token_budget is not None else _settings.code_search_token_budget
    )
    annotate = bool(
        inp.bodies not in ("preview", "paths") and inp.annotate and _settings.code_risk_annotations
    )
    reserve = code_risk.reserve_for(inp.top_k) if annotate else 0
    # Result heads take priority when a finite budget cannot fund annotations too.
    if annotate and token_budget and token_budget < reserve + 200:
        annotate = False
        reserve = 0
    return PagePlan(
        token_budget=token_budget,
        bodies=inp.bodies or _settings.code_search_bodies_default,
        annotate=annotate,
        reserve=reserve,
    )


# A caller paging immediately can outrun the async insert. Check near its first
# flush and keep later chances for a lagging replica before repeating the search.
_SETTLE_WINDOW_S = 3.0
_SETTLE_OFFSETS_S = (0.225, 0.350, 0.700, 1.050)


async def _read_pool_settling(
    org: str, ns: str, key: str, fields: dict[str, Any]
) -> dict[str, Any] | None:
    from server.code.app import search_cursor as paging

    row = await paging.get_pool(org, ns, key)
    if row is not None:
        return row
    start = time.monotonic()
    issued = int(fields.get("t", 0))
    for offset in _SETTLE_OFFSETS_S:
        if time.time() - issued >= _SETTLE_WINDOW_S:
            break
        wait = start + offset - time.monotonic()
        if wait <= 0:
            continue  # A slow read already consumed this slot.
        await asyncio.sleep(wait)
        row = await paging.get_pool(org, ns, key)
        if row is not None:
            return row
    return None


def _partial_fields(budget: code_deadline.Budget | None) -> dict[str, Any]:
    """`partial` / `partial_reason` for an output model: set only when the budget cut."""
    if budget is None or not budget.partial:
        return {}
    return {"partial": True, "partial_reason": budget.reason()}


def _not_covered_output[OutT: BaseModel](
    org: str, ns: str, path_prefix: str, output_model: type[OutT]
) -> OutT | None:
    """None when the prefix is inside the index; else an abstaining output that
    names the indexed prefixes so the caller can act on it (only fields the
    given output model has are set — search and grep differ)."""
    from server.code.app.common import path_coverage
    from server.code.domain.index.repos import repo_for_namespace

    cfg = repo_for_namespace(org, ns)
    if cfg is None or not path_prefix:
        return None
    covered, prefixes = path_coverage(cfg, path_prefix)
    if covered:
        return None
    reason = (
        f"path {path_prefix!r} is outside the indexed prefixes {list(prefixes)} — "
        "read the file directly; this index has no rows for it"
    )
    fields = set(output_model.model_fields)
    kw: dict[str, Any] = {
        k: v
        for k, v in {
            "results": [],
            "hits": [],
            "route": "not_covered",
            "abstain": True,
            "abstain_code": "not_covered",
            "abstain_reason": reason,
            "retrieval_risk": "abstain",
            "not_covered": True,
            "note": reason,
            "chunks_matched": 0,
        }.items()
        if k in fields
    }
    for name, f in output_model.model_fields.items():
        if name not in kw and f.is_required():
            ann = f.annotation
            kw[name] = [] if getattr(ann, "__origin__", None) is list else (0 if ann is int else "")
    return output_model(**kw)
