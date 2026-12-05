"""`curator.status`: what in a namespace needs a person, computed on every call from
rows Loom already holds. The proposal queue in counts, the accepted facts with a harm
report or a failed graded run, and the served facts whose linked code or source document
changed; each finding names `memory.update_by_id`, guarded by the fact's current content
hash, for a person to run under their own name. The sections are read side by side, then
one read cites the live revision of every fact they list. No model is called and nothing
is written. The transport admits a namespace admin with a whole-namespace read scope
before any read here (docs/architecture/curator.md)."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from server.identity.api.models_namespace_tune import TuneApply
from server.identity.app.request_scope import request_scope
from server.memory.api.models_curator import (
    CuratorFinding,
    CuratorFindings,
    CuratorProposals,
    CuratorStatusInput,
    CuratorStatusOutput,
)
from server.memory.app.code_link_reads import stale_links
from server.memory.app.finding_evidence import revisions_for
from server.memory.domain import curator as codes
from server.memory.domain.decision_schema import SOURCE_CHANGED_TAG
from server.memory.domain.temporal_sql import SERVED_STATUSES
from server.memory.store import curator as store
from server.memory.store.reads import statuses_by_ids
from server.settings import settings

# A flagged fact is an accepted one: served, and not in a conflict, which the conflicts
# list already holds.
_ACCEPTED = ("active",)


@dataclass(frozen=True, slots=True)
class _Listed:
    """A fact a section lists and why, before its live revision is read."""

    memory_id: str
    code: str
    count: int = 0
    ref: str = ""


@dataclass(frozen=True, slots=True)
class _Section:
    """The facts a section lists, cut to its limit, or why it lists none."""

    listed: tuple[_Listed, ...] = ()
    unavailable: str = ""


async def handle_curator_status(input: CuratorStatusInput) -> CuratorStatusOutput:
    wanted = set(input.sections) or set(codes.SECTIONS)
    org, ns = input.org, input.namespace
    proposals, flagged, stale = await asyncio.gather(
        _proposals(org, ns) if "proposals" in wanted else _not_asked(),
        _flagged(org, ns, input.limit) if "flagged" in wanted else _not_asked(),
        _stale(org, ns, input.limit) if "stale" in wanted else _not_asked(),
    )
    # One read for the report: the live revision of every fact its lists show.
    shown = {f.memory_id for s in (flagged, stale) if s is not None for f in s.listed}
    revisions = await revisions_for(
        org, ns, [{"memory_id": i} for i in sorted(shown)], scope=request_scope()
    )
    return CuratorStatusOutput(
        proposals=proposals,
        flagged=_findings(org, flagged, revisions),
        stale=_findings(org, stale, revisions),
    )


async def _not_asked() -> None:
    return None


async def _proposals(org: str, ns: str) -> CuratorProposals:
    queue, filed, decided = await asyncio.gather(
        store.proposal_queue(org, ns),
        store.proposals_filed(org, ns),
        store.proposals_decided(org, ns),
    )
    return CuratorProposals(
        pending=queue["pending"],
        oldest_days=queue["oldest_days"],
        filed_7d=filed,
        decided_7d=decided,
        over_scan_cap=queue["pending"] > settings.memory_proposals_scan_cap,
    )


async def _flagged(org: str, ns: str, limit: int) -> _Section:
    """Harm reports first, most first, then the facts failed graded runs relied on, most
    runs first. Each read asks for one row over the scan cap: getting it means more
    facts are reported than the section reads, so its list would be cut."""
    cap = store.SCAN_CAP
    harmed, failed = await asyncio.gather(
        store.harmed(org, ns, limit=cap + 1),
        store.failed_keys(org, ns, limit=cap + 1),
    )
    if max(len(harmed), len(failed)) > cap:
        return _Section(unavailable=codes.TOO_LARGE)
    fails = {str(f["memory_key"]): int(f["fails"]) for f in failed}
    statuses, by_key = await asyncio.gather(
        statuses_by_ids(org, ns, [str(h["id"]) for h in harmed], scope=request_scope()),
        store.rows_by_key(org, ns, list(fails), statuses=_ACCEPTED, limit=cap + 1),
    )
    # A run names a key, and every identity that holds the key holds a fact under it.
    if len(by_key) > cap:
        return _Section(unavailable=codes.TOO_LARGE)
    # A deleted fact's status reads `deleted`, so it is not an accepted one.
    accepted = {s["memory_id"] for s in statuses if s["status"] in _ACCEPTED}
    listed = [
        _Listed(str(h["id"]), codes.HARM_REPORTED, count=int(h["harm"]))
        for h in harmed
        if str(h["id"]) in accepted
    ]
    by_fails = sorted(
        by_key, key=lambda r: (-fails[str(r["memory_key"])], str(r["memory_key"]), str(r["id"]))
    )
    listed += [
        _Listed(str(r["id"]), codes.GRADED_FAILS, count=fails[str(r["memory_key"])])
        for r in by_fails
    ]
    return _Section(tuple(listed[:limit]))


async def _stale(org: str, ns: str, limit: int) -> _Section:
    """Stale code links first, newest check first, then the facts tagged as having a
    changed source, newest write first. `stale_links` lists only served facts, and only
    links into repositories the caller may read."""
    links, tagged = await asyncio.gather(
        stale_links(org, ns, limit=limit),
        store.rows_tagged(org, ns, SOURCE_CHANGED_TAG, statuses=SERVED_STATUSES, limit=limit),
    )
    listed = [
        _Listed(
            str(a["memory_id"]),
            codes.STALE_LINK,
            ref=codes.link_ref(str(a["path"]), str(a["qualified_name"])),
        )
        for a in links
    ]
    listed += [_Listed(str(r["id"]), codes.SOURCE_CHANGED) for r in tagged]
    return _Section(tuple(listed[:limit]))


def _findings(
    org: str, section: _Section | None, revisions: Mapping[Any, dict[str, Any]]
) -> CuratorFindings | None:
    """A section's findings, each with its key and the write that fixes it; None for a
    section that was not asked for. The write is guarded by the hash `memory.get` serves
    for the fact, which is what `memory.update_by_id` compares; the stored column can
    differ from it. A fact with no live revision is left out: it changed after the
    section read it."""
    if section is None:
        return None
    items = []
    for f in section.listed:
        revision = revisions.get(f.memory_id)
        if revision is None:
            continue
        # '' for a fact whose hash a report does not cite (high sensitivity, a value over
        # the report's hash bound): an empty `if_match_sha256` guards nothing, so such a
        # fact is listed without a write.
        sha = str(revision["content_sha256"])
        items.append(
            CuratorFinding(
                memory_id=f.memory_id,
                memory_key=str(revision["memory_key"]),
                code=f.code,
                title=codes.FINDING_TITLES[f.code],
                count=f.count,
                ref=f.ref,
                apply=_apply(org, f.memory_id, sha) if sha else None,
            )
        )
    return CuratorFindings(items=items, unavailable=section.unavailable)


def _apply(org: str, memory_id: str, sha: str) -> TuneApply:
    """Revise the fact by id, refused when it changed since the report; the person
    supplies the new value, so the arguments are not complete."""
    from server.operations.registry import OPERATIONS_BY_NAME

    return TuneApply(
        op=codes.APPLY_OP,
        args={"org": org, "memory_id": memory_id, "if_match_sha256": sha},
        args_complete=False,
        required_role=OPERATIONS_BY_NAME[codes.APPLY_OP].required_role.name.lower(),
        guard=codes.APPLY_GUARD,
    )
